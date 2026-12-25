import json
import socket
import time

import httpx
import openai
import pytest
from structlog.testing import capture_logs

from apps.common import ai_provider
from apps.common.exceptions import AppError
from apps.tenants.factories import TenantFactory
from apps.users.factories import UserFactory

SCHEMA = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}


class _FakeUsage:
    def __init__(self, prompt_tokens, completion_tokens):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.total_tokens = prompt_tokens + completion_tokens


class _FakeMessage:
    def __init__(self, content):
        self.content = content


class _FakeChoice:
    def __init__(self, content):
        self.message = _FakeMessage(content)


class _FakeResponse:
    def __init__(self, content, prompt_tokens=10, completion_tokens=5):
        self.choices = [_FakeChoice(content)]
        self.usage = _FakeUsage(prompt_tokens, completion_tokens)


class _FakeCompletions:
    def __init__(self, calls, response_body):
        self._calls = calls
        self._response_body = response_body

    def create(self, **kwargs):
        self._calls.append(kwargs)
        return _FakeResponse(json.dumps(self._response_body))


class _FakeChat:
    def __init__(self, calls, response_body):
        self.completions = _FakeCompletions(calls, response_body)


class _FakeOpenAI:
    """Stands in for `openai.OpenAI(...)` -- captures every call() kwargs list into
    a shared list the test passed in, so assertions can inspect what was actually
    sent (max_completion_tokens, model, etc.) without a real API call."""

    def __init__(self, calls, response_body):
        self._calls = calls
        self._response_body = response_body

    def __call__(self, api_key=None, max_retries=None):
        return type("Client", (), {"chat": _FakeChat(self._calls, self._response_body)})()


@pytest.fixture
def tenant():
    return TenantFactory()


@pytest.fixture
def user(tenant):
    return UserFactory(tenant=tenant)


@pytest.mark.django_db
class TestCheckAiBudget:
    def test_under_limit_does_not_raise(self, tenant, user, settings):
        settings.AI_DAILY_LIMIT_PER_USER = 5
        settings.AI_DAILY_LIMIT_PER_TENANT = 50
        ai_provider.check_ai_budget(tenant.id, user.id, "test_feature")  # should not raise

    def test_per_user_limit_exceeded_raises_429(self, tenant, user, settings):
        settings.AI_DAILY_LIMIT_PER_USER = 2
        settings.AI_DAILY_LIMIT_PER_TENANT = 1000
        ai_provider.check_ai_budget(tenant.id, user.id, "test_feature")
        ai_provider.check_ai_budget(tenant.id, user.id, "test_feature")
        with pytest.raises(AppError) as exc:
            ai_provider.check_ai_budget(tenant.id, user.id, "test_feature")
        assert exc.value.status_code == 429
        assert exc.value.code == "AI_BUDGET_EXCEEDED"

    def test_per_tenant_limit_is_shared_across_users(self, tenant, settings):
        settings.AI_DAILY_LIMIT_PER_USER = 1000
        settings.AI_DAILY_LIMIT_PER_TENANT = 2
        user_a = UserFactory(tenant=tenant)
        user_b = UserFactory(tenant=tenant)
        ai_provider.check_ai_budget(tenant.id, user_a.id, "test_feature")
        ai_provider.check_ai_budget(tenant.id, user_b.id, "test_feature")
        with pytest.raises(AppError) as exc:
            ai_provider.check_ai_budget(tenant.id, user_a.id, "test_feature")
        assert exc.value.code == "AI_BUDGET_EXCEEDED"

    def test_different_tenants_have_independent_budgets(self, settings):
        settings.AI_DAILY_LIMIT_PER_USER = 1
        settings.AI_DAILY_LIMIT_PER_TENANT = 1000
        tenant_a, tenant_b = TenantFactory(), TenantFactory()
        user_a = UserFactory(tenant=tenant_a)
        user_b = UserFactory(tenant=tenant_b)
        ai_provider.check_ai_budget(tenant_a.id, user_a.id, "test_feature")
        # Different tenant/user -- must not be affected by tenant_a's exhausted budget.
        ai_provider.check_ai_budget(tenant_b.id, user_b.id, "test_feature")


