"""Consumer-level tests -- exercise VoiceSTTConsumer's auth/origin/limit/
lifecycle behavior with a FakeSarvamClient standing in for the real Sarvam
connection, so nothing here ever touches a real (or even mocked-at-the-
websockets-level) external network call. apps/voice/tests/test_sarvam_client.py
covers the Sarvam-connection-specific reconnect/backoff/buffering logic.

Every test class uses @pytest.mark.django_db(transaction=True), not the plain
django_db marker: authenticate_ws() runs its DB lookup inside sync_to_async,
which executes in a *different thread* than the test itself. Plain django_db
wraps the test in an uncommitted transaction only the test's own thread/
connection can see -- the sync_to_async thread would look up a user that, from
its point of view, doesn't exist yet. transaction=True actually commits fixture
data (and truncates after), which is visible across threads/connections.
"""
import json

import pytest
from channels.testing import WebsocketCommunicator
from structlog.testing import capture_logs

from apps.auth.tokens import issue_access_token
from apps.voice import consumers
from apps.voice.consumers import VoiceSTTConsumer
from apps.tenants.factories import TenantFactory
from apps.users.factories import UserFactory

ALLOWED_ORIGIN = "https://app.example.com"


class FakeSarvamClient:
    """Stands in for SarvamSTTClient -- records what the consumer sends it and
    lets a test fire its callbacks directly, decoupled entirely from Sarvam's
    real wire protocol (that's covered separately, at the SarvamSTTClient
    level, in test_sarvam_client.py)."""

    instances: list["FakeSarvamClient"] = []

    def __init__(self, language_code, on_transcript, on_status, on_error):
        self.language_code = language_code
        self.on_transcript = on_transcript
        self.on_status = on_status
        self.on_error = on_error
        self.sent_audio: list[bytes] = []
        self.flush_count = 0
        self.closed = False
        FakeSarvamClient.instances.append(self)

    async def connect(self):
        pass

    async def send_audio(self, pcm_bytes):
        self.sent_audio.append(pcm_bytes)

    async def flush(self):
        self.flush_count += 1

    async def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _isolated_state(settings, monkeypatch):
    FakeSarvamClient.instances.clear()
    monkeypatch.setattr(consumers, "SarvamSTTClient", FakeSarvamClient)
    VoiceSTTConsumer.active_connections = 0
    settings.SARVAM_API_KEY = "sk-fake-for-test"
    settings.CORS_ALLOWED_ORIGINS = [ALLOWED_ORIGIN]
    settings.VOICE_WS_REQUIRE_AUTH = True
    settings.VOICE_WS_MAX_CONNECTIONS = 200
    settings.VOICE_WS_IDLE_TIMEOUT_SECONDS = 60
    settings.VOICE_WS_MAX_SESSION_MINUTES = 15
    yield
    VoiceSTTConsumer.active_connections = 0


@pytest.fixture
def tenant():
    return TenantFactory()


@pytest.fixture
def user(tenant):
    return UserFactory(tenant=tenant)


def _auth_headers(user_id, tenant_id, origin=ALLOWED_ORIGIN):
    token = issue_access_token(str(user_id), str(tenant_id), "MID")
    headers = [(b"cookie", f"token={token}".encode())]
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    return headers


async def _connect_and_expect_rejection(headers, expected_code):
    communicator = WebsocketCommunicator(VoiceSTTConsumer.as_asgi(), "/ws", headers=headers)
    connected, _ = await communicator.connect()
    # Accept-then-close, not a bare protocol refusal -- see consumers._reject()'s
    # own docstring for why (matches what the Node implementation actually did).
    assert connected is True
    message = json.loads(await communicator.receive_from())
    assert message["type"] == "error"
    close_event = await communicator.receive_output()
    assert close_event["type"] == "websocket.close"
    assert close_event["code"] == expected_code
    await communicator.disconnect()
    return message


