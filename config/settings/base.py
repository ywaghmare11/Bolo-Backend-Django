"""
Base settings shared by every environment.
See https://docs.djangoproject.com/en/6.0/ref/settings/
"""

from datetime import timedelta
from pathlib import Path

import environ
import structlog
from celery.schedules import crontab

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env()
environ.Env.read_env(BASE_DIR / ".env")

SECRET_KEY = env("DJANGO_SECRET_KEY")
DEBUG = env.bool("DEBUG", default=False)
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=[])

# drf-spectacular emits W002 ("unable to guess serializer") under `check --deploy`
# for every plain APIView. That's the whole codebase by design -- views are thin,
# return the shared {data,message} envelope, and don't subclass GenericAPIView.
# The auto-generated schema is still valid; per-endpoint request/response bodies
# via @extend_schema are a tracked follow-up, not a prod-readiness blocker.
SILENCED_SYSTEM_CHECKS = ["drf_spectacular.W002"]


INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    # ASGI/WebSocket framework for apps.voice's Sarvam relay -- see ASGI_APPLICATION
    # below and config/asgi.py. The REST API is untouched, still served via
    # config.wsgi:application/Gunicorn; this only powers the separate "voice"
    # process (docker-compose.yml).
    "channels",
    "apps.common",
    "apps.platform_admin",
    "apps.tenants",
    "apps.users",
    "apps.auth",
    "apps.tasks",
    "apps.labels",
    "apps.evidence",
    "apps.comments",
    "apps.sticky_notes",
    "apps.broadcasts",
    "apps.notifications",
    "apps.audit",
    "apps.search",
    "apps.voice",
]

MIDDLEWARE = [
    # Genuinely first -- binds request_id/method/path/actor_id/tenant_id to
    # structlog's contextvars for the whole request, so every log line emitted
    # anywhere below (views, services, the exception handler) carries the same
    # correlation ids with no explicit passing. See apps/common/logging_middleware.py.
    "apps.common.logging_middleware.RequestLoggingMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Normalizes bolo-web's no-trailing-slash requests (the actual api-spec.md
    # contract) before URL resolution. See apps/common/middleware.py.
    "apps.common.middleware.NormalizeApiTrailingSlashMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # Last -- generic audit-log observer (CLAUDE.md Architecture Rules point 8). Does
    # its own URL resolution against apps.common.audit_route_config.AUDIT_ROUTE_CONFIG
    # rather than reading DRF-specific request attributes (request.tenant_id/request.user
    # are set on DRF's internal Request wrapper inside APIView.dispatch(), not on the
    # underlying HttpRequest this middleware sees -- they never propagate back out here).
    "apps.common.audit_middleware.AuditLogMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
# Was Django's unused default scaffold value until apps.voice's Sarvam relay --
# config/asgi.py now actually routes websocket traffic through this. The REST
# API keeps running on WSGI_APPLICATION/Gunicorn above; ASGI_APPLICATION is only
# ever used by the separate "voice" process (see docker-compose.yml).
ASGI_APPLICATION = "config.asgi.application"


# Database
# https://docs.djangoproject.com/en/6.0/ref/settings/#databases

DATABASES = {
    "default": env.db("DATABASE_URL"),
}


# Password validation
# https://docs.djangoproject.com/en/6.0/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]


# Internationalization
# https://docs.djangoproject.com/en/6.0/topics/i18n/

LANGUAGE_CODE = "en-us"
# Decides what "today" means, when Celery beat's crontabs fire and when AI budgets reset.
# Storage is unaffected: with USE_TZ, PostgreSQL still holds UTC.
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/6.0/howto/static-files/

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["apps.auth.authentication.CookieJWTAuthentication"],
    # IsTenantMember is a defense-in-depth marker (apps/common/permissions.py) --
    # request.tenant_id is already always set by CookieJWTAuthentication whenever a
    # request authenticates, so this doesn't change behavior for any view that
    # currently works; it only makes the "every view is tenant-scoped" rule visible in
    # permission_classes for views (Tasks, Evidence, ...) that never declared their own.
    # Every AllowAny view (OTP/refresh) and every PlatformAdmin view already declares
    # its own explicit permission_classes list, which fully replaces this default
    # rather than appending to it, so neither is affected by this addition.
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
        "apps.common.permissions.IsTenantMember",
    ],
    "DEFAULT_PAGINATION_CLASS": "apps.common.pagination.BoloPageNumberPagination",
    "PAGE_SIZE": 20,
    "EXCEPTION_HANDLER": "config.exception_handler.bolo_exception_handler",
    # drf-spectacular inspects views through this to build the OpenAPI schema
    # (GET /api/v1/schema/). It only reads view metadata -- no runtime behaviour change.
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    # Only apply throttling where a view opts in via throttle_classes/throttle_scope --
    # not a DEFAULT_THROTTLE_CLASSES global, since only a handful of endpoints need it.
    "DEFAULT_THROTTLE_RATES": {
        # Per-IP burst guard, layered on top of AuthService.request_otp's existing
        # per-email 60s resend cooldown (a DB timestamp check -- see apps/auth/services.py).
        # That check alone doesn't stop someone cycling through many emails from one IP;
        # this rate is enforced in Redis so it holds across multiple gunicorn workers/processes,
        # unlike DRF's in-memory cache which is per-process and useless beyond one worker.
        "otp_request": "5/min",
        # Brute-force guard on OTP verification -- the per-OTP-row 3-attempt lockout
        # (apps/auth/services.py) stops guessing a single OTP, but not an attacker
        # cycling across many emails/OTPs from one IP.
        "otp_verify": "10/min",
        "token_refresh": "30/min",
        # Cost control on the two OpenAI-calling endpoints -- a per-minute burst guard,
        # layered under the daily budget guard in apps/common/ai_provider.py.
        "ai_extract": "20/min",
        "search": "60/min",
    },
}