@pytest.mark.django_db
class TestChatCompletion:
    def test_calls_openai_with_a_token_cap_and_returns_parsed_json(self, settings, monkeypatch):
        settings.AI_MAX_OUTPUT_TOKENS = 321
        calls = []
        monkeypatch.setattr("openai.OpenAI", _FakeOpenAI(calls, {"result": "ok"}))

        result = ai_provider.chat_completion(
            feature="test_feature", tenant_id=None, user_id=None, model="gpt-4o-mini",
            system_prompt="sys", user_content="hello", response_schema=SCHEMA, timeout=8,
        )
        assert result == {"result": "ok"}
        assert len(calls) == 1
        assert calls[0]["max_completion_tokens"] == 321
        assert calls[0]["model"] == "gpt-4o-mini"

    def test_dedup_cache_hit_skips_the_second_openai_call(self, settings, monkeypatch):
        calls = []
        monkeypatch.setattr("openai.OpenAI", _FakeOpenAI(calls, {"result": "cached-me"}))
        key = ai_provider.make_dedup_cache_key("test_feature", "tenant-1", "user-1", "same input")

        first = ai_provider.chat_completion(
            feature="test_feature", tenant_id="tenant-1", user_id="user-1", model="gpt-4o-mini",
            system_prompt="sys", user_content="hello", response_schema=SCHEMA, timeout=8, dedup_cache_key=key,
        )
        second = ai_provider.chat_completion(
            feature="test_feature", tenant_id="tenant-1", user_id="user-1", model="gpt-4o-mini",
            system_prompt="sys", user_content="hello", response_schema=SCHEMA, timeout=8, dedup_cache_key=key,
        )
        assert first == second == {"result": "cached-me"}
        assert len(calls) == 1  # the second call was served from cache, not OpenAI

    def test_no_dedup_key_calls_openai_every_time(self, settings, monkeypatch):
        calls = []
        monkeypatch.setattr("openai.OpenAI", _FakeOpenAI(calls, {"result": "x"}))

        ai_provider.chat_completion(
            feature="test_feature", tenant_id=None, user_id=None, model="gpt-4o-mini",
            system_prompt="sys", user_content="hello", response_schema=SCHEMA, timeout=8,
        )
        ai_provider.chat_completion(
            feature="test_feature", tenant_id=None, user_id=None, model="gpt-4o-mini",
            system_prompt="sys", user_content="hello", response_schema=SCHEMA, timeout=8,
        )
        assert len(calls) == 2


def _call_provider(timeout=8):
    return ai_provider.chat_completion(
        feature="test_feature", tenant_id="tenant-1", user_id="user-1", model="gpt-4o-mini",
        system_prompt="sys", user_content="private text", response_schema=SCHEMA, timeout=timeout,
    )


def _raise_read_timeout(request):
    raise httpx.ReadTimeout("simulated", request=request)


