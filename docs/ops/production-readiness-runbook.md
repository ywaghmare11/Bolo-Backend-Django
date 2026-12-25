# Production-readiness runbook

Companion to the existing `docs/ops/` corpus (`deployment-django.md` for the CD
pipeline, `aws-deploy-from-scratch.md` for the reference AWS stack,
`observability.md`/`runbook.md` for day-to-day operation, `security.md` for the
auth/cookie design). This doc covers only what a staff-level production audit
(2026-09) found missing from that existing set — AI cost controls, disaster
recovery, the metrics/alerts this app should actually be watched by, and
troubleshooting for the guardrails that audit added. It does not restate anything
the docs above already own.

## AI cost controls

Every OpenAI call (task extraction, search query classification) routes through
`apps/common/ai_provider.py`, which layers three independent guardrails on top of
each other:

| Layer | Where | What it stops |
|---|---|---|
| Per-minute burst throttle | `DEFAULT_THROTTLE_RATES` (`ai_extract`, `search`) in `config/settings/base.py` | A client hammering the endpoint in a tight loop |
| Daily budget | `AI_DAILY_LIMIT_PER_USER` / `AI_DAILY_LIMIT_PER_TENANT` env vars, enforced via Redis counters in `ai_provider.check_ai_budget` | Sustained abuse the per-minute throttle doesn't catch (many requests spread across a day) |
| Output token cap | `AI_MAX_OUTPUT_TOKENS` env var, passed as `max_completion_tokens` on every call | A single pathological response ballooning cost |

No OpenAI call is made once either budget is exceeded. What the client sees depends
on the feature:

- **Task extraction** returns `429 {"code": "AI_BUDGET_EXCEEDED"}`.
- **Search** returns `200` with plain keyword results and logs
  `search_classify_budget_exhausted` (`tenant_id`, `user_id`; never the query). This
  fallback is not cached, so AI resumes as soon as the budget allows. An AI
  interpretation cached earlier is still used, because the cache is read first.
  Plain keyword matching does not understand person names or filters such as "high
  priority". Any other error from the budget check, such as Redis being down, still
  surfaces as an error.

To raise a limit, change
the corresponding env var and redeploy — there's no admin UI for this today,
matching this project's general "config via env, not a settings screen" pattern.

Every call also logs one `ai_usage` structured-log line (`feature`, `model`,
`tenant_id`, `user_id`, `latency_ms`, `prompt_tokens`, `completion_tokens`,
`total_tokens`, `estimated_cost_usd`, `success`) — **never** the prompt text, the
transcript, or the AI's raw response content. `estimated_cost_usd` comes from the
hardcoded `AI_COST_PER_1M_TOKENS_USD` table in settings (USD per one million
tokens, the unit OpenAI publishes) and is deliberately approximate;
OpenAI's own billing dashboard is the source of truth for actual invoicing. Extend that table when a new model is introduced — an unlisted model
logs cost as `null` rather than failing the request. Values logged before the
2026-12-25 fix are 1,000 times too high; divide them by 1,000 when comparing.

Task extraction (`ai_extract.py`) additionally dedup-caches identical repeat
input for ~30s, so an accidental double-submit doesn't spend a second OpenAI
call. Search classification already had its own 300s result cache before this
audit (keyed by query+source+user+tenant) and keeps using that instead of a
second, redundant caching layer.

### Timeouts and retries

| Setting | Value | Meaning |
|---|---|---|
| Retries | 0 | Exactly one attempt per call |
| Connect, write, pool | 2s each | `CONNECT_TIMEOUT_SECONDS` in `ai_provider.py` |
| Read | 8s | `AI_TIMEOUT_SECONDS` in `ai_extract.py` and `ai_classify.py` |

**Why retries are disabled.** The OpenAI SDK retries twice by default and waits up to
60s when a response carries `Retry-After`. An unresponsive OpenAI could hold a request
for about 25s, and a rate limit for over 120s. Past Gunicorn's 30s limit the worker is
killed, so the fallback never runs and the client gets an error. Even one retry would
still obey a 60s `Retry-After`.

