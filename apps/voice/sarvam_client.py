"""Owns the outbound Django -> Sarvam WebSocket for one voice session.

Ported (not blindly copied) from the Node implementation's connectSarvam()/
safeSend()/audioBuffer logic in the original bolo-backend's src/index.ts:
reconnect-with-backoff on a mid-session drop, bounded buffering of audio
captured while reconnecting, and a clean give-up after
settings.VOICE_WS_MAX_RECONNECT_ATTEMPTS. One behavioral adaptation, not a
regression: Node's ws library is event-based (`ws.on('error')`/`ws.on('close')`
both fire, in that order, on any failure), so a single close handler owns the
one reconnect decision. Python's `websockets.connect()` instead raises directly
on a failed handshake -- this client catches that at the call site instead of
inside an event handler, which collapses to the same "one reconnect decision
per failure" behavior via a different (idiomatic-for-Python) mechanism.
"""
import asyncio
import base64
import json
from urllib.parse import quote

import structlog
import websockets
from django.conf import settings

from apps.voice.exceptions import SarvamNotConfiguredError

logger = structlog.get_logger("bolo")


def _build_sarvam_url(language_code: str) -> str:
    return (
        f"{settings.SARVAM_WS_URL}"
        f"?language-code={quote(language_code)}"
        f"&model={quote(settings.SARVAM_MODEL)}"
        f"&mode=transcribe"
        f"&sample_rate={settings.SARVAM_SAMPLE_RATE}"
        f"&input_audio_codec={settings.SARVAM_AUDIO_CODEC}"
    )


class SarvamSTTClient:
    """One instance per browser voice session -- no state is ever shared
    between two sessions/users. `on_transcript(text, final)`,
    `on_status(state, attempt=None)`, and `on_error(message)` are async
    callables the consumer supplies (bound methods that call self.send(...)),
    kept as plain callbacks rather than a shared queue/channel since there's
    exactly one browser socket per client instance -- no fan-out to build for."""

    def __init__(self, language_code: str, on_transcript, on_status, on_error):
        if not settings.SARVAM_API_KEY:
            raise SarvamNotConfiguredError("SARVAM_API_KEY is not set")

        self._url = _build_sarvam_url(language_code)
        self._on_transcript = on_transcript
        self._on_status = on_status
        self._on_error = on_error

        self._ws = None
        self._receive_task: asyncio.Task | None = None
        self._reconnect_task: asyncio.Task | None = None
        self._closed = False
        self._reconnect_attempts = 0
        # Pending PCM captured while Sarvam is down (initial connect OR a
        # mid-session drop) -- matches Node's MAX_AUDIO_BUF=200 bound exactly
        # (~10s of audio at ~50ms/frame), so a brief outage doesn't grow this
        # without limit.
        self._audio_buffer: list[bytes] = []
        self._pending_flush = False

    async def connect(self) -> None:
        await self._open()

    async def close(self) -> None:
        self._closed = True
        if self._reconnect_task:
            self._reconnect_task.cancel()
        if self._receive_task:
            self._receive_task.cancel()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

    async def send_audio(self, pcm_bytes: bytes) -> None:
        if self._ws is not None:
            await self._send_audio_frame(pcm_bytes)
        elif len(self._audio_buffer) < settings.VOICE_WS_MAX_AUDIO_BUFFER:
            self._audio_buffer.append(pcm_bytes)
        # else: buffer already at the bound -- drop, same as Node's audioBuffer.

    async def flush(self) -> None:
        """Browser signaled end-of-utterance -- forward Sarvam's finalize
        message now if connected, or remember to send it the moment a
        reconnect succeeds (mirrors Node's `pendingFlush` flag)."""
        if self._ws is not None:
            await self._send_flush_frame()
        else:
            self._pending_flush = True

    async def _open(self) -> None:
        try:
            self._ws = await websockets.connect(
                self._url,
                additional_headers={"Api-Subscription-Key": settings.SARVAM_API_KEY},
            )
        except Exception:
            logger.warning("sarvam_connect_failed", exc_info=True)
            await self._schedule_reconnect()
            return

        self._reconnect_attempts = 0
        self._receive_task = asyncio.create_task(self._receive_loop())
        await self._on_status("ready")

        if self._audio_buffer:
            buffered, self._audio_buffer = self._audio_buffer, []
            for chunk in buffered:
                await self._send_audio_frame(chunk)
        if self._pending_flush:
            self._pending_flush = False
            await self._send_flush_frame()

    async def _receive_loop(self) -> None:
        ws = self._ws
        try:
            async for raw in ws:
                await self._handle_sarvam_message(raw)
        except websockets.ConnectionClosed:
            pass
        except Exception:
            logger.warning("sarvam_receive_error", exc_info=True)
        finally:
            if self._ws is ws:
                self._ws = None
                if not self._closed:
                    await self._schedule_reconnect()

    async def _handle_sarvam_message(self, raw) -> None:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict):
            return

        # Two response shapes tolerated, matching the Node implementation --
        # {"type":"data","data":{"transcript":...}} (treated as final) or the
        # plain {"transcript":...,"is_final":bool} shape.
        transcript, final = None, False
        if data.get("type") == "data" and isinstance(data.get("data"), dict):
            transcript = data["data"].get("transcript")
            final = True
        elif "transcript" in data:
            transcript = data.get("transcript")
            final = bool(data.get("is_final"))

        if transcript:
            await self._on_transcript(transcript, final)

    async def _schedule_reconnect(self) -> None:
        if self._closed:
            return
        if self._reconnect_attempts >= settings.VOICE_WS_MAX_RECONNECT_ATTEMPTS:
            await self._on_status("closed")
            return
        self._reconnect_attempts += 1
        attempt = self._reconnect_attempts
        await self._on_status("reconnecting", attempt=attempt)
        backoff_seconds = (settings.VOICE_WS_RECONNECT_BACKOFF_MS * attempt) / 1000
        self._reconnect_task = asyncio.create_task(self._reconnect_after(backoff_seconds))

    async def _reconnect_after(self, delay_seconds: float) -> None:
        await asyncio.sleep(delay_seconds)
        if not self._closed:
            await self._open()

    async def _send_audio_frame(self, pcm_bytes: bytes) -> None:
        try:
            payload = json.dumps({
                "audio": {
                    "data": base64.b64encode(pcm_bytes).decode("ascii"),
                    "sample_rate": str(settings.SARVAM_SAMPLE_RATE),
                    "encoding": f"audio/{settings.SARVAM_AUDIO_CODEC}",
                },
            })
            await self._ws.send(payload)
        except Exception:
            # Best-effort, matches Node's safeSend -- a genuine drop is handled
            # by _receive_loop's own close detection, not by this send call.
            pass

    async def _send_flush_frame(self) -> None:
        try:
            await self._ws.send(json.dumps({"audio_flush": True}))
        except Exception:
            pass