@pytest.mark.django_db(transaction=True)
class TestAuth:
    async def test_unauthenticated_connection_rejected(self):
        await _connect_and_expect_rejection(
            [(b"origin", ALLOWED_ORIGIN.encode())], consumers.CLOSE_UNAUTHENTICATED,
        )
        assert FakeSarvamClient.instances == []

    async def test_authenticated_connection_accepted(self, user, tenant):
        communicator = WebsocketCommunicator(
            VoiceSTTConsumer.as_asgi(), "/ws?lang=en-IN", headers=_auth_headers(user.id, tenant.id),
        )
        connected, _ = await communicator.connect()
        assert connected is True
        assert len(FakeSarvamClient.instances) == 1
        assert FakeSarvamClient.instances[0].language_code == "en-IN"
        await communicator.disconnect()

    async def test_token_missing_user_id_claim_rejected(self, tenant):
        """Same cross-auth-space bug class this project has hit and fixed
        before elsewhere: a validly-signed token shaped for a different auth
        space (no userId claim) must not be accepted."""
        from rest_framework_simplejwt.tokens import AccessToken

        token = AccessToken()
        token["tenantId"] = str(tenant.id)
        headers = [(b"cookie", f"token={token}".encode()), (b"origin", ALLOWED_ORIGIN.encode())]
        await _connect_and_expect_rejection(headers, consumers.CLOSE_UNAUTHENTICATED)

    async def test_kill_switch_off_allows_unauthenticated_connection(self, settings):
        settings.VOICE_WS_REQUIRE_AUTH = False
        communicator = WebsocketCommunicator(
            VoiceSTTConsumer.as_asgi(), "/ws", headers=[(b"origin", ALLOWED_ORIGIN.encode())],
        )
        connected, _ = await communicator.connect()
        assert connected is True
        assert len(FakeSarvamClient.instances) == 1
        await communicator.disconnect()


@pytest.mark.django_db(transaction=True)
class TestOrigin:
    async def test_mismatched_origin_rejected(self, user, tenant):
        headers = _auth_headers(user.id, tenant.id, origin="https://evil.example.com")
        await _connect_and_expect_rejection(headers, consumers.CLOSE_UNAUTHENTICATED)

    async def test_missing_origin_rejected_when_allowlist_configured(self, user, tenant):
        headers = _auth_headers(user.id, tenant.id, origin=None)
        await _connect_and_expect_rejection(headers, consumers.CLOSE_UNAUTHENTICATED)


@pytest.mark.django_db(transaction=True)
class TestConnectionLimit:
    async def test_limit_enforced(self, user, tenant, settings):
        settings.VOICE_WS_MAX_CONNECTIONS = 1
        VoiceSTTConsumer.active_connections = 1  # simulate one already-active session
        headers = _auth_headers(user.id, tenant.id)
        await _connect_and_expect_rejection(headers, consumers.CLOSE_CONNECTION_LIMIT)


@pytest.mark.django_db(transaction=True)
class TestAudioStreaming:
    async def test_binary_audio_forwarded_to_sarvam_client_unchanged(self, user, tenant):
        communicator = WebsocketCommunicator(
            VoiceSTTConsumer.as_asgi(), "/ws", headers=_auth_headers(user.id, tenant.id),
        )
        await communicator.connect()
        await communicator.send_to(bytes_data=b"\x00\x01\x02\xff")
        # send_to() only enqueues the input message -- it doesn't wait for the
        # consumer's receive() to actually run. receive_nothing() blocks for the
        # given window, which is enough to let that already-scheduled work run
        # before this checks its effect.
        await communicator.receive_nothing(timeout=0.05)
        fake = FakeSarvamClient.instances[0]
        assert fake.sent_audio == [b"\x00\x01\x02\xff"]
        await communicator.disconnect()


@pytest.mark.django_db(transaction=True)
class TestTranscriptRelay:
    async def test_partial_transcript_forwarded(self, user, tenant):
        communicator = WebsocketCommunicator(
            VoiceSTTConsumer.as_asgi(), "/ws", headers=_auth_headers(user.id, tenant.id),
        )
        await communicator.connect()
        fake = FakeSarvamClient.instances[0]
        await fake.on_transcript("hel", False)
        message = json.loads(await communicator.receive_from())
        assert message == {"type": "transcript", "text": "hel", "final": False}
        await communicator.disconnect()

    async def test_final_transcript_forwarded(self, user, tenant):
        communicator = WebsocketCommunicator(
            VoiceSTTConsumer.as_asgi(), "/ws", headers=_auth_headers(user.id, tenant.id),
        )
        await communicator.connect()
        fake = FakeSarvamClient.instances[0]
        await fake.on_transcript("hello", True)
        message = json.loads(await communicator.receive_from())
        assert message == {"type": "transcript", "text": "hello", "final": True}
        await communicator.disconnect()