**Fallback on any OpenAI failure.** Task extraction returns `200` with every field
`null`. Search returns `200` with plain keyword results, and that keyword-only result
stays in the search cache for up to 300s. Brief OpenAI problems that a retry used to
hide now reach the fallback; watch `ai_usage` lines with `success=false`.

**The read timeout is not a total deadline.** It limits the wait between pieces of
received data, so a server that keeps sending slowly can keep a request alive past 8s.
Each phase also has its own limit, and slow DNS or several unreachable addresses can add
time. Nothing in the app enforces a hard total; Gunicorn's 30s worker timeout is the
final stop.

### OpenAI model

Search and task extraction use `gpt-6-luna` (`DEFAULT_OPENAI_MODEL` in
`config/settings/base.py`). The previous model, `gpt-4o-mini`, shuts down on
**14 January 2027**; OpenAI names `gpt-6-luna` as its replacement.

| Request setting | Value | Why |
|---|---|---|
| `reasoning_effort` | always `none` | The model's own default is `medium`, which is slower and bills hidden reasoning tokens as output |
| `max_completion_tokens` | `AI_MAX_OUTPUT_TOKENS` | Replaces the deprecated `max_tokens` |
| `response_format` | strict `json_schema` | The JSON format OpenAI lists for this model; its JSON-mode documentation does not name GPT-6 |

**Not yet tested against the real API.** All tests use hand-written replies. If the model
rejected these requests, nothing would crash: extraction would return empty fields and
search would use keywords, both with `200`. The only sign is `ai_usage` lines with
`success=false`, so check those after the first deployment. Before relying on it, confirm
with a real key and made-up data:

- the account can use `gpt-6-luna`, and it accepts the three settings above and both schemas
- reasoning tokens are zero, and replies fit within `AI_MAX_OUTPUT_TOKENS`
- replies arrive within the 8s read timeout, including the first call with a new schema,
  which OpenAI says is slower
- answer quality for English, Hindi, misspellings, names, relative dates and vague queries
- logged cost agrees with OpenAI's billing dashboard

**A code deployment alone may not change the model in production.** Environment variables
override the code default, and `deploy-simple.yml` replaces only the image in the existing
ECS task definition, so variables set there by hand carry over. An old
`OPENAI_SEARCH_MODEL=gpt-4o-mini` would survive the deployment and fail after the shutdown
date. Before the next production deployment, check the web and worker task definitions and
the secrets they reference:

1. `OPENAI_SEARCH_MODEL` and `OPENAI_EXTRACT_MODEL` are absent, blank or `gpt-6-luna`.
2. `OPENAI_API_KEY` is present if AI should be on (`aws-deploy-from-scratch.md` does not set it).
3. After deploying, `ai_usage` lines show `model=gpt-6-luna` and `success=true`.

**The legacy Node backend is not migrated.** It hardcodes `gpt-4o-mini` in
`src/search/searchClassify.ts` and `src/voice/intent.js`, so an environment variable cannot
change it. `bolo-web` voice commands (`POST /voice/classify`) exist only there. If Node is
still in use, it needs its own model, token-limit, `reasoning_effort` and JSON-format change
plus voice testing before the shutdown date; otherwise both features drop to their non-AI
fallbacks.

## Disaster recovery

**Current state, honestly**: `docs/ops/aws-deploy-from-scratch.md` provisions RDS
with `--backup-retention-period 1` — a deliberate free-tier/demo choice for that
tutorial, not a production value. There is no rehearsed restore procedure and no
stated RPO/RTO anywhere in this repo's docs before this pass.

**Real-production recommendation**:
- Raise `--backup-retention-period` to 7–35 days when provisioning the real
  production RDS instance. Point-in-time recovery (PITR) is automatically
  available for the whole retention window at no extra cost beyond storage —
  there's no separate PITR toggle to remember.
