"""Unit tests for SarvamSTTClient's connection lifecycle -- reconnect/backoff,
bounded buffering, and message parsing. Mocks apps.voice.sarvam_client.websockets
directly (never a real network call, never the real Sarvam API)."""
import asyncio
import json

import pytest

from apps.voice import sarvam_client as sarvam_client_module
from apps.voice.exceptions import SarvamNotConfiguredError
from apps.voice.sarvam_client import SarvamSTTClient


_DROP = object()  # sentinel: distinguishes "connection closed" from "no message yet"


class FakeSarvamConnection:
    """Stands in for a websockets.ClientConnection. `messages` is fed out one
    at a time via `async for` (mirroring how Sarvam pushes transcript events).
    Critically, running OUT of queued messages does NOT end the loop -- a real
    open connection with nothing new to say simply blocks on the next receive,
    it doesn't close itself. Only an explicit close()/simulate_drop() ends the
    `async for`, via the same mechanism a real dropped connection would
    (StopAsyncIteration) -- getting this distinction wrong previously made an
    idle-but-open fake connection look identical to a dropped one, which made
    _receive_loop reconnect immediately after every successful connect."""

    def __init__(self, messages=None):
        self.sent: list[str] = []
        self.closed = False
        self._queue: asyncio.Queue = asyncio.Queue()
        for message in messages or []:
            self._queue.put_nowait(message)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self._queue.get()
        if item is _DROP:
            raise StopAsyncIteration
        return item

    def simulate_drop(self) -> None:
        """Simulates Sarvam dropping the connection mid-session."""
        self._queue.put_nowait(_DROP)

    async def send(self, data):
        self.sent.append(data)

    async def close(self):
        self.closed = True
        self._queue.put_nowait(_DROP)


def _fake_connect(results):
    """Returns an async function usable as a websockets.connect replacement.
    `results` is consumed in order across successive calls (the last entry
    repeats once exhausted) -- each entry is either an Exception (raised) or a
    FakeSarvamConnection (returned)."""
    calls = {"n": 0}

    async def _connect(url, **kwargs):
        index = min(calls["n"], len(results) - 1)
        calls["n"] += 1
        result = results[index]
        if isinstance(result, Exception):
            raise result
        return result

    return _connect, calls


@pytest.fixture(autouse=True)
def _voice_settings(settings):
    settings.SARVAM_API_KEY = "sk-fake-for-test"
    settings.SARVAM_WS_URL = "wss://api.sarvam.ai/speech-to-text/ws"
    settings.SARVAM_MODEL = "saaras:v3"
    settings.SARVAM_SAMPLE_RATE = 16000
    settings.SARVAM_AUDIO_CODEC = "wav"
    settings.VOICE_WS_MAX_AUDIO_BUFFER = 5
    settings.VOICE_WS_MAX_RECONNECT_ATTEMPTS = 2
    settings.VOICE_WS_RECONNECT_BACKOFF_MS = 10  # fast tests


class _Recorder:
    def __init__(self):
        self.transcripts: list[tuple[str, bool]] = []
        self.statuses: list[tuple[str, int | None]] = []
        self.errors: list[str] = []

    async def on_transcript(self, text, final):
        self.transcripts.append((text, final))

    async def on_status(self, state, attempt=None):
        self.statuses.append((state, attempt))

    async def on_error(self, message):
        self.errors.append(message)


class TestConfiguration:
    def test_missing_api_key_raises_clearly(self, settings):
        settings.SARVAM_API_KEY = ""
        recorder = _Recorder()
        with pytest.raises(SarvamNotConfiguredError):
            SarvamSTTClient("en-IN", recorder.on_transcript, recorder.on_status, recorder.on_error)


