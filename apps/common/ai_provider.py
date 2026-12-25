"""Single choke point for every OpenAI call in the app (apps/tasks/ai_extract.py,
apps/search/ai_classify.py) -- both used to hand-roll their own `OpenAI()` client and
`.chat.completions.create(...)` call. Consolidating them here does two things at once:

1. Architecture: swapping providers (or adding a second one) later is a change in one
   file, not N near-duplicate ones. Each feature still owns its own system prompt,
   its own output normalization, and its own AI-unavailable fallback -- this module
   only owns the transport + the cross-cutting cost/observability concerns below.
2. Cost control: every call gets a daily budget check, an output token cap, optional
   short-lived dedup caching, and a structured usage/cost log line, without each
   feature reimplementing any of it.

Two entry points, deliberately separate:
  - check_ai_budget() raises AppError(429) and must be called by the caller *before*
    its own try/except-AI-unavailable-fallback block, so each feature decides what an
    exhausted budget means. Task extraction lets the 429 reach the client (it has
    nothing to offer without AI). Search catches that one error code and continues
    with keyword matching, which costs no AI.
  - chat_completion() is the actual OpenAI call, meant to sit *inside* the caller's
    existing try/except -- network errors, timeouts, and malformed JSON still degrade
    to that feature's documented fallback exactly as before.
"""
import hashlib
import json
import time

import structlog
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from apps.common.exceptions import AppError

logger = structlog.get_logger("bolo")

BUDGET_TTL_SECONDS = 60 * 60 * 24  # 24h -- resets the daily counters

# Applied to the connect, write and pool phases; the read phase uses the caller's timeout.
CONNECT_TIMEOUT_SECONDS = 2

# Always sent. gpt-6-luna otherwise defaults to "medium", which adds latency and bills
# hidden reasoning tokens as output -- and those count towards max_completion_tokens, so
# they could cut a reply short. Classification and extraction need no reasoning.
REASONING_EFFORT = "none"


def _budget_key(scope: str, *parts) -> str:
    today = timezone.localdate().isoformat()
    return f"ai_budget:{scope}:{':'.join(str(p) for p in parts)}:{today}"


def _incr_with_ttl(key: str) -> int:
    # cache.incr() raises ValueError if the key doesn't exist yet -- add-then-incr
    # is the standard django-redis-safe way to get an atomic counter with a TTL that's
    # only set once, on first creation, rather than reset on every increment.
    added = cache.add(key, 0, timeout=BUDGET_TTL_SECONDS)
    if added:
        return cache.incr(key)
    try:
        return cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=BUDGET_TTL_SECONDS)
        return 1


def check_ai_budget(tenant_id, user_id, feature: str) -> None:
    """Coarse daily guardrail -- layered under the per-minute ScopedRateThrottle
    already on the calling views. Raises AppError(429, "AI_BUDGET_EXCEEDED") once
    either the per-user or per-tenant daily cap is exceeded."""
    user_count = _incr_with_ttl(_budget_key("user", tenant_id, user_id))
    if user_count > settings.AI_DAILY_LIMIT_PER_USER:
        raise AppError(
            "Daily AI usage limit reached for this user. Try again tomorrow.",
            429,
            "AI_BUDGET_EXCEEDED",
        )

    tenant_count = _incr_with_ttl(_budget_key("tenant", tenant_id))
    if tenant_count > settings.AI_DAILY_LIMIT_PER_TENANT:
        raise AppError(
            "Daily AI usage limit reached for this organization. Try again tomorrow.",
            429,
            "AI_BUDGET_EXCEEDED",
        )


def make_dedup_cache_key(feature: str, tenant_id, user_id, *content_parts) -> str:
    """Hashes the actual input rather than storing it -- the input itself (task text,
    a voice transcript) is exactly the kind of content this module's docstring says
    never to log, and a cache key is functionally the same exposure as a log line."""
    digest = hashlib.sha256("|".join(str(p) for p in content_parts).encode()).hexdigest()
    return f"ai_dedup:{feature}:{tenant_id}:{user_id}:{digest}"


def _estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int):
    rates = settings.AI_COST_PER_1M_TOKENS_USD.get(model)
    if not rates:
        return None
    cost = (prompt_tokens * rates["input"] + completion_tokens * rates["output"]) / 1_000_000
    # 10 decimals, not 6 -- a single gpt-4o-mini input token costs $0.00000015, which
    # coarser rounding would log as zero.
    return round(cost, 10)


def chat_completion(
    *,
    feature: str,
    tenant_id,
    user_id,
    model: str,
    system_prompt: str,
    user_content: str,
    response_schema: dict,
    timeout: float,
    dedup_cache_key: str | None = None,
    dedup_cache_ttl: int = 30,
) -> dict:
    """Returns the parsed JSON response body. Raises on any failure (network error,
    timeout, non-JSON content) -- callers keep their own except/fallback around this
    call exactly as before; this function does not swallow or degrade anything itself.

    `response_schema` is sent as a strict JSON Schema, which requires every object in it
    to list all its properties in `required` and set `additionalProperties: False`. The
    reply is not re-checked against it here -- callers still normalize what they get.

    `timeout` is the read timeout: the longest wait between received data, NOT a total
    request deadline. A server that keeps sending data slowly can run past it."""
    if dedup_cache_key:
        cached = cache.get(dedup_cache_key)
        if cached is not None:
            logger.info("ai_usage", feature=feature, model=model, cache_hit=True, success=True)
            return cached

    from openai import OpenAI, Timeout

    # The SDK retries twice by default and sleeps for up to 60s on a Retry-After header,
    # which can outlast Gunicorn's worker timeout -- the worker is then killed before the
    # caller's fallback can run. Every caller has a fallback, so fail fast instead.
    client = OpenAI(api_key=settings.OPENAI_API_KEY, max_retries=0)
    started = time.monotonic()
    success = False
    prompt_tokens = completion_tokens = total_tokens = None
    try:
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {"name": feature, "strict": True, "schema": response_schema},
            },
            reasoning_effort=REASONING_EFFORT,
            timeout=Timeout(
                connect=CONNECT_TIMEOUT_SECONDS,
                read=timeout,
                write=CONNECT_TIMEOUT_SECONDS,
                pool=CONNECT_TIMEOUT_SECONDS,
            ),
            max_completion_tokens=settings.AI_MAX_OUTPUT_TOKENS,
        )
        usage = getattr(response, "usage", None)
        if usage:
            prompt_tokens = usage.prompt_tokens
            completion_tokens = usage.completion_tokens
            total_tokens = usage.total_tokens
        result = json.loads(response.choices[0].message.content)
        success = True
        if dedup_cache_key:
            cache.set(dedup_cache_key, result, timeout=dedup_cache_ttl)
        return result
    finally:
        latency_ms = int((time.monotonic() - started) * 1000)
        # Deliberately only counts/ids/timings -- never the prompt, the transcript, or
        # the AI's raw response content (matches the logging middleware's existing
        # "no sensitive payloads" convention elsewhere in this codebase).
        logger.info(
            "ai_usage",
            feature=feature,
            model=model,
            tenant_id=str(tenant_id) if tenant_id else None,
            user_id=str(user_id) if user_id else None,
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            estimated_cost_usd=(
                _estimate_cost_usd(model, prompt_tokens, completion_tokens)
                if prompt_tokens is not None
                else None
            ),
            success=success,
            cache_hit=False,
        )