- Restore procedure (point-in-time, into a **new** instance — RDS never restores
  in place):
  ```bash
  aws rds restore-db-instance-to-point-in-time \
    --source-db-instance-identifier <prod-instance-id> \
    --target-db-instance-identifier <prod-instance-id>-restore-$(date +%Y%m%d) \
    --restore-time <ISO-8601-timestamp> \
    --db-subnet-group-name <same-subnet-group> \
    --vpc-security-group-ids <same-sg>
  ```
  Then repoint the app's `DATABASE_URL` (an SSM Parameter Store update + ECS
  service restart, per `deployment-django.md`) at the restored instance once
  it's available, and decommission the old one after verifying data.
- **RPO**: effectively continuous, bounded by the PITR window (RDS replays the
  transaction log up to ~5 minutes before the requested restore time in the
  worst case).
- **RTO**: realistically 30–60 minutes unrehearsed (RDS instance restore time
  scales with database size, plus the time to repoint the app and verify) — this
  number is a guess until a real restore drill happens; run one and replace this
  estimate with a measured value.
- **Restore-drill checklist** (do this at least once before calling the system
  production-ready, and periodically after): restore to a scratch instance,
  point a throwaway ECS task at it, confirm the app boots and a few real queries
  return sane data, tear the scratch instance down, record how long it actually
  took.
- **S3**: the evidence/broadcast-image/profile-picture/voice-recording bucket has
  no versioning or lifecycle policy documented anywhere today — an accidental
  overwrite or delete (application bug, bad manual `aws s3` command) has no
  recovery path. Enable bucket versioning and a lifecycle rule that expires
  non-current versions after a reasonable window (e.g. 30 days) before real
  user data lives in it.

## Timezone

`TIME_ZONE = "Asia/Kolkata"` in `config/settings/base.py`, for every organisation. It decides
what "today" and "this week" mean, when Celery beat's jobs run (due-date emails at 07:00
India time) and when AI budgets reset. PostgreSQL still stores UTC, and log timestamps stay
in UTC.

- **Calendar dates:** use `timezone.localdate()`. Never call `.date()` on a value read from
  the database: it is UTC, so a task due at midnight India time gives the previous day.
- **API responses:** send datetimes through `apps/common/datetimes.py:api_datetime()`, which
  always produces `+05:30`. A test fails if a serializer, view or service formats one itself.
- **Restart web, worker and beat together** when deploying, so they agree on the day.

**Check before the first deployment with this setting.** The UTC version marked tasks
overdue on their due day if they had no time set. Nothing corrects them automatically: a task
stays `OVERDUE` until its due date is edited. This read-only query lists the ones still
wrong at the time it runs; the due day has passed for any others:

```python
Task.objects.filter(status="OVERDUE", due_date__date__gte=timezone.localdate())
```

**Known frontend issues, not fixed here** (`bolo-web`, needs its own change):

- `src/pages/DelegatedTasksPage/index.tsx` builds today, tomorrow and each due date with
  `toISOString().slice(0, 10)`, which is the UTC date. A date-only task shows under "Needs
  attention" a day early and drops out on its due day.
- `src/utils/applyVoiceFilters.ts` compares the first 10 characters of the API's date (now
  the India date) with today and tomorrow taken from `toISOString()` (the UTC date). The
  "due today" and "due tomorrow" voice filters are wrong between 00:00 and 05:30.
  Its "overdue" filter compares exact times, so a date-only task counts as overdue
  throughout its due day.

Both should use the browser's local date, as `TaskViewCard/utils.ts` already does.

## Metrics and alerts

No new metrics library is being added here (django-prometheus/Sentry stay
deliberately deferred pending a real external account, per this project's own
prior decision) — everything below is either already-native AWS monitoring or a
CloudWatch Logs metric filter over a structured log line this app already emits.