# OpenAPI 3 schema + browsable docs (ROADMAP.md Phase 13). The schema is generated
# from the DRF views on demand; keep the human contract in docs/api/api-spec.md as
# the source of truth and treat this as the machine-readable mirror of it.
SPECTACULAR_SETTINGS = {
    "TITLE": "BOLO Backend API",
    "DESCRIPTION": (
        "Task & delegation API for Indian teams. Django/DRF re-implementation of the "
        "BOLO backend -- same wire contract as docs/api/api-spec.md."
    ),
    "VERSION": "1.0.0",
    # The schema endpoint returns the spec itself; don't also embed a copy of it in
    # every Swagger/ReDoc HTML response.
    "SERVE_INCLUDE_SCHEMA": False,
    # Serve the Swagger UI / ReDoc JS+CSS from our own static files (vendored by
    # drf-spectacular-sidecar) instead of a jsdelivr CDN -- no external runtime dep.
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "REDOC_DIST": "SIDECAR",
}

# Redis-backed cache -- DRF's ScopedRateThrottle reads/writes through Django's default
# cache alias (django.core.cache.cache), so pointing "default" at Redis here is what
# makes the throttle actually shared across processes. Also the shared cache-aside
# backend for future read-heavy endpoints (Phase 12).
CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": env("REDIS_URL"),
        "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
    },
}

# Celery -- shares the same Redis instance as CACHES above (broker + result backend).
# Used today for the fire-and-forget audit-log write (apps/common/audit_middleware.py);
# CELERY_TASK_ALWAYS_EAGER lets config/settings/test.py run tasks synchronously so tests
# don't need a running worker.
CELERY_BROKER_URL = env("REDIS_URL")
CELERY_RESULT_BACKEND = env("REDIS_URL")
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TASK_ALWAYS_EAGER = env.bool("CELERY_TASK_ALWAYS_EAGER", default=False)

# Celery beat -- periodic jobs. Django's built-in settings-based scheduler (no
# django_celery_beat app installed) is enough for the jobs that exist so far.
CELERY_BEAT_SCHEDULE = {
    "sticky-note-retention-sweep": {
        "task": "apps.sticky_notes.retention_sweep",
        # Natural port of upstream's 24h setInterval (docs/architecture/domain-model.md
        # StickyNote section) -- once daily is enough since the retention window is 3 days.
        "schedule": crontab(hour=2, minute=0),
    },
    "sticky-note-reminder-sweep": {
        "task": "apps.sticky_notes.reminder_sweep",
        # REMINDER_FIRED needs to fire close to the note's own dueAt (any time of day),
        # not once a day like the retention sweep above -- every 15 minutes is prompt
        # enough without being wasteful (a judgment call; no SLA is documented upstream).
        "schedule": crontab(minute="*/15"),
    },
    "task-due-proximity-sweep": {
        "task": "apps.tasks.due_proximity_sweep",
        # ROADMAP.md Phase 8: "daily cron scanning tasks for TASK_DUE_TODAY/
        # TASK_DUE_TOMORROW/TASK_OVERDUE" -- once daily, early morning before most
        # users start their day (a judgment call; no specific time is documented).
        "schedule": crontab(hour=7, minute=0),
    },
    "ai-nudge-followup-sweep": {
        "task": "apps.notifications.ai_nudge_followup_sweep",
        # domain-model.md row 8c: "Fires every 6h, no office-hours gate."
        "schedule": crontab(minute=0, hour="*/6"),
    },
    "ai-nudge-due-proximity-sweep": {
        "task": "apps.notifications.ai_nudge_due_proximity_sweep",
        # domain-model.md row 8d: "Fires every 3h, no office-hours gate."
        "schedule": crontab(minute=0, hour="*/3"),
    },
    "celery-queue-depth-log": {
        "task": "apps.common.log_queue_depth",
        # Cheap visibility into whether the worker pool is falling behind -- there was
        # previously zero signal for this beyond a task simply taking longer to run.
        # Every minute is frequent enough for a CloudWatch Logs metric-filter alarm to
        # react promptly without generating meaningful log volume.
        "schedule": crontab(minute="*"),
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=15),
    "SIGNING_KEY": env("JWT_SECRET"),
    "ALGORITHM": "HS256",
}

