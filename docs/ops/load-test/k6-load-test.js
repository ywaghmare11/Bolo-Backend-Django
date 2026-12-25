// Small, realistic production load test for bolo-backend-django's critical paths.
//
// A manual/occasional tool -- not wired into CI. Run it before a launch, before a
// known traffic-shape change, or whenever you want a real number instead of a guess
// for how the app behaves under load. See docs/ops/production-readiness-runbook.md
// for what to read afterward alongside k6's own summary.
//
// Requires: k6 (https://k6.io -- a single static binary, no new running service).
// Run against staging, never production, unless you've deliberately chosen to and
// understand the AI-cost and rate-limit implications (this script WILL trip the
// ai_extract/search per-minute throttles and the daily AI budget guard under
// meaningful load -- that's expected, not a bug in the test).
//
// Usage:
//   BASE_URL=https://staging.example.com \
//   TOKEN_COOKIE="<a real, valid 'token' cookie value from a logged-in session>" \
//   k6 run docs/ops/load-test/k6-load-test.js
//
// A real cookie is required because every endpoint below is authenticated --
// this script doesn't attempt to script the OTP login flow (email delivery makes
// that awkward to automate); grab one from a browser's dev tools after logging in
// to whatever environment you're testing.

import http from "k6/http";
import { check, sleep } from "k6";
import { Rate, Trend } from "k6/metrics";

const BASE_URL = __ENV.BASE_URL || "http://localhost:8000";
const TOKEN_COOKIE = __ENV.TOKEN_COOKIE || "";

const aiLatency = new Trend("ai_endpoint_latency", true);
const errorRate = new Rate("errors");

export const options = {
  scenarios: {
    // Steady background browsing -- list/detail/create, the endpoints hit on
    // nearly every page load.
    core_api: {
      executor: "ramping-vus",
      exec: "coreApiFlow",
      startVUs: 0,
      stages: [
        { duration: "30s", target: 20 },
        { duration: "2m", target: 20 },
        { duration: "30s", target: 0 },
      ],
    },
    // Much lower rate on purpose -- these call OpenAI and are meant to be rare
    // relative to core browsing, same as real usage. A higher rate here mostly
    // just measures how fast the throttle/budget guard rejects you, which isn't
    // the interesting number.
    ai_endpoints: {
      executor: "ramping-vus",
      exec: "aiFlow",
      startVUs: 0,
      stages: [
        { duration: "30s", target: 3 },
        { duration: "2m", target: 3 },
        { duration: "30s", target: 0 },
      ],
    },
  },
  thresholds: {
    http_req_duration: ["p(95)<1000", "p(99)<2500"],
    errors: ["rate<0.05"],
  },
};

function headers() {
  return {
    headers: { Cookie: `token=${TOKEN_COOKIE}` },
  };
}

export function coreApiFlow() {
  const listRes = http.get(`${BASE_URL}/api/v1/tasks/?view=assigned&page=1`, headers());
  check(listRes, { "list 200": (r) => r.status === 200 }) || errorRate.add(1);

  const list = listRes.json();
  const firstId = list && list.data && list.data[0] && list.data[0].id;
  if (firstId) {
    const detailRes = http.get(`${BASE_URL}/api/v1/tasks/${firstId}/`, headers());
    check(detailRes, { "detail 200": (r) => r.status === 200 }) || errorRate.add(1);
  }

  sleep(1);
}

export function aiFlow() {
  const extractRes = http.post(
    `${BASE_URL}/api/v1/tasks/extract/`,
    JSON.stringify({ text: "ask the team to review the quarterly report by next Friday" }),
    { headers: { ...headers().headers, "Content-Type": "application/json" } },
  );
  aiLatency.add(extractRes.timings.duration);
  check(extractRes, {
    "extract 200 or expected 429": (r) => r.status === 200 || r.status === 429,
  }) || errorRate.add(1);

  const searchRes = http.get(`${BASE_URL}/api/v1/search/tasks/?q=quarterly+report`, headers());
  aiLatency.add(searchRes.timings.duration);
  check(searchRes, {
    "search 200 or expected 429": (r) => r.status === 200 || r.status === 429,
  }) || errorRate.add(1);

  sleep(3);
}

/*
What to read afterward, alongside k6's own printed summary (p50/p95/p99 latency,
error rate, requests/sec):

- Postgres: `SELECT count(*) FROM pg_stat_activity;` during/right after the run --
  watch it against the DB instance's max_connections and CONN_MAX_AGE (60s in
  prod.py) to see whether connections are actually being reused or piling up.
- Redis: `redis-cli INFO` -- connected_clients, used_memory, evicted_keys.
- Celery: the celery_queue_depth log line (apps/common/tasks.py, every 1 min)
  during the run -- confirms whether background work (notifications, sweeps) is
  keeping up under the same load.
- AI cost/latency: the ai_usage log line's volume, latency_ms, and
  estimated_cost_usd for the run's duration -- and confirm that once
  AI_DAILY_LIMIT_PER_USER/TENANT is crossed, /tasks/extract returns
  AI_BUDGET_EXCEEDED 429s and search logs search_classify_budget_exhausted,
  as a live check that the guardrail from apps/common/ai_provider.py works under
  real concurrent load, not just in a unit test.
*/