class TestTimeoutAndRetryBehaviour:
    """Real OpenAI SDK, fake network (openai_transport in conftest.py)."""

    @pytest.fixture(autouse=True)
    def _api_key(self, settings):
        settings.OPENAI_API_KEY = "sk-fake-for-test"

    def test_timeout_makes_exactly_one_attempt(self, openai_transport):
        requests, sleeps = openai_transport(_raise_read_timeout)
        with pytest.raises(openai.APITimeoutError):
            _call_provider()
        assert len(requests) == 1
        assert sleeps == []

    def test_http_500_makes_exactly_one_attempt(self, openai_transport):
        requests, sleeps = openai_transport(lambda request: httpx.Response(500, json={}))
        with pytest.raises(openai.InternalServerError):
            _call_provider()
        assert len(requests) == 1
        assert sleeps == []

    def test_http_429_with_retry_after_neither_waits_nor_retries(self, openai_transport):
        requests, sleeps = openai_transport(
            lambda request: httpx.Response(429, headers={"retry-after": "60"}, json={})
        )
        with pytest.raises(openai.RateLimitError):
            _call_provider()
        assert len(requests) == 1
        assert sleeps == []

    def test_timeout_values_reach_the_http_layer(self, openai_transport):
        """Reads the values off the outgoing request, and proves a successful response
        still parses through the real SDK."""
        requests, _ = openai_transport(lambda request: httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": "gpt-4o-mini",
            "choices": [{
                "index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": '{"result": "ok"}'},
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }))
        assert _call_provider(timeout=8) == {"result": "ok"}
        assert requests[0].extensions["timeout"] == {"connect": 2, "write": 2, "pool": 2, "read": 8}

    def test_unresponsive_server_is_abandoned_after_one_read_timeout(self, monkeypatch):
        """A real local socket that accepts the connection and never answers."""
        with socket.create_server(("127.0.0.1", 0)) as server:
            monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{server.getsockname()[1]}/v1")
            started = time.monotonic()
            with pytest.raises(openai.APITimeoutError):
                _call_provider(timeout=0.3)
            elapsed = time.monotonic() - started
        # With the SDK's default retries this takes at least 2.0s (3 x 0.3s plus waits).
        assert 0.3 <= elapsed < 1.9

    def test_failed_request_logs_one_usage_line_with_success_false(self, openai_transport):
        openai_transport(_raise_read_timeout)
        with capture_logs() as cap, pytest.raises(openai.APITimeoutError):
            _call_provider()
        usage = [entry for entry in cap if entry["event"] == "ai_usage"]
        assert len(usage) == 1
        assert usage[0]["success"] is False
        assert usage[0]["estimated_cost_usd"] is None
        assert "private text" not in str(usage[0])


class TestEstimateCostUsd:
    """Runs against the real AI_COST_PER_1M_TOKENS_USD table on purpose -- overriding
    it here would hide a mismatch between the table's unit and the calculation's."""

    def test_known_model_prices_input_and_output_per_million_tokens(self):
        assert ai_provider._estimate_cost_usd("gpt-4o-mini", 1_000_000, 0) == pytest.approx(0.15)
        assert ai_provider._estimate_cost_usd("gpt-4o-mini", 0, 1_000_000) == pytest.approx(0.60)
        assert ai_provider._estimate_cost_usd("gpt-4o-mini", 1000, 1000) == pytest.approx(0.00075)

    def test_gpt_6_luna_prices(self):
        assert ai_provider._estimate_cost_usd("gpt-6-luna", 1_000_000, 0) == pytest.approx(0.10)
        assert ai_provider._estimate_cost_usd("gpt-6-luna", 0, 1_000_000) == pytest.approx(0.50)
        # 450 * $0.10/1M + 60 * $0.50/1M
        assert ai_provider._estimate_cost_usd("gpt-6-luna", 450, 60) == pytest.approx(0.000075)

    def test_realistic_small_request(self):
        # 450 * $0.15/1M + 60 * $0.60/1M
        cost = ai_provider._estimate_cost_usd("gpt-4o-mini", prompt_tokens=450, completion_tokens=60)
        assert cost == pytest.approx(0.0001035, rel=1e-9)

    def test_very_small_cost_is_not_rounded_to_zero(self):
        # abs=0 -- approx's default absolute tolerance (1e-12) is not what is under test.
        cost = ai_provider._estimate_cost_usd("gpt-4o-mini", prompt_tokens=1, completion_tokens=0)
        assert cost == pytest.approx(0.00000015, rel=1e-9, abs=0)

    def test_unknown_model_returns_none_rather_than_raising(self):
        assert ai_provider._estimate_cost_usd("some-future-model", 100, 100) is None