| Signal | Source | Suggested alarm |
|---|---|---|
| API latency / 5xx rate | ALB target group CloudWatch metrics | p95 latency and 5xx-rate thresholds, per `deployment-django.md` §9's existing monitoring section |
| RDS CPU / connections / storage | Native RDS CloudWatch metrics | Standard RDS alarm set (CPU > 80%, free storage low, connection count approaching max) |
| Redis (ElastiCache) health | Native ElastiCache CloudWatch metrics | Evictions > 0, CPU high, connected-clients near limit |
| Celery queue depth | New `celery_queue_depth` log line (`apps/common/tasks.py`, every 1 min via beat) | Metric filter alarming if depth stays elevated for N consecutive minutes — a growing number means workers are falling behind |
| Celery task failures | Existing `celery_task_failed` log line (`config/celery.py` signal handler) | Metric filter on failure-rate over a window |
| AI failures / cost | New `ai_usage` log line, `success=false` and `estimated_cost_usd` fields | Metric filter on failure rate; a rolling-sum-of-`estimated_cost_usd` filter as an early warning before the daily budget guard itself trips |
| WebSocket connections/rejections | Once the voice-WS-service auth fix lands (see below) — its own connection-count/rejection-count log lines | Alarm on a rejection-rate spike (could mean a client bug, or an actual attack) |
| Host resources (CPU/memory/disk) | ECS/Fargate task CloudWatch metrics (container insights) | Standard resource-pressure alarms |

## Troubleshooting quick-reference

- **AI suggestions are empty, or search ignores names and filters, with no errors shown**:
  look for `ai_usage` lines with `success=false`, then the `task_extract_ai_unavailable` or
  `search_classify_ai_unavailable` warning beside them for the cause. A 404
  `model_not_found` means the configured model is retired or unavailable to the account;
  see "OpenAI model" above.
- **`429 AI_BUDGET_EXCEEDED` on `/tasks/extract`, or `search_classify_budget_exhausted`
  in the logs** (search itself returns `200`): the caller's tenant or user hit
  `AI_DAILY_LIMIT_PER_TENANT`/`AI_DAILY_LIMIT_PER_USER` for the day. Check the
  `ai_usage` logs for that tenant/user to see whether it's legitimate heavy use
  (raise the limit) or something spinning in a retry loop (fix the caller).
  Counters reset at midnight India time.
- **`429` on `/tasks/extract`, `/search/*`, `/auth/verify-otp`, `/auth/refresh`
  without an `AI_BUDGET_EXCEEDED` code**: the per-minute `ScopedRateThrottle` on
  that endpoint's scope tripped instead — a burst, not a daily-budget issue. See
  `DEFAULT_THROTTLE_RATES` in `config/settings/base.py`.
- **A WebSocket voice session fails to connect** (once the Node service's auth
  fix, described below, has landed): check for a `ws_auth_rejected` log line on
  that service — it names the reason (missing/invalid cookie, bad origin). If
  `WS_REQUIRE_AUTH` is set to `false`, auth enforcement is off entirely (the
  kill switch); confirm it wasn't left off after an incident.
- **`celery_queue_depth` climbing steadily**: workers are falling behind. Check
  `celery_task_failed` volume first (a task stuck in a retry loop can look like
  "queue depth" when it's really "one task retrying forever" — every task in
  this codebase now has an explicit `time_limit` specifically to bound that).
  If it's genuine volume, scale worker replicas.

## Load testing

See `docs/ops/load-test/k6-load-test.js` and its header comment for how to run
it against a staging stack and what to read afterward (k6's own p50/p95/p99 +
error-rate summary, `pg_stat_activity`, `redis-cli INFO`, the `celery_queue_depth`
log, and `ai_usage` log volume/latency/cost for the AI endpoints specifically).
Not wired into CI — a manual/occasional tool, run before a launch or a known
traffic-shape change, not on every PR.

## Voice WebSocket service — scope note

The Sarvam speech-to-text proxy (`/ws`) is **not** part of this Django repo — it
lives in the sibling Node/Express `bolo-backend` (`src/index.ts`), which this
audit also touched because it's the single most severe finding in the whole
review: that endpoint had zero authentication, origin validation, or connection
limits, meaning anyone who could reach it could hold open unlimited sessions
against a paid external API for free. The fix (cookie-based auth reusing this
app's own JWT, an origin check, a connection cap, an idle timeout, and a max
session duration — shipped behind a `WS_REQUIRE_AUTH` kill switch and a
shadow-mode rollout) lives in that other repo's own commit history, not here.
This section exists so anyone reading this Django repo's runbook knows that
piece of the product exists and where to find it, since nothing in this repo's
own code or docs otherwise mentions it.