@pytest.mark.asyncio
class TestConnectAndTranscripts:
    async def test_successful_connect_reports_ready(self, monkeypatch):
        conn = FakeSarvamConnection()
        connect_fn, _ = _fake_connect([conn])
        monkeypatch.setattr(sarvam_client_module.websockets, "connect", connect_fn)

        recorder = _Recorder()
        client = SarvamSTTClient("en-IN", recorder.on_transcript, recorder.on_status, recorder.on_error)
        await client.connect()
        await asyncio.sleep(0.01)

        assert ("ready", None) in recorder.statuses
        await client.close()

    async def test_both_sarvam_response_shapes_are_parsed(self, monkeypatch):
        messages = [
            json.dumps({"type": "data", "data": {"transcript": "hello"}}),
            json.dumps({"transcript": "hello world", "is_final": False}),
            json.dumps({"transcript": "hello world final", "is_final": True}),
        ]
        conn = FakeSarvamConnection(messages=messages)
        connect_fn, _ = _fake_connect([conn])
        monkeypatch.setattr(sarvam_client_module.websockets, "connect", connect_fn)

        recorder = _Recorder()
        client = SarvamSTTClient("en-IN", recorder.on_transcript, recorder.on_status, recorder.on_error)
        await client.connect()
        await asyncio.sleep(0.02)

        assert ("hello", True) in recorder.transcripts  # {"type":"data",...} shape is always final
        assert ("hello world", False) in recorder.transcripts
        assert ("hello world final", True) in recorder.transcripts
        await client.close()

    async def test_malformed_sarvam_message_ignored_not_crashed(self, monkeypatch):
        conn = FakeSarvamConnection(messages=["not valid json{{{"])
        connect_fn, _ = _fake_connect([conn])
        monkeypatch.setattr(sarvam_client_module.websockets, "connect", connect_fn)

        recorder = _Recorder()
        client = SarvamSTTClient("en-IN", recorder.on_transcript, recorder.on_status, recorder.on_error)
        await client.connect()
        await asyncio.sleep(0.01)

        assert recorder.transcripts == []
        await client.close()


@pytest.mark.asyncio
class TestAudioAndFlush:
    async def test_send_audio_while_connected_is_forwarded_immediately(self, monkeypatch):
        conn = FakeSarvamConnection()
        connect_fn, _ = _fake_connect([conn])
        monkeypatch.setattr(sarvam_client_module.websockets, "connect", connect_fn)

        recorder = _Recorder()
        client = SarvamSTTClient("en-IN", recorder.on_transcript, recorder.on_status, recorder.on_error)
        await client.connect()
        await client.send_audio(b"\x01\x02")

        assert len(conn.sent) == 1
        payload = json.loads(conn.sent[0])
        assert payload["audio"]["sample_rate"] == "16000"
        assert payload["audio"]["encoding"] == "audio/wav"
        await client.close()

    async def test_flush_sends_audio_flush_to_sarvam(self, monkeypatch):
        conn = FakeSarvamConnection()
        connect_fn, _ = _fake_connect([conn])
        monkeypatch.setattr(sarvam_client_module.websockets, "connect", connect_fn)

        recorder = _Recorder()
        client = SarvamSTTClient("en-IN", recorder.on_transcript, recorder.on_status, recorder.on_error)
        await client.connect()
        await client.flush()

        assert json.loads(conn.sent[-1]) == {"audio_flush": True}
        await client.close()

    async def test_audio_sent_while_disconnected_is_buffered_then_flushed_on_reconnect(self, monkeypatch, settings):
        settings.VOICE_WS_MAX_RECONNECT_ATTEMPTS = 5
        failure = ConnectionRefusedError("simulated: sarvam unreachable")
        success_conn = FakeSarvamConnection()
        connect_fn, calls = _fake_connect([failure, success_conn])
        monkeypatch.setattr(sarvam_client_module.websockets, "connect", connect_fn)

        recorder = _Recorder()
        client = SarvamSTTClient("en-IN", recorder.on_transcript, recorder.on_status, recorder.on_error)
        await client.connect()  # first attempt fails -> schedules a reconnect
        await client.send_audio(b"\xaa")  # sent while disconnected -> buffered
        await client.send_audio(b"\xbb")

        await asyncio.sleep(0.05)  # let the backoff-scheduled reconnect fire

        assert calls["n"] == 2
        sent_audio_frames = [json.loads(s) for s in success_conn.sent if "audio" in json.loads(s)]
        assert len(sent_audio_frames) == 2  # both buffered frames flushed, in order
        await client.close()

    async def test_audio_buffer_is_bounded(self, settings, monkeypatch):
        settings.VOICE_WS_MAX_AUDIO_BUFFER = 3
        # Never succeeds -- keeps the client permanently "disconnected" so every
        # send_audio() call goes through the buffering path, not a live send.
        connect_fn, _ = _fake_connect([ConnectionRefusedError("down")])
        monkeypatch.setattr(sarvam_client_module.websockets, "connect", connect_fn)

        recorder = _Recorder()
        client = SarvamSTTClient("en-IN", recorder.on_transcript, recorder.on_status, recorder.on_error)
        await client.connect()

        for i in range(10):
            await client.send_audio(bytes([i]))

        assert len(client._audio_buffer) == 3
        assert client._audio_buffer == [b"\x00", b"\x01", b"\x02"]  # oldest kept, not evicted
        await client.close()


