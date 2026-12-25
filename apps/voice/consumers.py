"""Browser-facing WebSocket consumer for the Sarvam voice relay.

Responsible for: accepting/rejecting the browser connection (auth, origin,
connection limit -- see apps.voice.authentication), the receive/send lifecycle,
and the idle/max-session timers. Everything about the Sarvam side of the relay
(the actual STT connection, reconnect/backoff, buffering) is delegated to
apps.voice.sarvam_client.SarvamSTTClient -- this file deliberately doesn't know
how Sarvam's protocol works, only that it can ask for a transcript and get one.

Wire contract preserved exactly from the Node implementation this replaces
(bolo-web's useVoice.ts is unchanged): binary frames are raw PCM audio, the one
text frame the browser sends is {"action":"flush"}, and this sends back
{"type":"transcript","text":...,"final":bool} / {"type":"status","state":...}
/ {"type":"error","message":...}.
"""
import asyncio
import json

import structlog
from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings

from apps.voice.authentication import authenticate_ws, parse_query_param
from apps.voice.exceptions import SarvamNotConfiguredError
from apps.voice.sarvam_client import SarvamSTTClient

logger = structlog.get_logger("bolo")

# WebSocket close codes -- 4000-4999 is the private-use range the spec reserves
# for applications. Kept as named constants rather than inlined so both the
# consumer and its tests refer to the same meaning, not a bare number.
CLOSE_UNAUTHENTICATED = 4401
CLOSE_CONNECTION_LIMIT = 4429
CLOSE_TIMEOUT = 4408
# Standard WebSocket close code (RFC 6455 §7.4.1), not a private 4xxx one --
# this is a genuine server misconfiguration (no SARVAM_API_KEY set), not an
# application-level rejection like the three above.
CLOSE_SERVER_ERROR = 1011


class VoiceSTTConsumer(AsyncWebsocketConsumer):
    # Process-wide connection count, shared via the class (not an instance
    # attribute) -- mirrors the Node implementation's module-level counter.
    # Accurate only within one process; see docs/ops/production-readiness-runbook.md
    # for why that's the deployed shape today and what changes if this service
    # is ever horizontally scaled.
    active_connections = 0

    async def connect(self):
        self.sarvam_client: SarvamSTTClient | None = None
        self._idle_timer_task: asyncio.Task | None = None
        self._max_session_task: asyncio.Task | None = None
        self._counted = False

        auth = await authenticate_ws(self.scope)
        if not auth.ok:
            logger.warning(
                "voice_ws_auth_rejected",
                reason=auth.reason,
                origin=self._origin_header(),
                enforced=settings.VOICE_WS_REQUIRE_AUTH,
            )
            if settings.VOICE_WS_REQUIRE_AUTH:
                await self._reject("Authentication required", CLOSE_UNAUTHENTICATED)
                return
            # Kill switch off -- proceed anonymously. Only meant for an
            # operational emergency during cutover, not a normal mode.

        if type(self).active_connections >= settings.VOICE_WS_MAX_CONNECTIONS:
            logger.warning(
                "voice_ws_connection_limit_reached",
                active_connections=type(self).active_connections,
                limit=settings.VOICE_WS_MAX_CONNECTIONS,
            )
            await self._reject("Server busy, try again shortly", CLOSE_CONNECTION_LIMIT)
            return

        type(self).active_connections += 1
        self._counted = True

        if not settings.SARVAM_API_KEY:
            await self._reject("STT not configured — set SARVAM_API_KEY", CLOSE_SERVER_ERROR)
            return

        language_code = parse_query_param(self.scope, "lang", "unknown")

        await self.accept()

        try:
            self.sarvam_client = SarvamSTTClient(
                language_code=language_code,
                on_transcript=self._on_sarvam_transcript,
                on_status=self._on_sarvam_status,
                on_error=self._on_sarvam_error,
            )
            await self.sarvam_client.connect()
        except SarvamNotConfiguredError:
            # Defensive -- already checked above, but the client itself also
            # guards this so it's never silently skippable via a code path
            # that bypasses this consumer.
            await self.send(text_data=json.dumps({"type": "error", "message": "STT not configured"}))
            await self.close(code=CLOSE_SERVER_ERROR)
            return

        self._reset_idle_timer()
        self._max_session_task = asyncio.create_task(self._max_session_watchdog())

    async def disconnect(self, close_code):
        if self._counted:
            type(self).active_connections = max(0, type(self).active_connections - 1)
        if self._idle_timer_task:
            self._idle_timer_task.cancel()
        if self._max_session_task:
            self._max_session_task.cancel()
        if self.sarvam_client:
            await self.sarvam_client.close()

    async def receive(self, text_data=None, bytes_data=None):
        self._reset_idle_timer()

        if bytes_data is not None:
            if self.sarvam_client:
                await self.sarvam_client.send_audio(bytes_data)
            return

        if text_data is not None:
            try:
                message = json.loads(text_data)
            except (TypeError, ValueError):
                return  # malformed text frame -- ignore, matches Node's try/catch-and-drop
            if isinstance(message, dict) and message.get("action") == "flush" and self.sarvam_client:
                await self.sarvam_client.flush()

    # ── Sarvam client callbacks ──────────────────────────────────────────

    async def _on_sarvam_transcript(self, text: str, final: bool) -> None:
        await self.send(text_data=json.dumps({"type": "transcript", "text": text, "final": final}))

    async def _on_sarvam_status(self, state: str, attempt: int | None = None) -> None:
        payload = {"type": "status", "state": state}
        if attempt is not None:
            payload["attempt"] = attempt
        await self.send(text_data=json.dumps(payload))

    async def _on_sarvam_error(self, message: str) -> None:
        await self.send(text_data=json.dumps({"type": "error", "message": message}))

    # ── Timers ────────────────────────────────────────────────────────────

    def _reset_idle_timer(self) -> None:
        if self._idle_timer_task:
            self._idle_timer_task.cancel()
        self._idle_timer_task = asyncio.create_task(self._idle_timeout_watchdog())

    async def _idle_timeout_watchdog(self) -> None:
        try:
            await asyncio.sleep(settings.VOICE_WS_IDLE_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            return
        logger.info("voice_ws_idle_timeout_closed")
        await self.close(code=CLOSE_TIMEOUT)

    async def _max_session_watchdog(self) -> None:
        try:
            await asyncio.sleep(settings.VOICE_WS_MAX_SESSION_MINUTES * 60)
        except asyncio.CancelledError:
            return
        logger.info("voice_ws_max_session_duration_closed")
        await self.close(code=CLOSE_TIMEOUT)

    # ── Helpers ───────────────────────────────────────────────────────────

    def _origin_header(self) -> str | None:
        for key, value in self.scope.get("headers", []):
            if key == b"origin":
                return value.decode("latin-1")
        return None

    async def _reject(self, message: str, code: int) -> None:
        """Accept-then-immediately-close, not a bare protocol-level refusal --
        gives the browser a readable {"type":"error",...} message before the
        close frame, matching what the Node implementation actually did (its
        `ws` library always completes the handshake before app code runs, so
        every one of its rejections was already accept-then-close in practice)."""
        await self.accept()
        await self.send(text_data=json.dumps({"type": "error", "message": message}))
        await self.close(code=code)
