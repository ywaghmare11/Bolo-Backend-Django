import httpx
import openai
import pytest
from django.core.cache import cache


@pytest.fixture(autouse=True)
def _clear_cache():
    """ScopedRateThrottle (apps/auth/views.py:RequestOtpView) persists counters in the
    default cache, which -- unlike the DB -- isn't reset between tests by Django's test
    runner. Without this, tests that call POST /auth/request-otp/ more than a handful of
    times across a session would start tripping the 5/min throttle on unrelated tests."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def openai_transport(monkeypatch):
    """Runs the real OpenAI SDK against an in-process fake network, so tests exercise the
    SDK's own retry/timeout/error handling without any real API call. Usage:
    `requests, sleeps = openai_transport(handler)`, where handler takes an httpx.Request
    and returns an httpx.Response or raises. `sleeps` records the SDK's retry waits
    instead of performing them."""
    real_client = openai.OpenAI

    def install(handler):
        requests, sleeps = [], []

        def _record(request):
            requests.append(request)
            return handler(request)

        def _client(**kwargs):
            return real_client(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(_record)))

        monkeypatch.setattr("openai.OpenAI", _client)
        monkeypatch.setattr("time.sleep", sleeps.append)
        return requests, sleeps

    return install
