# bolo-backend-django — Build Roadmap

> This project's real purpose: an interview-ready portfolio piece. "I built a task-delegation SaaS backend — React frontend, Django/DRF backend, Postgres, Redis, Celery, JWT auth, full-text search, and an OpenAI-powered feature." Every phase below is written so you can explain the **why**, not just ship the **what** — that's what gets tested in a 3+ YOE interview.
>
> Decisions locked in for this build:
> - **Search:** Postgres full-text search (`SearchVector`/`SearchRank`) + `pg_trgm` for fuzzy matching — no Elasticsearch. Zero extra infra, still a legitimate senior-level answer.
> - **OpenAI:** Natural-language → structured task extraction ("remind Raj to submit the fee report by Friday" → `{title, assignee_hint, due_date, priority}`), called async via Celery so it never blocks a request, with a timeout + fallback to manual entry if the API fails or times out.

Each phase ends with a **"talking points"** line — memorize these, they're the actual interview answer, not the code.

---

## Phase 0 — Bootstrap

- `python -m venv .venv` + activate, `pip install django djangorestframework psycopg[binary] django-environ`
- `django-admin startproject config .` then restructure into `config/` (settings/urls/celery) + `apps/` per `CLAUDE.md`
- `requirements/base.txt`, `dev.txt`, `prod.txt`, `test.txt`
- `.env.example` + `django-environ` wired into `config/settings/base.py`, split `dev.py`/`prod.py`/`test.py`
- Git init, `.gitignore` (`.venv`, `.env`, `__pycache__`, `*.pyc`)
- Local Postgres: create a **fresh** `bolo_django` database (not the Node backend's DB)

**Talking point:** why settings are split per environment instead of one file with `if DEBUG` branches (explicit is better than implicit, prevents prod accidentally inheriting a dev-only setting).

---

## Phase 1 — Domain models (port from `docs/reference/schema.prisma.reference`)

- One Django app per bounded context: `tenants`, `users`, `auth`, `tasks`, `labels`, `evidence`, `comments`, `sticky_notes`, `broadcasts`, `notifications`, `audit`, `common`
- Every model: UUID PK, `created_at`/`updated_at`, `Meta.db_table` matching the original snake_case table name
- FKs per `docs/architecture/domain-model.md`; self-referencing `Task.parent_task` for subtasks
- `makemigrations` per app, `migrate` against the fresh DB
- Register everything in Django admin (fast way to eyeball data before any API exists)

**Talking point:** why you kept the Node backend's table/column naming even though Django doesn't require it (contract parity — if you ever needed to cut over `bolo-web` to this backend, response shapes are unaffected by internal renames, but keeping DB naming consistent made porting `domain-model.md` mechanical instead of error-prone).

---

## Phase 2 — Auth: OTP + JWT (httpOnly cookie) + Redis-backed throttling

- `OtpCode` model + `AuthService`: generate 6-digit OTP, expiry (5 min), store, email via console backend in dev / SMTP in prod
- `djangorestframework-simplejwt` for token issuance, **custom `CookieJWTAuthentication`** class (simplejwt defaults to `Authorization: Bearer` header — you need httpOnly cookie to match the product's actual security model)
- JWT custom claims: `tenant_id`, `org_role_level` — decoded once per request, exposed as `request.tenant_id`
- Redis-backed DRF throttle (`ScopedRateThrottle` with `CACHES` pointed at Redis) on the OTP-request endpoint — stops OTP-spam abuse
- `HasOrgRole` and `IsTenantMember` custom permission classes

**Talking point:** why JWT lives in an httpOnly cookie instead of `localStorage` (XSS can't read it), and why the rate limiter needs a shared backend like Redis instead of in-memory (in-memory throttling is per-process — useless the moment you run more than one gunicorn worker).

---

## Phase 3 — Tasks: the hero CRUD + query optimization + indexing

- `TaskViewSet` (or generic APIViews) → `TaskService` → `TaskRepository`
- Business rules enforced in the service layer: title immutable, two-step completion (DoneA→DoneD), no reassignment once subtasks exist, cascade-cancel to non-DoneD subtasks, no rejection state
- **Indexes:** composite index on `(tenant_id, status)` (every list view filters both), index on `assignee_id` and `due_at` (dashboard "due this week" query), partial index on `is_archived=False` if Postgres version supports it — document *why* each index exists as a migration comment
- **Query optimization:** `select_related('assigner', 'assignee', 'main_label')` + `prefetch_related('subtasks', 'evidence', 'comments')` in the repository — write a `pytest` test using `django_assert_num_queries` that fails if someone reintroduces an N+1
- Wire `AuditService.log()` for every state transition (create/update/status-change/reassign)

**Talking point:** walk through one query with `EXPLAIN ANALYZE` before/after adding the composite index — this is the single most common senior-Django interview question ("tell me about a time you fixed a slow query").

---

## Phase 4 — Pagination

- Default `PageNumberPagination` (page size 20, max 100) to match the original API contract for most list endpoints
- `CursorPagination` for the infinite-scroll feeds (mirrors `bolo-web`'s `useInfiniteFetch`) — stable ordering key (`created_at`, `id`) required for cursor pagination to be correct under concurrent writes

**Talking point:** page-number vs cursor vs offset pagination trade-offs — page/offset break under concurrent inserts (skipped/duplicated rows), cursor doesn't, but cursor can't jump to "page 5" directly. Pick per endpoint, not globally.

---

## Phase 5 — Supporting entities

- `ProjectLabel` (main labels) + `TaskPersonalLabel` (private, both assigner/assignee can add)
- `Comment` (full CRUD, author-only edit/delete)
- `Evidence` — S3 pre-signed PUT/GET via `boto3`, MIME/extension validated server-side, files never proxied through Django
- `StickyNote` — private, `due_at` set = acts as reminder, no separate reminder entity

**Talking point:** why evidence upload uses pre-signed URLs instead of proxying the file through Django (keeps large uploads off your app server's request/response cycle entirely).

---

## Phase 6 — Broadcast Notices

- `canBroadcast`-gated publish, mandatory audience scope, `message_json` + `message_html` (sanitize with `bleach`)
- Celery beat task: hides/expires notices exactly 1 day after publish (don't rely on a `WHERE published_at > now() - interval '1 day'` filter everywhere — a scheduled job that flips a status is easier to reason about and test)
- `BroadcastAcknowledgement` — COUNT only exposed to sender

**Talking point:** why an actual scheduled job instead of a query-time filter for the 1-day expiry (single source of truth for "is this visible," testable in isolation, and cheap to change to a configurable TTL later).

---

## Phase 7 — Cross-entity search — SUPERSEDED, see `docs/api/api-spec.md` §13

> **Built 2026-08-12, to a different design than the plan below.** This section described the plan *before* `docs/` was re-synced from upstream on 2026-08-03; that sync brought in `api-spec.md` §13 and `docs/api/global-search-ai-contract.md`, verified directly against the real `bolo-backend` source — a materially different, already-shipped design (two endpoints, not one; Task+Sticky only, not four entity types; an OpenAI `gpt-4o-mini` query-understanding layer + plain `ILIKE`, not Postgres FTS/`pg_trgm`). Flagged as a real conflict rather than silently picked; the user chose "build to api-spec.md's contract, with real OpenAI" over this plan. Same kind of deliberate-deviation note as `docs/ops/security.md`'s auth section. Implemented in `apps/search/` — see `changelog.md`'s 2026-08-12 entry for the full breakdown. The bullets below are kept for reference/talking-point value only; they were **not** built.
>
> - ~~Add a `search_vector` (`SearchVectorField`) to `Task`, `StickyNote`, `Comment`, `BroadcastNotice`; populate via a `pre_save`/`post_save` signal or a Postgres trigger (`django.contrib.postgres.indexes.GinIndex`)~~
> - ~~Enable `pg_trgm` extension (migration: `TrigramSimilarity` for typo-tolerant partial matches, e.g. "meting" → "meeting")~~
> - ~~Single `GET /api/v1/search?q=...` endpoint: fan out across the four search-enabled models (tenant-scoped!), rank with `SearchRank`, merge + paginate results by type~~
> - ~~GIN index on each `search_vector` column~~
>
> **Talking point, still valid even though this exact plan wasn't built:** why Postgres FTS instead of Elasticsearch at this data volume (no second service to run/sync/monitor, ACID-consistent with the source data — no reindex lag — and `pg_trgm` covers the fuzzy-match case Elasticsearch would otherwise be reached for). The design that *was* built raises the adjacent talking point instead: why an LLM query-understanding layer in front of plain `ILIKE` rather than Postgres FTS/trigram ranking — cheaper to reach acceptable fuzzy-match quality without a `search_vector`/GIN-index migration, at the cost of a real external dependency (cost, latency, data leaving India for the OpenAI call) and non-deterministic behavior that the deterministic Levenshtein-fallback layer exists specifically to bound.

---

## Phase 8 — Notifications, Celery, Redis — complete, see `changelog.md` 2026-08-16

- [x] `Notification` model + `dispatch_notification()` service — the only write path, called from every task/broadcast state-changing service (built in Phase 2/3)
- [x] Celery + Redis as broker (built in `feature/roadmap-hardening`, 2026-07-23)
- [x] `TASK_REMINDER` (manual, `POST /tasks/:id/remind`) — built in Phase 3
- [x] Celery beat: daily cron scanning tasks for `TASK_DUE_TODAY`/`TASK_DUE_TOMORROW`/`TASK_OVERDUE` → in-app notification + email — `apps/tasks/tasks.py:task_due_proximity_sweep`, built 2026-08-12. Also closes a related latent gap found while building it: the `OVERDUE`→`OPEN`/`IN_PROGRESS` auto-revert-on-due-date-edit business rule had no implementation until this session, since nothing had ever set `OVERDUE` before.
- [x] `apps/sticky_notes/tasks.py:sticky_note_reminder_sweep` — `REMINDER_FIRED` for `StickyNote.dueAt`, same session (not originally itemized in this phase, but the same "due-proximity sweep" shape, and `REMINDER_FIRED` had been sitting unbuilt since the Sticky Notes slice)
- [x] Task retry policy: `autoretry_for=(SMTPException,)`, exponential backoff, max retries — and idempotency via persisted one-shot DB guards (`Task.due_today_notified_at`/`due_tomorrow_notified_at`, `StickyNote.reminder_fired`), not a cache/TTL — don't double-send if a retry fires after a partial success
- [x] `AI_NUDGE_FOLLOWUP`/`AI_NUDGE_DUE_PROXIMITY` — the recurring skip-cap/escalation nudge feed (`GET /nudges`, `POST /nudges/:id/skip`, `POST /nudges/skip-all`, `NudgeSkipCounter`) — built 2026-08-16, `apps/notifications` (`nudge_rules.py`, `services.py:NudgeService`, `tasks.py`'s two Celery beat sweeps). Not built: the "first-login-of-the-day fast-track" interval-gate bypass from `domain-model.md` — designed for the original Node backend's single continuous-tick sweep, doesn't map onto this project's fixed-crontab-per-sweep-type shape; see `changelog.md` 2026-08-16.
- [x] **General Notification panel** (`GET /notifications`, `PATCH /notifications/:id/read`, `POST /notifications/mark-all-read`, `GET /notifications/unread-count`) — this phase's own bullets above never itemized it, but it's been in `docs/api/api-spec.md` §11 since Phase 1 and had zero views/urls until this session found the gap during a 2026-08-22 docs re-sync. Built 2026-08-22, `apps/notifications` (`NotificationService`, mounted at `/api/v1/notifications/` alongside the `/api/v1/nudges/` mount already there). `dispatch_notification()` — the write side — needed no changes; this only added the read API on top of it.

**Talking point:** idempotent task design — a Celery task can and will run more than once (worker crash after side-effect but before ack); design the notification-send to be safe to repeat (dedupe key, or check-then-act guarded by a unique constraint) rather than assuming exactly-once delivery. What was actually built: persisted per-row "already notified" flags, set only after a successful dispatch — a retry after a mid-sweep failure only reprocesses rows that never got marked, which is naturally idempotent without needing a separate dedupe-key table.

---

## Phase 9 — OpenAI: natural-language task extraction — complete, see `changelog.md` 2026-08-24 (2), branch `feature/openai-task-extraction` (not yet merged/pushed — held per user request pending walkthrough)

- [x] `POST /api/v1/tasks/extract` — raw text (voice transcript or typed input) in, `{title, assigneeHint, dueDate, priority}` suggestion out for a create-task form to pre-fill; never persists a task itself. `apps/tasks/ai_extract.py` (new), `docs/api/api-spec.md` §23 (new — no upstream equivalent to port).
- [x] **Documented choice: synchronous call with a tight timeout (`AI_TIMEOUT_SECONDS = 8`), not a Celery job the frontend polls.** This phase's own two bullets below presented both as options; Celery's job-id/poll shape would need a second endpoint (`GET /tasks/extract/:jobId`) this project's contract doesn't have, purely to work around a call that already degrades in-process. Matches `apps/search/ai_classify.py`'s existing precedent (same synchronous-plus-timeout shape, already proven in this codebase for Search).
- [x] Fallback: `OPENAI_API_KEY` unset (this dev sandbox's actual state), an AI timeout/error, or malformed/non-dict AI JSON all resolve to the same all-`null` response — always `200`, never blocks or errors task creation. One mockable boundary, `call_openai_extract()`, isolates the real `openai` package call, mirroring `apps/search/ai_classify.py:call_openai_classify`.
- [x] `assigneeHint` is the extracted name as-is, **not** resolved against the tenant roster (deliberately simpler than Search's Levenshtein/roster-grounded `resolve_person` — the frontend's own assignee picker does that lookup; a wrong hint here just means picking a different dropdown entry, never a silently wrong assignment).
- [ ] Redis prompt caching — left as the documented optional talking point this phase itself flagged as optional; not built.

**Talking point:** graceful degradation — the core product (create a task) must work with OpenAI completely down. This is the difference between "I called an API" and "I designed a resilient integration."

---

## Phase 10 — Audit logging + observability — complete, see `changelog.md` 2026-08-25, branch `feature/structured-logging-observability` (not yet merged/pushed)

- [x] **Audit logging half was already built** — back in `feature/roadmap-hardening` (2026-07-23), as a generic `AuditLogMiddleware` + static route-config table (`apps/common/audit_middleware.py`/`audit_route_config.py`), not `AuditService.log()` calls from the service layer as this bullet originally described. Deliberately the opposite shape, matching upstream's own 2026-07-14 W98/W99 redesign — see CLAUDE.md Architecture Rules point 8. Nothing rebuilt here; this session's own investigation confirmed it was already the real gap-free implementation, not a stale doc claim.
- [x] **Structured logging (`structlog`) with request-id/tenant-id/actor-id correlation** — the actual gap (there was a literal `# TODO(structlog): swap once structlog lands` comment sitting in `config/exception_handler.py`, and no `LOGGING` dict existed in settings at all). New `apps/common/logging_middleware.py:RequestLoggingMiddleware`, genuinely first in `MIDDLEWARE`, binds `request_id`/`method`/`path`/`actor_id`/`tenant_id` to `structlog.contextvars` for the whole request and logs one `request_finished` summary line per request matching `guidelines.md`'s documented JSON shape exactly. Both `structlog.get_logger()` calls (this project's own code) and plain stdlib `logging.getLogger()` calls (Django/Celery/third-party internals) render through the same JSON formatter and pick up the same contextvars — verified live: even Django's own internal error log line came out carrying `tenant_id`/`actor_id`/`request_id`.
- [x] **Celery task start/finished/failed logging** — via `task_prerun`/`task_postrun`/`task_failure` signal handlers in `config/celery.py`, not hand-added log calls inside each of the ~6 existing `@shared_task` functions across `apps/{tasks,notifications,broadcasts,sticky_notes,common}/tasks.py`. Same "generic observer, hook in once" shape as the audit middleware.
- [x] **Real bug found and fixed while building this**: `decode_access_cookie()` (the helper both middlewares use to read caller identity outside DRF's request wrapper, moved to new `apps/common/request_identity.py`) indexed `token["userId"]`/`token["tenantId"]` unguarded — the exact same class of bug already fixed once in `apps.auth.authentication.CookieJWTAuthentication` (2026-08-23, `PlatformAdmin`'s `admin_token` presented as the tenant cookie). It was latent in `audit_middleware.py` since July because that middleware only decodes the cookie for routes present in `AUDIT_ROUTE_CONFIG`; the new logging middleware calls it on *every* request, immediately exposing it via a real test failure. Fixed with the same claim-presence guard, caught by a new cross-auth-space regression test rather than a bug report.
- [ ] `django-prometheus` metrics, Sentry — scoped out this pass, user's explicit call: both need a real external account (metrics scraper / Sentry DSN) this dev sandbox doesn't have, so they'd be inert config with nothing to verify against, unlike `structlog` which is fully self-contained and demoable today.

**Talking point:** audit log is written via a Celery task (`write_audit_log_task.delay(...)`), fire-and-forget, **not** the same DB transaction as the business change it records — documented in `guidelines.md`'s Audit Logging section as the deliberate trade-off (Django has no equivalent of Express's post-response hook, so a queued Celery task after the response is formed is the idiomatic substitute for "never blocks or rolls back the parent request"). Know this was a documented choice, not an oversight, when asked about it.

---

## Phase 11 — Testing

- `pytest-django` + `factory_boy`, real Postgres test DB (no DB mocking)
- Service-layer unit tests for every business rule (title immutable, reassignment blocked, cascade cancel, etc.)
- API tests via DRF test client for contract shape
- `django_assert_num_queries` tests on the Task list/detail endpoints — this is your proof-of-work for Phase 3's optimization claims

**Talking point:** a query-count regression test is more valuable than most people realize — it turns "I optimized this once" into "this can't silently regress."

---

## Phase 12 — Caching

- Redis cache-aside for read-heavy, write-light endpoints (dashboard counts, label lists) — explicit `cache.get`/`cache.set` with a documented TTL and invalidation on the relevant write path (not a blanket cache-everything approach)

**Talking point:** cache invalidation strategy — explain exactly which write paths call `cache.delete()`/`cache.set()` and why a TTL alone isn't enough for correctness here.

**Built 2026-08-27** (`feature/redis-caching`) — `apps/common/caching.py` holds the key builders + `bust_*` helpers. `GET /tasks/counts` cached per `(tenant, user)` with a 5-min TTL, busted from every mutating `TaskService` method (`create`/`update`/`delete`/`accept`/`done_a`/`done_d`/`cancel`/`create_subtask`) and the `task_due_proximity_sweep` `OPEN→OVERDUE` transition — reassignment and cascade-cancel/-delete bust every affected user (old + new assignee, subtask participants). Label list cached per creator with a 10-min TTL (one entry serves `/labels/mine`, `/labels/shared`, and the task-detail `myPersonalLabels`), busted on label create/rename/recolor/delete. 13 new tests. Full breakdown in `changelog.md`'s 2026-08-27 (2) entry.

---

## Phase 13 — Dockerization, CI, API docs

- `docker-compose.yml`: `web` (gunicorn), `worker` (celery), `beat` (celery beat), `redis`, `postgres`
- GitHub Actions: lint (`ruff`), test (`pytest`), `makemigrations --check --dry-run` (catches missing migrations in CI)
- `drf-spectacular` for OpenAPI schema + Swagger UI — keep in sync with `docs/api/api-spec.md`

**Talking point:** `makemigrations --check` in CI — a cheap gate that catches "forgot to commit a migration" before it becomes a production incident.

**Built 2026-08-28** (`feature/docker-ci-apidocs`) — multi-stage `Dockerfile` (non-root, static baked in) + `docker-compose.yml` (web/worker/beat/db/redis, verified `up --wait` on a real daemon). CI `.github/workflows/ci.yml`: `ruff`, `pytest`+`makemigrations --check` against real Postgres/Redis, `pip-audit` (caught a real Django CVE → bumped to 6.0.8), and a Docker build + `check --deploy`. CD `.github/workflows/deploy.yml` committed **disabled** — reference AWS ECS Fargate path (OIDC → ECR → one-off migrate task → rolling service update). `drf-spectacular` (+ sidecar, no CDN) at `/api/v1/schema/` · `/docs/` · `/redoc/`. The full step-by-step deploy/CI-CD writeup is in **`docs/ops/deployment-django.md`** (this project's own runbook, not the inherited Node one). Full breakdown in `changelog.md`'s 2026-08-28 entry.

---

## Phase 14 — Interview cheat-sheet

Once the above is built, write a one-page `INTERVIEW_NOTES.md`: for each starred talking point above, a 2-3 sentence spoken answer. Practice saying them out loud, not just reading them — this is the actual deliverable of this whole roadmap.

---

## Phase 15 — Platform Admin Console: 3-tier RBAC, audit trail, multi-format onboarding (added 2026-08-23)

Not in the original roadmap — this phase exists because `PlatformAdmin`'s real purpose only became clear once the actual business model was spelled out (see `changelog.md` 2026-08-23 (2) and (3) for the full narrative). Worth stating precisely, because it's the single best "how did you think about multi-tenancy" interview answer this project has:

> **Integrate18** (the vendor/dev shop building BOLO) delivers the product to **AIBIGO Institute Pvt Ltd** (the client). AIBIGO is not a `Tenant` — AIBIGO *operates* BOLO as a business, onboarding their own customers (colleges, CA/CS firms) as `Tenant` rows. This is a standard **B2B2C / operator-reseller** SaaS shape (same pattern as Shopify Plus + agencies, or a white-label LMS vendor whose client resells seats to individual schools) — three distinct access tiers, not two:

| Tier | Who | Mechanism | Status |
|---|---|---|---|
| 1. Vendor/infra | Integrate18 engineers | Django's built-in `/admin/` (`is_staff`/`is_superuser`) | Already exists, free from Django |
| 2. Operator/superadmin | AIBIGO's own ops team | `PlatformAdmin` (`admin_token`, `apps/platform_admin`) | Core CRUD built 2026-08-23 — see below for what's left |
| 3. Tenant-internal | Each college/firm's own staff | `TenantMembership.role_level` (`TOP`/`MID`/`EXECUTOR`) | Built since Phase 1 |

### 15a — RBAC on `PlatformAdmin` itself — ✅ built 2026-08-29, see `changelog.md` 2026-08-29 (3)

- `PlatformAdmin.role` field. **Scope decision (2026-08-23): implement `SUPER_ADMIN` only for now** — AIBIGO's first ops person is the only real actor today; add `SUPPORT_ADMIN`/`VIEWER` later if/when AIBIGO actually needs to split access within their own team, not speculatively.
- Carried in the JWT payload (`{adminId, email, isPlatformAdmin, role}`) — no extra DB hit per request, same pattern as tenant-user `roleLevel`.
- A `HasPlatformAdminRole([...])` permission-class factory, structurally identical to the existing `HasOrgRole([...])` factory (`apps/common/permissions.py`) — same shape, one tier up. Even with only one role today, build the factory now so adding a second role later is a one-line change at each protected view, not a refactor.

### 15b — Un-defer: `AuditLog` for `PlatformAdmin` actions — ✅ built 2026-08-29, see `changelog.md` 2026-08-29 (4)

Deferred on 2026-08-23's initial build as out of scope; **re-scoped in per the corrected business model** — once AIBIGO's own team (not Integrate18) is the one creating tenants and adding/removing members, "who at AIBIGO did what, when" is a real accountability requirement, not a nice-to-have. Requires extending the generic audit middleware (`apps/common/audit_middleware.py`) to resolve a **second actor source** — it currently only decodes the tenant-user `token` cookie to find `actorId`/`tenantId`; it needs an equivalent path for `admin_token` → `actorType: PLATFORM_ADMIN`, `actorId: null` (a `PlatformAdmin` isn't a `User` row), with the admin's identity captured in the audit row's `metadata` instead. `AuditAction.TENANT_CREATED`/`MEMBER_ADDED`/`MEMBER_REMOVED` already exist in the enum (confirmed present since Phase 1) — this is config-table wiring, not new schema.

**Built:** `config` key `actor: "platform_admin"` on the three route rows → middleware calls `decode_admin_cookie` (new, in `apps/common/request_identity.py`), sets `actor_type = PLATFORM_ADMIN` / `actor_id = None` / `metadata = {platformAdminId, platformAdminEmail}`. `AuditLog.tenant` (required) resolved from the target tenant via `tenant_id_kwarg` (member routes) or `tenant_id_resolver` (create-tenant). `write_audit_log_task` gained optional `actor_type`/`metadata` kwargs — every other route unchanged. `MEMBERS_BULK_IMPORTED` deferred to 15c. 7 new tests, no schema change.

### 15c — Multi-format bulk import (Excel `.xlsx` + CSV + JSON) — a small ETL pipeline — ✅ built 2026-08-29, see `changelog.md` 2026-08-29 (5)

**Built:** `POST /platform-admin/tenants/:tenantId/members/import` (multipart `file`). New `apps/platform_admin/etl.py` — `extract()` (one DataFrame regardless of format; xlsx via `pd.read_excel(engine="openpyxl")`, csv `utf-8-sig` → `latin-1` fallback, json array or `{members:[...]}`) → `transform()` (alias-normalised headers, `BOOL_MAP` coercion, vectorised `str.match`/`isin` validation, within-file dedup by email keeping the last, formula-injection neutralisation for `= + - @`, `MAX_ROWS`/required-column whole-file guards) → Load in `PlatformAdminTenantService.bulk_import_members` (idempotent `update_or_create` by email, 100/transaction). `pandas` + `openpyxl` added (numpy rides in as a pandas dep, not pinned separately), both lazy-imported. `MEMBERS_BULK_IMPORTED` audit row wired via a new `metadata_response_fields` config key that folds `{created, updated, skipped}` into `AuditLog.metadata`. 30 new tests (ETL unit + API E2E for all three formats). **Department assignment deliberately out of scope** for import. Reference design below kept for the write-up.

This is deliberately framed as **ETL (Extract → Transform → Load)**, not "file upload handling" — it's the same shape as a real data-engineering pipeline, just small-scale, and that's the correct term to use for it (resume/interview value: "built a multi-format data ingestion pipeline" is a stronger, more precise claim than "added CSV import").

```
EXTRACT              TRANSFORM                                    LOAD
────────             ─────────────────────────────────            ────
.xlsx ──┐            1. Normalize headers                         Validated,
.csv  ──┼─► DataFrame 2. Clean/coerce types                   ──►  deduped rows
.json ──┘            3. Validate (vectorized where possible)       → Django ORM
                      4. Dedup within file                           upsert
                      5. Neutralize formula-injection risk
```

**Extract** — one shared output shape regardless of source format:
- Excel: `pd.read_excel(file, engine="openpyxl")`. Real gotchas to handle, not just the happy path: multiple sheets (which one is the data?), a title row above the real header row, merged cells producing `NaN` in the cells beneath them.
- CSV: `pd.read_csv(file, encoding="utf-8-sig")` — the `-sig` variant eats a UTF-8 BOM automatically (the most common "why did my first header get mangled" bug from Excel-exported CSVs); fall back to `latin-1` on `UnicodeDecodeError`.
- JSON: plain `json.loads()` + a DRF serializer, not pandas — JSON is already structured, so pandas' value-add (handling messy tabular data) doesn't apply here. Worth being explicit about this choice rather than reaching for pandas everywhere by default.
- New dependency: `pandas` (+ `openpyxl`, already implied by the Excel engine above).

**Transform** — the substantive part:
```python
# Header normalization -- map every messy real-world variant to one canonical name
df.columns = df.columns.str.strip().str.lower()
df = df.rename(columns={"e-mail": "email", "email address": "email", "role": "role_level", ...})

# Type coercion -- a "boolean" column from Excel/CSV is never actually a bool
BOOL_MAP = {"true": True, "yes": True, "1": True, "false": False, "no": False, "0": False}
df["can_broadcast"] = df["can_broadcast"].astype(str).str.lower().map(BOOL_MAP).fillna(False)

# Vectorized validation -- fast because it's not a per-row Python loop
df["email_valid"] = df["email"].str.match(EMAIL_REGEX, na=False)
df["role_valid"] = df["role_level"].isin(["TOP", "MID", "EXECUTOR"])  # unknown value -> reject
                                                                        # that row only, never
                                                                        # let it reach the ORM
                                                                        # (same defense-in-depth
                                                                        # principle Global Search's
                                                                        # status/priority handling
                                                                        # already uses)

# Dedup within the file -- last occurrence wins, earlier ones reported as skipped
dupes = df.duplicated(subset=["email"], keep="last")

# CSV/Excel formula injection (a real, under-known security issue): a cell starting with
# =/+/-/@ can execute as a formula if this data is ever re-exported and reopened in Excel
# by another admin -- neutralize on ingest, defense-in-depth even with no re-export feature yet
RISKY_PREFIXES = ("=", "+", "-", "@")
df["name"] = df["name"].apply(
    lambda v: f"'{v}" if isinstance(v, str) and v.startswith(RISKY_PREFIXES) else v
)
```

**Load** — idempotent upsert, chunked, one DB transaction per chunk (not the whole file) so a mid-import crash leaves a clean, known boundary rather than an ambiguous partial state:
```python
for _, row in valid_rows.iterrows():
    User.objects.update_or_create(email=row["email"], defaults={"name": row["name"], ...})
```

**Response shape** — structured reporting, not a boolean success/fail:
```json
{ "created": 12, "updated": 3, "skipped": 1, "errors": [{"row": 5, "field": "roleLevel", "reason": "must be TOP, MID, or EXECUTOR"}] }
```

**Talking point:** the difference between "I used pandas to read a file" and "I designed an ETL pipeline" is entirely in the Transform stage above — vectorized validation (not naive row-by-row loops, which shows you understand *why* pandas is fast, not just that it's a library that reads Excel), defensive type coercion against real-world messy input, and the formula-injection handling, which most engineers doing a "quick CSV import" have never even heard of.

### 15d — Platform Admin Console: standalone React app

**Decision (2026-08-24, reconsidered from an earlier "build inside `bolo-web`" instinct):** a **separate, standalone React app** — its own repo, own `Vite` scaffold, own deploy, talking to this Django backend purely over `/api/v1/platform-admin/*`. Chosen deliberately over the `bolo-web`-embedded option for two reasons: (1) it's a self-contained artifact — demoable end-to-end without touching `bolo-web` at all, a cleaner standalone portfolio piece than "routes added to an existing app"; (2) the real security boundary (a valid `admin_token`, checked server-side on every request) is identical either way, so embedding it in `bolo-web` bought little beyond reusing its design system — a cost worth paying here for a cleaner, independent build.

- **New repo/project**: `npm create vite@latest bolo-admin-console -- --template react-ts`. TanStack Query for data-fetching (same convention `bolo-web` already uses, kept for consistency even though this is a separate codebase). A thin `fetch`/`axios` API client pointed at this backend's `/api/v1/platform-admin/*`, always `credentials: "include"` so the httpOnly `admin_token` cookie rides along automatically — the app itself never reads or stores the token.
- **New backend endpoint needed**: `GET /platform-admin/auth/me` — doesn't exist yet. Lets the SPA ask "am I still logged in, as who" once on page load, without hitting a real data endpoint first. Belongs with 15a/15b as backend prep before the frontend needs it.
- **Pages**: `/login` (email → "Send OTP") → `/otp` (6-digit code, resend-in-60s countdown matching the backend's real cooldown) → `/dashboard` (tenant list: name, vertical, member/department counts) → `/tenants/new` (create-tenant form, debounced live `urlSlug` availability check before submit) → `/tenants/:id` (member table + "Add Member" modal + "Bulk Import" modal).
- **Auth flow**: a top-level route guard calls `GET /platform-admin/auth/me` on load — `401` redirects to `/login`, `200` renders the app and caches the admin's identity in the query cache. A global fetch/axios response interceptor handles `401` from any call the same way, so the redirect logic lives in one place.
- **Bulk-import UI** (the component worth the most polish — best interview talking point of the frontend half): drag-and-drop (or plain file input) accepting `.xlsx`/`.csv`/`.json` → upload immediately, no client-side parsing (the backend's ETL pipeline in 15c does all of it) → a **results table**, one row per import row, `[Row #, Status, Detail]`, green check for created/updated rows, red X with the specific reason for errors → a "Download failed rows" button that serializes the response's `errors[]` array back into a downloadable CSV client-side, so the admin can fix just those rows and re-upload.

**Talking point:** the corrected business model (Integrate18 → AIBIGO → their tenants, §Phase 15 intro above) is the strongest thing to lead with here — it demonstrates reasoning about *who the actual actors in a system are*, not just implementing whatever a spec says. Pair it with the ETL formula-injection handling (15c) as your "I thought about the edge case nobody asks about" answer, and the standalone-app decision itself as a "here's a tradeoff I made deliberately, and here's why" answer.

### 15e — Tenant offboarding (suspend / reactivate) — ✅ built 2026-08-29, see `changelog.md` 2026-08-29 (6)

Added because the `PlatformAdmin` surface (15a–15c) could *create* and *populate* tenants but had no way to **offboard** one — the real need when a customer stops paying or wants to leave BOLO. Not in any upstream contract (upstream has no tenant-lifecycle surface at all); this is the same "who are the actual actors" reasoning as the Phase 15 intro. Deliberately **suspend/reactivate only** — no hard-delete, because `AuditLog.tenant` (and every other tenant FK) is `on_delete=PROTECT` and the CA/CS audit trail is a compliance requirement (W63). A true purge is a separate, **export-first** step (W58's "archive → provide to org → permanently delete"), not built here.

**Built:**
- **`Tenant.status`** enum (`ACTIVE` / `SUSPENDED`, default `ACTIVE`) + `suspended_at` + `suspension_reason` (migration `0004`, NOT NULL + default so existing tenants backfill). `TenantStatus` in `apps/common/enums.py`; new `AuditAction.TENANT_SUSPENDED` / `TENANT_REACTIVATED`.
- **`PATCH /platform-admin/tenants/:tenantId`** (`SUPER_ADMIN`-gated) → `{ status, reason? }` → `PlatformAdminTenantService.set_tenant_status` (`ConflictError(TENANT_STATUS_UNCHANGED)` guards a no-op). `TenantRepository.set_status` stamps/clears `suspended_at` + `suspension_reason`. `status` also surfaced on the tenant **list**.
- **Enforcement** — `AuthService._assert_tenant_active(membership)` (the tenant is already `select_related`'d) raises `403 TENANT_SUSPENDED` from `request_otp` (best-effort), `verify_otp`, and `refresh`. Combined with the 15-min access token this fully locks a suspended tenant out within one token lifetime — no per-request DB check. Celery: `task_due_proximity_sweep` and the AI-nudge `_accepted_active_tasks()` gain `tenant__status=ACTIVE`. `add_member` / `bulk_import_members` reject into a suspended tenant with `409 TENANT_SUSPENDED`. Sticky-note sweeps left as-is (in-app-only reminder / harmless retention delete).
- **Audit** — new route-config row (`PATCH platform-admin-tenant-detail`, `resolve_tenant_status_action(before, after)`) reuses 15b's `actor: "platform_admin"` machinery; `before`/`after` capture `status` + `suspension_reason` (operator status metadata, not end-user content).
- 19 new tests (`apps/platform_admin/tests/test_tenant_offboarding.py`); no per-request-auth change.

**Not built (deliberate, later):** hard `DELETE` / purge, the W58 data-export handback, a tenant-side self-service "close our account" request, and an immediate (sub-15-min) session cut via a cached per-request tenant-status check.

---

## Phase 16 — Production-readiness audit (security / cost / reliability), full stack (added 2026-09-05/06)

Not in the original roadmap — a user-requested staff/principal-level audit across all three repos (`bolo-backend-django`, `bolo-web`, and the legacy Node `bolo-backend`), covering the 13 areas in `docs/ops/production-readiness-runbook.md` §"Audit scope" (security, API quality, DB, Redis/Celery, AI cost, performance, observability, resilience, testing, deployment, frontend, maintainability). Headline finding: the app was already close to production-grade (JWT rotation with reuse detection, tenant-scoped queries, indexed/optimized DB access with regression tests, structured logging, non-root Docker, real CI) — the audit fixed a short list of *genuine* gaps rather than rewriting anything, and the single worst finding was outside this repo entirely (see Phase 17).

**Built (bolo-backend-django):**
- Global `IsTenantMember` permission default (`REST_FRAMEWORK["DEFAULT_PERMISSION_CLASSES"]`) — `apps/tasks`/`apps/evidence` (and most other apps) had declared no `permission_classes` at all, relying solely on `IsAuthenticated`; tenant scoping was already correct one layer down in every repository, so this closes a documented-convention gap, not a live data leak.
- New throttle scopes: `ai_extract`/`search` (cost control on the two OpenAI-calling endpoints), `otp_verify`/`token_refresh` (brute-force/abuse guards) — `DEFAULT_THROTTLE_RATES`, wired via `throttle_classes`/`throttle_scope` on the relevant views.
- **AI cost observability + budget guard** — new `apps/common/ai_provider.py`, the single choke point both `apps/tasks/ai_extract.py` and `apps/search/ai_classify.py` now route their OpenAI calls through: a Redis-counter daily budget (`AI_DAILY_LIMIT_PER_USER`/`_PER_TENANT`, `429 AI_BUDGET_EXCEEDED`, deliberately outside each feature's own AI-unavailable-fallback `except` block so a budget rejection is never silently swallowed into a "successful" null response), a `max_tokens` cap (`AI_MAX_OUTPUT_TOKENS`, neither call site had one before), usage/cost/latency structured logging (`ai_usage` log line — feature/model/tenant/user/latency/tokens/`estimated_cost_usd`/success, **never** the prompt or transcript text), and a short-lived dedup cache on `ai_extract` (search already had its own 300s result cache).
- Per-task Celery `time_limit`/`soft_time_limit` on every `@shared_task`, sized to each task's real worst case (sweep tasks generous, the broadcast fan-out moderate, a new queue-depth logger tight) — not one global value, since a due-date sweep scanning every task and a single-row audit-log write don't share a realistic bound.
- `apps/tasks/services.py` `cancel_task` — the parent-save + subtask-cancel loop wrapped in `transaction.atomic()` (previously a mid-loop failure could leave the parent `CANCELLED` with only some subtasks cancelled).
- `apps/evidence` — `fileSize` upper bound added to the presign serializer, and `confirm_evidence` now best-effort-deletes the orphaned confirmed S3 object if the DB write fails after the S3 copy succeeds (previously a DB failure there permanently orphaned the S3 object).
- `apps/broadcasts/tasks.py` `broadcast_fanout_task` — per-recipient `try/except`, not a blanket task-level retry (a retry would have re-notified every recipient who already succeeded — the audit's actual answer to "side-effect idempotency" here, not a dedup key).
- New `apps/common/tasks.py:log_queue_depth` (1-min beat schedule) — there was previously zero visibility into whether Celery was keeping up.
- CI: `gitleaks` secret-scan job + a non-blocking Trivy image scan on the existing `docker` job.
- New `docs/ops/production-readiness-runbook.md` (AI cost-control reference, a disaster-recovery section — flags the AWS runbook's 1-day RDS backup retention as a demo-tier value, with the real restore procedure/RPO-RTO/drill checklist — and a metrics/alerts table) and `docs/ops/load-test/k6-load-test.js`.
- 23 new backend tests (444 → 473 across both this phase and Phase 17 combined; see `changelog.md` for the exact split), `ruff`/`makemigrations --check` clean.

**Built (bolo-web):** fixed a real bug — `AssignedToMe`'s `useAssignedTasks` hook only ever fetched page 1 (`const [page] = useState(1)`, no setter existed), so any user with more than 20 assigned tasks silently never saw or filtered over the rest; converted to the existing `useInfiniteFetch` pattern (mirroring `useNotifications.ts`) with scroll-triggered loading. Also: TanStack Query's global retry no longer retries 4xx responses (only network/5xx).

**Deliberately not done, flagged instead of silently skipped:** a formal CSRF double-submit-token scheme (SameSite=Lax + a strict CORS allow-list is judged adequate for this app's shape — documented as a deliberate architecture decision, not an oversight); a Channels-style channel layer or any new Redis usage beyond what already exists (nothing in this phase needed one); adding `permission_classes` to every individual view file instead of the one global default (would have been the "unnecessary tooling"/scope-creep version of the same fix).

Full breakdown: `changelog.md`'s 2026-09-05/06 entry. Full MUST/SHOULD/NICE-TO-HAVE checklist: `docs/ops/production-readiness-runbook.md`.

---

## Phase 17 — Migrate the Sarvam speech-to-text WebSocket relay off Node, into Django (added 2026-09-06)

The single most severe finding in Phase 16's audit wasn't in this repo at all: the legacy Node `bolo-backend`'s `/ws` Sarvam STT proxy — the live-voice-transcription relay `bolo-web`'s `useVoice.ts` talks to — had **zero authentication, zero origin validation, and zero connection/duration limits**. Anyone who could reach that public endpoint could hold open unlimited sessions against a paid external API for free. A first pass (end of Phase 16) hardened that Node endpoint in place (cookie/JWT auth reusing the shared `JWT_SECRET`, origin check, connection cap, idle/max-duration timeouts, shipped in a shadow-mode-first rollout since it was a retrofit onto live traffic). The user then asked for the real fix: **remove Node from the voice architecture entirely** — `React ⇄ Django ⇄ Sarvam`, not `React ⇄ Node ⇄ Sarvam`.

This is Django's first WebSocket/ASGI feature — everything else in this repo is WSGI/REST.

**Built:**
- New Django app `apps/voice` — `consumers.py` (`VoiceSTTConsumer`, `channels.generic.websocket.AsyncWebsocketConsumer`, browser-facing: auth/origin/connection-limit/idle-timeout/max-session-duration), `sarvam_client.py` (`SarvamSTTClient`, the outbound leg to Sarvam — reconnect-with-backoff, bounded audio buffering during a drop, both of Sarvam's response shapes parsed), `authentication.py` (reuses `CookieJWTAuthentication`'s exact `AccessToken`/claim-presence check, adapted for an ASGI `scope` instead of a DRF `request` — not a second auth system), `exceptions.py`, `routing.py` (mounted at bare `/ws`, matching the existing wire contract exactly).
- `config/asgi.py` rewritten from Django's unused default scaffold into a real `ProtocolTypeRouter` (`http` → Django's normal app, `websocket` → `apps.voice`). `config/wsgi.py`/Gunicorn/the REST API are **completely untouched** — this is a second, separate ASGI-serving process (`docker-compose.yml`'s new `voice` service, `uvicorn config.asgi:application`), same one-image-different-command pattern as `worker`/`beat`.
- New deps: `channels`, `websockets` (base); `uvicorn[standard]` (prod); `pytest-asyncio` + `daphne` (dev/test only — `daphne` is a transitive import of `channels.testing`, never actually run).
- **Deliberately no Channels channel layer (no new Redis usage)** — there's no cross-consumer messaging need; each voice session is one browser socket driving one dedicated outbound Sarvam socket, fully self-contained in one consumer instance.
- **Security posture differs from the Node retrofit on purpose**: this is a brand-new code path, not live traffic to protect compatibility with, so it defaults to enforced auth from day one (not shadow mode) — a `VOICE_WS_REQUIRE_AUTH` env flag still exists as an operational kill switch for the cutover window.
- 29 new tests (`apps/voice/tests/`) — auth/origin/connection-limit/audio-streaming/transcript-relay/flush/reconnect-and-give-up/cleanup/configuration, Sarvam always mocked (`channels.testing.WebsocketCommunicator` + a fake `websockets.connect`). Plus a real, non-mocked smoke test: booted `uvicorn config.asgi:application` as an actual OS process and connected a genuine `websockets` client to confirm the auth-reject/origin-reject/missing-config paths work outside the test harness too.
- **Node**: `src/index.ts`'s `WebSocketServer` block and the Phase-16-built `src/ws/wsAuth.ts` module removed entirely (confirmed via grep that nothing else in that repo referenced `ws`/Sarvam). Everything else in Node (auth, tasks, tenants, scheduled jobs) untouched — it's still the same "one piece never ported" story from before, just now the piece is Django's, not Node's.
- `bolo-web`: **zero functional frontend changes** — `useVoice.ts`'s wire contract (`/ws?lang=...`, binary PCM frames, `{"action":"flush"}`, `{"type":"transcript"|"status"|"error",...}`) was preserved exactly, so this was a routing change (`nginx.conf`/`nginx.staging.conf`'s `/ws` upstream target) rather than a frontend rewrite. Only two comments updated to point at the new Django module instead of Node's `index.ts`.

**Not yet done, flagged clearly:** there is no staging Docker Compose deployment for the new `voice` service yet (staging today only deploys Node at all — even `/api/` there still points at Node, a pre-existing gap this phase didn't create or fix); the AWS ECS/ALB runbook (`docs/ops/aws-deploy-from-scratch.md`) has no `/ws` routing story either — `docs/ops/deployment-django.md` now documents what both would need (a `voice` ECS service, an ALB `/ws*` rule with a long idle timeout) as a design, not a completed rollout. The connection-limit counter is accurate only as a single instance (matches how Celery `beat` is already deployed) — would need Redis-backed shared counting if ever horizontally scaled.

Full breakdown: `changelog.md`'s 2026-09-06 (2) entry.

---

## Suggested order to actually build in

Phases 0-3 first (bootstrap → models → auth → tasks) get you a working, demoable core. Phases 4-9 (pagination, supporting entities, broadcasts, search, notifications, OpenAI) are the "impressive feature" layer — build in whatever order keeps you motivated, they're mostly independent of each other once Phase 3 exists. Phases 10-14 (audit/observability, testing, caching, docker/CI, cheat-sheet) should be woven in continuously, not left to the end — "I wrote tests as I went" is a better interview answer than "I added tests at the end."

**Phase 15 (Platform Admin Console) is deliberately sequenced *after* Phases 9-14 (2026-08-24 decision)** — the leftover core-backend phases (OpenAI extraction, observability/`structlog`, caching, Docker/CI, the interview cheat-sheet) finish the main `bolo-backend-django` story before starting a second, separate frontend project. Within Phase 15 itself, once its turn comes: 15a (RBAC) and 15b (audit trail) are small and worth doing before 15c/15d grow the surface area; 15c (the ETL import pipeline, backend) and 15d (the standalone React app, frontend) are independent of each other and can build in either order once 15a/15b land.