@pytest.mark.asyncio
class TestReconnectAndGiveUp:
    async def test_reconnect_attempts_reported_then_gives_up(self, settings, monkeypatch):
        settings.VOICE_WS_MAX_RECONNECT_ATTEMPTS = 2
        settings.VOICE_WS_RECONNECT_BACKOFF_MS = 5
        always_fails = ConnectionRefusedError("simulated: sarvam always down")
        connect_fn, calls = _fake_connect([always_fails])
        monkeypatch.setattr(sarvam_client_module.websockets, "connect", connect_fn)

        recorder = _Recorder()
        client = SarvamSTTClient("en-IN", recorder.on_transcript, recorder.on_status, recorder.on_error)
        await client.connect()
        await asyncio.sleep(0.1)  # let both backoff attempts play out

        assert ("reconnecting", 1) in recorder.statuses
        assert ("reconnecting", 2) in recorder.statuses
        assert ("closed", None) in recorder.statuses
        # Exactly initial attempt + 2 retries -- no reconnect loop past the cap.
        assert calls["n"] == 3
        attempts_before = calls["n"]
        await asyncio.sleep(0.1)
        assert calls["n"] == attempts_before  # confirmed it actually stopped, not just slow
        await client.close()

    async def test_mid_session_drop_triggers_reconnect(self, settings, monkeypatch):
        settings.VOICE_WS_MAX_RECONNECT_ATTEMPTS = 3
        settings.VOICE_WS_RECONNECT_BACKOFF_MS = 5
        first_conn = FakeSarvamConnection()
        second_conn = FakeSarvamConnection()
        connect_fn, calls = _fake_connect([first_conn, second_conn])
        monkeypatch.setattr(sarvam_client_module.websockets, "connect", connect_fn)

        recorder = _Recorder()
        client = SarvamSTTClient("en-IN", recorder.on_transcript, recorder.on_status, recorder.on_error)
        await client.connect()
        await asyncio.sleep(0.01)
        assert calls["n"] == 1  # connected fine, nothing dropped yet

        first_conn.simulate_drop()
        await asyncio.sleep(0.05)

        assert calls["n"] == 2  # reconnected exactly once after the drop
        assert ("reconnecting", 1) in recorder.statuses
        await client.close()


@pytest.mark.asyncio
class TestClose:
    async def test_close_is_clean_and_idempotent(self, monkeypatch):
        conn = FakeSarvamConnection()
        connect_fn, _ = _fake_connect([conn])
        monkeypatch.setattr(sarvam_client_module.websockets, "connect", connect_fn)

        recorder = _Recorder()
        client = SarvamSTTClient("en-IN", recorder.on_transcript, recorder.on_status, recorder.on_error)
        await client.connect()
        await client.close()
        assert conn.closed is True
        await client.close()  # must not raise on a second call