# Refresh tokens are opaque, DB-backed (apps.auth.models.RefreshToken), not JWTs --
# see docs/ops/security.md Authentication section for the access+refresh design.
REFRESH_TOKEN_LIFETIME_DAYS = 7

COOKIE_SECURE = env.bool("COOKIE_SECURE", default=False)

EMAIL_BACKEND = env("EMAIL_BACKEND", default="django.core.mail.backends.console.EmailBackend")
# SES_FROM_EMAIL is present-but-empty in .env.example (SES not wired up yet) --
# `or` guards against that in addition to the truly-unset case.
DEFAULT_FROM_EMAIL = env("SES_FROM_EMAIL", default="") or "noreply@bolo.local"

# SMTP settings -- only read when EMAIL_BACKEND is the smtp backend. Local-dev-only
# stand-in for real transactional email (Gmail app-password SMTP, e.g.) so OTP mails
# actually land in an inbox during frontend testing, ahead of the real AWS SES wiring
# CLAUDE.md's tech stack table calls for in prod. Never used unless EMAIL_BACKEND is
# switched away from its console/SES defaults above.
EMAIL_HOST = env("EMAIL_HOST", default="")
EMAIL_PORT = env.int("EMAIL_PORT", default=587)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = env.bool("EMAIL_USE_TLS", default=True)

# Evidence file storage -- IAM-role-only via the default boto3 credential provider
# chain (see apps/common/storage.py), no separate access-key secret to manage, same
# pattern as SES above.
AWS_S3_BUCKET_NAME = env("S3_BUCKET_NAME", default="")
AWS_S3_REGION = env("AWS_S3_REGION", default="ap-south-1")

# Global Search's query-understanding layer (docs/api/global-search-ai-contract.md).
# Deliberately optional, not crash-on-missing like most required settings -- an empty
# key is the documented "AI unavailable" condition (apps/search/ai_classify.py falls
# back to a raw keyword classification, never a hard failure), not a misconfiguration.
OPENAI_API_KEY = env("OPENAI_API_KEY", default="")
# gpt-4o-mini shuts down on 2027-01-14; OpenAI names gpt-6-luna as its replacement.
# `or`, not just default=: a variable that is set but blank (as in the .env examples)
# would otherwise send an empty model name.
DEFAULT_OPENAI_MODEL = "gpt-6-luna"
OPENAI_SEARCH_MODEL = env("OPENAI_SEARCH_MODEL", default="").strip() or DEFAULT_OPENAI_MODEL

# Natural-language task field extraction (ROADMAP.md Phase 9, apps/tasks/ai_extract.py).
# Shares OPENAI_API_KEY with Search -- same "empty key = documented AI-unavailable
# fallback" contract, not a separate credential to provision.
OPENAI_EXTRACT_MODEL = env("OPENAI_EXTRACT_MODEL", default="").strip() or DEFAULT_OPENAI_MODEL