@pytest.mark.django_db(transaction=True)
class TestFlush:
    async def test_browser_flush_translated_to_sarvam_client_flush(self, user, tenant):
        communicator = WebsocketCommunicator(
            VoiceSTTConsumer.as_asgi(), "/ws", headers=_auth_headers(user.id, tenant.id),
        )
        await communicator.connect()
        await communicator.send_to(text_data=json.dumps({"action": "flush"}))
        await communicator.receive_nothing(timeout=0.05)
        fake = FakeSarvamClient.instances[0]
        assert fake.flush_count == 1
        await communicator.disconnect()

    async def test_malformed_text_frame_ignored_not_crashed(self, user, tenant):
        communicator = WebsocketCommunicator(
            VoiceSTTConsumer.as_asgi(), "/ws", headers=_auth_headers(user.id, tenant.id),
        )
        await communicator.connect()
        await communicator.send_to(text_data="not valid json{{{")
        await communicator.receive_nothing(timeout=0.05)
        fake = FakeSarvamClient.instances[0]
        assert fake.flush_count == 0
        # Still alive and functional after the malformed frame -- a genuine
        # follow-up message keeps working.
        await communicator.send_to(text_data=json.dumps({"action": "flush"}))
        await communicator.receive_nothing(timeout=0.05)
        assert fake.flush_count == 1
        await communicator.disconnect()


@pytest.mark.django_db(transaction=True)
class TestCleanup:
    async def test_disconnect_closes_sarvam_client_and_frees_connection_slot(self, user, tenant):
        communicator = WebsocketCommunicator(
            VoiceSTTConsumer.as_asgi(), "/ws", headers=_auth_headers(user.id, tenant.id),
        )
        await communicator.connect()
        assert VoiceSTTConsumer.active_connections == 1
        fake = FakeSarvamClient.instances[0]
        await communicator.disconnect()
        assert fake.closed is True
        assert VoiceSTTConsumer.active_connections == 0

    async def test_idle_timeout_closes_session(self, user, tenant, settings):
        settings.VOICE_WS_IDLE_TIMEOUT_SECONDS = 0.05
        communicator = WebsocketCommunicator(
            VoiceSTTConsumer.as_asgi(), "/ws", headers=_auth_headers(user.id, tenant.id),
        )
        await communicator.connect()
        close_event = await communicator.receive_output(timeout=2)
        assert close_event["type"] == "websocket.close"
        assert close_event["code"] == consumers.CLOSE_TIMEOUT
        await communicator.disconnect()

    async def test_activity_resets_idle_timer(self, user, tenant, settings):
        settings.VOICE_WS_IDLE_TIMEOUT_SECONDS = 0.2
        communicator = WebsocketCommunicator(
            VoiceSTTConsumer.as_asgi(), "/ws", headers=_auth_headers(user.id, tenant.id),
        )
        await communicator.connect()
        # Send activity partway through the idle window -- must not close early.
        await communicator.send_to(bytes_data=b"\x00")
        assert await communicator.receive_nothing(timeout=0.1) is True
        await communicator.disconnect()

    async def test_max_session_duration_closes_session(self, user, tenant, settings):
        settings.VOICE_WS_MAX_SESSION_MINUTES = 0.001  # ~60ms
        settings.VOICE_WS_IDLE_TIMEOUT_SECONDS = 60  # isolate from the idle timer
        communicator = WebsocketCommunicator(
            VoiceSTTConsumer.as_asgi(), "/ws", headers=_auth_headers(user.id, tenant.id),
        )
        await communicator.connect()
        close_event = await communicator.receive_output(timeout=2)
        assert close_event["code"] == consumers.CLOSE_TIMEOUT
        await communicator.disconnect()


@pytest.mark.django_db(transaction=True)
class TestConfiguration:
    async def test_missing_api_key_rejects_cleanly(self, user, tenant, settings):
        settings.SARVAM_API_KEY = ""
        headers = _auth_headers(user.id, tenant.id)
        await _connect_and_expect_rejection(headers, consumers.CLOSE_SERVER_ERROR)

    async def test_no_secret_appears_in_logs(self, user, tenant, settings):
        settings.SARVAM_API_KEY = "sk-super-secret-value"
        with capture_logs() as cap:
            communicator = WebsocketCommunicator(
                VoiceSTTConsumer.as_asgi(), "/ws", headers=_auth_headers(user.id, tenant.id),
            )
            await communicator.connect()
            await communicator.disconnect()
        rendered = json.dumps(cap, default=str)
        assert "sk-super-secret-value" not in rendered