# AI cost guardrails (apps/common/ai_provider.py) -- applies to every feature that
# routes through chat_completion(), currently ai_extract + ai_classify. The per-minute
# ScopedRateThrottle above stops bursts; these stop sustained per-day spend, which a
# burst limit alone doesn't. Deliberately coarse (daily, not a token-bucket) -- a
# simple Redis INCR+TTL counter is enough for a guardrail, not a billing system.
AI_DAILY_LIMIT_PER_USER = env.int("AI_DAILY_LIMIT_PER_USER", default=50)
AI_DAILY_LIMIT_PER_TENANT = env.int("AI_DAILY_LIMIT_PER_TENANT", default=500)
# Output token cap passed as max_completion_tokens on every OpenAI call -- neither call site set
# one before this, so a pathological response had no upper bound on its own cost.
AI_MAX_OUTPUT_TOKENS = env.int("AI_MAX_OUTPUT_TOKENS", default=500)
# Approximate USD cost per 1M tokens (the unit OpenAI publishes its prices in),
# input/output, for the estimated_cost_usd field logged by ai_provider.py.
# Deliberately approximate -- good enough for trend/alerting, OpenAI's own
# billing dashboard is the source of truth for actual invoicing. Extend
# this table when a new model is introduced; an unlisted model logs cost as None
# rather than raising, since a slightly-stale cost table shouldn't ever fail a request.
# gpt-6-luna: standard prices checked on 2026-12-25 (cached input is cheaper, so real
# cost can be lower).
AI_COST_PER_1M_TOKENS_USD = {
    "gpt-6-luna": {"input": 0.10, "output": 0.50},
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
    "gpt-4o": {"input": 2.50, "output": 10.00},
}

# Sarvam speech-to-text WebSocket relay (apps/voice) -- migrated off the legacy
# Node backend, which used to own this. Empty SARVAM_API_KEY is a real,
# documented state (apps/voice/consumers.py rejects new connections cleanly
# with a "STT not configured" error rather than crashing), same "empty key =
# handled, not fatal" posture as OPENAI_API_KEY above -- deliberately not
# required-with-no-default like DJANGO_SECRET_KEY/JWT_SECRET, since a missing
# key here degrades one feature, not the whole app.
SARVAM_API_KEY = env("SARVAM_API_KEY", default="")
SARVAM_WS_URL = env("SARVAM_WS_URL", default="wss://api.sarvam.ai/speech-to-text/ws")
SARVAM_MODEL = env("SARVAM_MODEL", default="saaras:v3")
SARVAM_SAMPLE_RATE = env.int("SARVAM_SAMPLE_RATE", default=16000)
SARVAM_AUDIO_CODEC = env("SARVAM_AUDIO_CODEC", default="wav")

# Defaults match the Node implementation's previously-hardcoded values exactly
# (docs/ops/production-readiness-runbook.md has the full audit writeup of why
# each of these exists) -- preserved, not re-guessed, during the migration.
VOICE_WS_REQUIRE_AUTH = env.bool("VOICE_WS_REQUIRE_AUTH", default=True)
VOICE_WS_MAX_CONNECTIONS = env.int("VOICE_WS_MAX_CONNECTIONS", default=200)
VOICE_WS_IDLE_TIMEOUT_SECONDS = env.int("VOICE_WS_IDLE_TIMEOUT_SECONDS", default=60)
VOICE_WS_MAX_SESSION_MINUTES = env.int("VOICE_WS_MAX_SESSION_MINUTES", default=15)
VOICE_WS_MAX_AUDIO_BUFFER = env.int("VOICE_WS_MAX_AUDIO_BUFFER", default=200)
VOICE_WS_MAX_RECONNECT_ATTEMPTS = env.int("VOICE_WS_MAX_RECONNECT_ATTEMPTS", default=3)
VOICE_WS_RECONNECT_BACKOFF_MS = env.int("VOICE_WS_RECONNECT_BACKOFF_MS", default=300)

# Structured logging (ROADMAP.md Phase 10, guidelines.md's Logging section). Every
# log line is JSON with a "level" key -- both structlog.get_logger() calls (this
# project's own code) and plain stdlib logging.getLogger() calls (Django/Celery/
# third-party internals) end up going through the same formatter, via
# ProcessorFormatter.wrap_for_formatter as the last processor in structlog's own
# chain and the same JSONRenderer as the shared "foreign_pre_chain" for stdlib
# records -- one consistent output shape regardless of which logging API emitted it.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "json": {
            "()": structlog.stdlib.ProcessorFormatter,
            "processor": structlog.processors.JSONRenderer(),
            "foreign_pre_chain": [
                structlog.contextvars.merge_contextvars,
                structlog.stdlib.add_log_level,
                structlog.processors.TimeStamper(fmt="iso"),
            ],
        },
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "json"},
    },
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {
        # Django's own request-error logging is redundant with request_finished
        # (apps/common/logging_middleware.py) plus the exception handler's own
        # unhandled_error log -- kept at WARNING so it only surfaces things neither
        # of those already covers (e.g. startup/system checks).
        "django": {"handlers": ["console"], "level": "WARNING", "propagate": False},
    },
}

structlog.configure(
    processors=[
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
    ],
    logger_factory=structlog.stdlib.LoggerFactory(),
    wrapper_class=structlog.stdlib.BoundLogger,
    cache_logger_on_first_use=True,
)
