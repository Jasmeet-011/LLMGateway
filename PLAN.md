# PLAN.md

## Goal

A FastAPI gateway in front of Claude and Gemini that adds reliability and cost control: auth, rate limits, cache, retries, fallback, and cost tracking are required; Prometheus metrics, which were stretch (D-031), are built in M19 with the owner's approval (D-124) and are inside the definition of done since resume bullet 2 names them (D-133). Personal systems project, not a product.

## Definition of done

The two resume bullets define done (D-031). The owner's text, verbatim:

> - Built a FastAPI gateway over the Claude and Gemini APIs that normalizes SSE streaming across providers, with hashed per-key auth in Postgres, an atomic Redis Lua token-bucket rate limiter, and a tenant-scoped response cache.
> - Added jittered retries, a circuit breaker, pre-first-byte provider fallback and Prometheus metrics; in k6 load tests with injected failures, served 100% of requests through a 30 s full outage of one provider (0% without fallback), adding about 1 ms at p50.

Each number in bullet 2, traced to its row in [docs/RESULTS.md](docs/RESULTS.md) (D-123, D-133):

- **30 s, 100%, 0%:** measurement 8, the outage of `mock-outage` from 60 s to 90 s at 50 req/s, three runs with fallback on and three with it off. The [Inside the window](docs/RESULTS.md#m8-window) row: fallback on 100.00% and fallback off 0.00%, in all three runs of each. In the [whole run](docs/RESULTS.md#m8-outage), fallback on was 100.00% [100.00 to 100.00].
- **About 1 ms at p50:** measurement 1, the p50 overhead at key cache 10 s, at 50 req/s, against the same mock called directly, in all twelve gateway runs: the [gateway overhead, key cache 10 s](docs/RESULTS.md#m1-overhead) row (M18, 2026-11-13, no metrics), p50 1.07 ms [0.93 to 1.10]; and the [metrics-on runs](docs/RESULTS.md#m1-metrics-results) and [control runs](docs/RESULTS.md#m1-control-results) of 2026-11-27: C (metrics, 5 s scrape) 0.87 [0.80 to 0.95], A (no metrics code) 0.81 [0.78 to 0.86], B (metrics, no scrape) 0.88 [0.76 to 0.92]. All twelve per-repetition values are 0.76 to 1.10 ms. p95 was 2.02 ms on 2026-11-13 and 2.41 to 5.66 ms per repetition on 2026-11-27, with or without metrics (D-133).

D-031, verbatim: "The project is done when everything the two resume bullets need is merged: Claude and Gemini adapters, normalized SSE streaming, hashed API keys in Postgres, the Redis Lua rate limiter, the tenant-scoped response cache, timeouts and retries with jittered backoff, the circuit breaker, pre-first-byte provider fallback, and a k6 load test with failure injection whose results are in `docs/RESULTS.md`. Also required: token and cost accounting, Docker Compose, CI, and the README."

Since 2026-11-27 bullet 2 also names Prometheus metrics, so under D-031's rule they are part of done too (D-133); M19 built them.

## Milestones

Worked in order. Status and evidence are in the owner's local progress log (`notes/PROGRESS.md`, not in the repo; CLAUDE.md); this file says what each milestone is and how it is proven. Every milestone also needs `.\scripts\check.ps1` to pass and a mutation check on each of its failure-path tests (CLAUDE.md).

### Done

- **M1 Setup and skeleton.** Repo docs (README, CLAUDE.md, PLAN.md, DECISIONS.md, PROGRESS.md), uv project with src layout, ruff, mypy strict and pytest config (D-005). PRs #1 and #2.
- **M2 Unified schema.** `ChatRequest`, `ChatResponse`, `Usage`, stream event models, then hardening: tuples, strict `stream`, last message from the user (D-006 to D-009). PRs #2 and #3.
- **M3 Adapter interface and mock provider.** `ProviderAdapter` protocol, `ProviderResult`, the `ProviderError` taxonomy with a `retryable` flag, and the seeded mock provider with failure injection (D-010 to D-017). PR #4, with docs in PRs #5 and #6 (FLOW.md, check order D-018).
- **M4 Endpoint.** `POST /v1/chat`, `GET /healthz`, gateway request IDs, one error body, the provider-error status mapping, request logging (D-019 to D-028). PR #7.
- **M5 Endpoint fix-ups.** Dependency age floor (D-029), `model` capped at 128 characters (D-030), scope for done (D-031). PR #8.
- **M6 Claude adapter.** Messages API over raw httpx, explicit timeouts, the Claude error mapping, temperature and `top_p` rejected locally, provider chosen by `LLMGATEWAY_PROVIDER` (D-032 to D-037). PR #9.

### M7 Gemini adapter

- **Scope:** `providers/gemini.py` over raw async httpx, following the D-032 pattern: one reused client, explicit timeouts, no retries, fixed error messages, errors mapped to the D-014 classes. Selectable like the Claude adapter until M8 replaces env-var selection.
- **Proof:** unit tests with `httpx.MockTransport` for request translation, response translation, and every error-mapping row; the Gemini rows added to the FLOW.md error mapping; one live-marked test through the app.
- **Dependencies allowed:** none.
- **Open issues to settle:** how the schema exposes sampling now that Claude rejects `temperature` and `top_p` (D-033) while Gemini accepts them, including the stale comment in `schema.py`; Gemini's temperature range and stop-sequence limit (unverified, D-006); whether Gemini accepts a trailing model turn (D-008) and treats an empty stop list like none (D-013); the endpoint, auth header and API version, from Google's official docs.

### M8 Model aliases and router selection

- **Scope:** config maps each alias to an ordered list of (provider, model) pairs (D-010), validated at startup. The router picks the first entry; fallback down the list comes in M11. Replaces env-var provider selection (D-036) and the `model` echo (D-027). An alias list can hold two mock entries with independent latency and fault-injection settings, so fallback is tested and measured without keys.
- **Proof:** the same request routed to each provider by alias; unknown alias rejected; invalid config stops startup.
- **Dependencies allowed:** none.
- **Open issues to settle:** which pairs go in each alias list (PLAN question (a)); config format and where it lives; what `ChatResponse.model` reports (alias or provider model); how alias length relates to the 128-character cap (D-030); confirm each Gemini model used in an alias list is served by `generateContent` (live-marked test, the owner runs it).

### M9 Router timeouts and retries

- **Scope:** per-attempt and total timeouts; retries with jittered backoff for retryable errors only (D-014), honoring `retry-after`.
- **Proof:** tests with an injectable clock and sleeper covering backoff growth, jitter bounds, `retry-after`, the total deadline, and no retry on non-retryable errors.
- **Dependencies allowed:** none.
- **Open issues to settle:** retry counts, timeouts and backoff values (FLOW.md section 11); a cap on `retry-after`; retrying after a malformed or undecodable 2xx repeats a billed generation (D-035, D-043); HTTP 408 maps to a non-retryable `ProviderBadRequest` in both adapters.
- **Settled:** D-050 (attempts, backoff, timeouts), D-051 (`retry-after` cap), D-052 (no retry after a 2xx whose status the router sees), D-053 (408). Added by the owner for M9: a log line per failed attempt with the provider status and a fixed reason (D-054).

### M10 Circuit breaker

- **Scope:** a breaker per provider with closed, open and half-open states (FLOW.md section 6).
- **Proof:** tests for every transition.
- **Dependencies allowed:** none.
- **Open issues to settle:** where breaker state lives (record it); thresholds and cooldown; whether provider rate limits count as failures (D-014); whether one breaker covers a provider or a (provider, model) pair; with two mock instances in one alias (D-044, D-047), a breaker per provider type would open both together and break measurement 8 and the M11 proof, so per config instance is the candidate; how breaker state changes are made observable for measurement 8 (Prometheus is stretch); whether the breaker counts each failed attempt or each failed request, now that the router retries (D-050).
- **Settled:** D-055 (in process, per config instance), D-056 (each attempt; timeouts, unavailable and auth count, rate limits and bad requests do not), D-057 (15 of the last 20, 30 s cooldown, one probe), D-058 (checked before every attempt; 503 `provider_circuit_open`), D-059 (one log line per state change for measurement 8). Added by the owner for M10: that log line, with timestamp, provider, from-state, to-state and reason.

### M11 Provider fallback and fault injection

- **Scope:** fallback down the alias list (D-010) for non-streaming requests; streams get the pre-first-byte rule in M12. Per-provider fault injection switched by an environment variable, off by default. Before each retry or fallback attempt, the router checks whether the client is still connected and stops if it is gone, so an abandoned request does not keep billing (D-050's open risk).
- **Proof:** inject failures on one provider and the other serves; the response says which provider served; with one mock at 100% failure, every request is served by the other; a client that disconnects after a failed attempt gets no further retry or fallback attempt.
- **Dependencies allowed:** none.
- **Open issues to settle:** whether non-retryable errors fall back (FLOW.md section 5, D-033); the fault-injection variables and how they are kept out of production, and whether they are still needed beyond the per-instance mock settings in the config (D-044); how the response says which provider served when two entries share a type, such as two mocks (D-045 reports the provider model and type only); how measurement 8's outage window (100% failure for a fixed time mid-run) is injected, since the mock's failure rate is fixed (D-016); D-049 treats a 200 with empty content and finish reason `max_tokens` as a success that does not fall back, to be confirmed or revisited here; whether auth errors, which now include 402 and a Gemini invalid key (D-048), fall back; whether fallback entries share the 90 s deadline and how attempts are numbered across entries (D-050); whether a billed malformed 2xx, which the router does not retry, falls back (D-052).
- **Settled:** D-060 (what falls back, including auth, rate limits, a billed 2xx and D-049), D-061 (deadline, reserve, numbering, the `fallback_taken` line), D-062 (client disconnect), D-063 (`provider_instance`), D-064 (`LLMGATEWAY_FAULTS`, including measurement 8's window).

### M12 Normalized SSE streaming

- **Scope:** streaming for both providers through one event shape: `delta` events, then one final event with usage and provider. `stream=true` stops returning 501 (D-022). Streaming joins the adapter interface (D-015). Fallback (M11) extends to streams with the pre-first-byte rule: a stream falls back only before its first byte reaches the client (CLAUDE.md).
- **Proof:** tests asserting identical event shapes from the Claude, Gemini and mock streams; tests for mid-stream failure; a failure before the first byte falls back; a failure after it ends the stream as FLOW.md specifies (section 5), with no retry and no fallback; live-marked streaming tests for both providers.
- **Dependencies allowed:** none.
- **Open issues to settle:** mid-stream provider failure behavior (how the stream ends, what the client sees, what is recorded); what the read timeout means for streams (D-034); whether the final event's shape changes `StreamEnd` in `schema.py`.
- **Settled:** D-067 (adapter interface), D-068 (the first event is the line), D-069 (mid-stream failure), D-070 (timeouts), D-071 (breaker), D-072 (client disconnect), D-073 (`StreamEnd`, `StreamError`, the wire format), D-074 and D-075 (Claude and Gemini), D-076 (SSE decoder), D-077 (mock). Added by the owner for M12: a disconnect closes the upstream promptly, and Gemini keeps D-049's thinking with usage reported as on the non-streaming path.

### M13 Docker Compose and CI

- **Scope:** Docker Compose with the api, Postgres and Redis. GitHub Actions CI running the five checks plus integration tests against service containers. The per-test limit ends a hung test (D-066), and the job keeps its own time limit as the outer guard. Replace `GUARD_SECONDS` in `tests/test_retries.py` with an injected clock. Make every log `ts` UTC with an explicit offset, tested with an injected clock.
- **Proof:** `docker compose up` works from a clean clone; a green CI run.
- **Dependencies allowed:** none.
- **Open issues to settle:** on Windows each asyncio loop's self-pipe is a loopback TCP socketpair, and one full `uv run pytest` leaves about 2,600 sockets in TIME_WAIT, so about six concurrent runs within 120 s exhaust the ephemeral ports (measured in M12 Mode 2); a Windows CI job must not run the suite in parallel, or the cause must be handled. Image versions and how they are pinned; how CI pins third-party actions; how integration tests are marked and selected; how CI runs `uv sync --locked` under the age floor (D-029).
- **Settled:** D-078 (the image and Compose), D-079 (pins for images, actions, uv and Python, under the age floor), D-080 (CI on Linux running `check.ps1`; no Windows job), D-081 (the `integration` marker, run against the Compose stack), D-082 (UTC log times with `+00:00`), D-083 (TIME_WAIT: one event loop per async test, kept), D-084 (`GUARD_SECONDS` replaced by fake time). Added by the owner for M13: the TIME_WAIT investigation, the app import timing, and the CI runtime next to the local one (session log).

### M14 Hashed API keys in Postgres

- **Scope:** API keys stored only as hashes in Postgres, created by a migration, compared in constant time. Revocation.
- **Proof:** valid key 200, invalid key 401, revoked key 401; the table holds only hashes.
- **Dependencies allowed:** an async Postgres driver and Alembic, with SQLAlchemy, which Alembic requires (pick and record a D-entry; declare SQLAlchemy directly if the code imports it, as D-037 did for starlette).
- **Open issues to settle:** the D-018 order question: a key format check in middleware before the body is read, plus a body size cap (D-025); the hash scheme; the key format; the status code for a missing key (D-019 left it open).
- **Settled:** D-085 (asyncpg, Alembic, SQLAlchemy), D-086 (key format, shown once, logs), D-087 (SHA-256, no pepper), D-088 (lookup by id, constant-time compare), D-089 (auth first, before the body; one 401; the body size cap stays open), D-090 (lookup cache, revocation, measurement 1), D-091 (Postgres down: 503 `auth_unavailable`; startup), D-092 (CLI, `Principal`), D-093 (the `api_keys` schema), D-094 (integration tests). Added by the owner for M14: each of these with the alternative rejected, and a live test for Gemini's streamed usage (D-075), which M15 waits on.

### M15 Token and cost accounting

- **Scope:** usage and cost recorded per request, per key and tenant.
- **Proof:** usage rows for success and failure paths.
- **Dependencies allowed:** none new.
- **Open issues to settle:** where usage rows live (FLOW.md section 9); where prices come from and their units; whether failed attempts are costed (D-035); how mock word counts are labeled (D-016); `output_tokens` can exceed `max_tokens` on thinking models and includes thinking tokens, so usage is recorded as reported and never capped at `max_tokens` (D-049).
- **Settled:** D-095 (one record per adapter attempt, through the router's meter), D-096 (integer nano-dollars), D-097 (counts as reported, last value wins, `ProviderUsage` stream events, partial streams), D-098 (dated prices in the package with sources, checked at startup; mock costs 0), D-099 (queue and writer task, `usage_records` by migration 0002, what a failed write loses), D-100 (integration tests). Added by the owner for M15: every billed attempt recorded, partial streams, Claude's and Gemini's streaming usage rules, a live test of Gemini's streamed thinking counts on `gemini-3.6-flash`, and the cost of writing records measured.

### M16 Redis Lua token-bucket rate limiter

- **Scope:** per-key token bucket as a Redis Lua script using Redis server time (D-002), checked after the key and before the cache (D-018). Added by the owner (2026-11-11): a request body size limit (D-025's open item), enforced before the body is parsed, chunked bodies included, with its own status and error code.
- **Proof:** a concurrency test against real Redis: fire N+50 requests with the clock frozen or the refill at zero, and exactly N pass; rejected requests get 429 with `Retry-After`.
- **Dependencies allowed:** redis (asyncio client).
- **Open issues to settle:** whether cache hits count against the limit (FLOW.md section 11); bucket size and refill configuration; behavior when Redis is down (fail open or closed).
- **Settled:** D-102 (redis 8.1.0), D-103 (the Lua script, against `MULTI`/`WATCH` and fixed-window `INCR`), D-104 (Redis's clock), D-105 (one token per request, per key, by environment; cache hits count; expiry), D-106 (fail open after 1 s, unlike auth; 250 ms at first, amended after the first integration run), D-107 (429 `rate_limited`, `Retry-After`, not billed, breaker-neutral), D-108 (the order auth, body size, limiter; 413 `request_too_large`), D-109 (integration tests). Added by the owner for M16: each of these with the alternative rejected, and an integration test on real Redis that shows exactly the allowed number pass under concurrency.

### M17 Tenant-scoped response cache

- **Scope:** cache for cacheable, non-streaming requests, keyed by a canonical JSON hash including the tenant (D-003, CLAUDE.md), with the `x-gateway-cache` header (D-021).
- **Proof:** a second identical call returns `x-gateway-cache: hit` with lower latency; another tenant misses; hits are recorded billed zero (D-012).
- **Dependencies allowed:** none new.
- **Open issues to settle:** what "cacheable" means given D-033 (temperature cannot signal determinism on Claude), for example explicit client opt-in; supersede D-003 with a new entry; TTL; the header value for requests that are not cacheable (D-021).
- **Settled:** D-110 (the key: tenant, alias, resolved entries, every request field; canonical JSON, SHA-256; supersedes D-003's key), D-111 (opt-in with `x-gateway-cache: use`, no streams, no temperature above 0), D-112 (only complete first-entry answers, 256 KiB, 300 s, `volatile-lru` under 256 MB), D-113 (a hit: no call, cost 0, a `cache_hit` row by migration 0004, counts against the rate limit), D-114 (Redis down or slow: bypass, own client, pool and breaker), D-115 (concurrent misses not collapsed: coalescing is stretch), D-116 (`hit`, `miss`, `bypass` on every 200), D-117 (integration tests). Added by the owner for M17: each with the alternative rejected; tenant isolation as a privacy rule, latency included; Redis down or slow; concurrent misses; integration tests on real Redis. Added before M17: D-106's second amendment, the limiter's shed and breaker.

### M18 Load tests and results

- **Scope:** k6 scripts (steady, burst, injected outage, with and without fallback), `docs/RESULTS.md`, and a README with the request lifecycle and results. Measured against the mock, stated openly.
- **Proof:** RESULTS.md numbers from real runs, with the conditions listed under Measurements; measurement 8 recorded in RESULTS.md; a Known limitations section in RESULTS.md; README.md has a short Known limitations section linking to the full one in RESULTS.md.
- **Dependencies allowed:** none (k6 is a binary).
- **Open issues to settle:** the k6 version; how gateway overhead is measured against the mock directly (measurement 1); measurements 6 and 7 are shown as not run unless their stretch items are built (D-031).
- **Settled:** D-118 (k6 2.3.0), D-119 (the load-test stack), D-120 (definitions), D-121 (the run protocol, amended for standby), D-122 (analysis, amended), D-123 (bullet 2 cites measurement 8).

### M19 Prometheus metrics

Added by the owner on 2026-11-26, who approved building this one stretch item (D-124). The definition of done and the resume bullets did not change then; on 2026-11-27, after the overhead rerun and its control, the owner rewrote bullet 2 to name Prometheus metrics and cite about 1 ms at p50, which puts metrics inside done (D-132 amended, D-133).

- **Scope:** Prometheus metrics through `prometheus_client`, never a hand-written exposition format. `/metrics` is served on a separate internal port (default 9100, configurable), outside API-key auth and never on the public port 8000; in Compose that port is reachable only on the Compose network and is not published to the host. A `prometheus` service in `compose.yaml` scrapes the gateway, with its UI published on `127.0.0.1:9090` only, and its scrape config committed. Exactly these metrics:
  - `gateway_requests_total`, counter: `alias`, `status` (HTTP code), `cache` (`hit`, `miss`, `bypass`);
  - `gateway_request_duration_seconds`, histogram: `alias`, `stream`;
  - `gateway_stream_first_byte_seconds`, histogram: `alias`;
  - `gateway_provider_attempts_total`, counter: `instance`, `outcome` (`success`, plus one value per `ProviderError` kind);
  - `gateway_breaker_state`, gauge: `instance` (0 closed, 1 half_open, 2 open), set on every state change;
  - `gateway_fallbacks_total`, counter: `alias`, `from_instance`, `to_instance`;
  - `gateway_ratelimit_decisions_total`, counter: `result` (`allowed`, `refused`, `unavailable`);
  - `gateway_tokens_total`, counter: `instance`, `direction` (`input`, `output`), provider-reported tokens only, never the streaming estimate (D-101);
  - `gateway_cost_nanodollars_total`, counter: `instance`;
  - `gateway_usage_queue_depth`, gauge.
  - Added by the owner on 2026-11-26, after the spec: `gateway_breaker_transitions_total`, counter: `instance`, `from_state`, `to_state` (the three breaker states), incremented on every state change where the gauge is set, because a 5 s scrape of the gauge misses a half-open state that lasts one probe (D-127, amended).
  - Renamed on 2026-12-06 at the owner's instruction: the label `instance` on the five metrics above is `provider_instance`, because Prometheus renames a scraped `instance` label `exported_instance` (D-127, amended).
- **Rules:** no tenant, key id, request id, prompt or model output in any label or metric; every label value from a bounded set (config instance names, aliases, fixed enums, HTTP codes). Histogram buckets cover both about 1 ms of gateway overhead and 60 s provider calls. Metrics are per process, like the breakers (D-055); multi-worker needs `prometheus_client`'s multiprocess mode, which is documented and not built. Updating a metric never fails a request or blocks the event loop.
- **Proof:**
  - each metric moves on its own path: 200, 4xx and 5xx; a cache hit, miss and bypass; a provider attempt of each outcome; a breaker going closed, open, half_open, closed shows 0, 2, 1, 0 in the gauge and adds exactly 1 to each of those three transitions in `gateway_breaker_transitions_total`; a fallback; an allowed request, a 429 and a Redis outage; tokens and cost after a mock call; the queue depth;
  - `/metrics` answers on the metrics port without a key, and is 404 or not reachable on port 8000;
  - a test scrapes `/metrics` after traffic from two tenants and finds no tenant or key id anywhere in the output;
  - a Compose integration test: Prometheus's target for the gateway is up;
  - mutation checks on every failure-path test.
  - **Overhead rerun**, because bullet 2 claims 2.0 ms at p95: the reruns of measurement 1 (direct, gateway, no key cache; three repetitions; D-121's conditions plus metrics on) are pre-registered in a new section of `docs/RESULTS.md` with new run ids, committed and pushed before the first run, run with the machine kept awake, and reported with `report.py`. If the new median p95 overhead still rounds to 2.0 ms, the README and RESULTS figures move to the new runs; if not, the work stops and both numbers are reported, and the resume bullets in CLAUDE.md and PLAN.md are not edited. (Outcome: 4.28 ms, so the work stopped; the owner then approved control runs A and B, and after them moved the published figure to p50 and rewrote bullet 2: D-132 amended, D-133.)
- **Docs:** README features, request flow and Known limitations (the per-process note replaces "metrics are not built"); `docs/USAGE.md` (opening Prometheus; example queries for breaker state, p95 latency by alias and fallback rate); FLOW.md (metrics no longer stretch).
- **Dependencies allowed:** `prometheus_client`, inside the `exclude-newer` age floor (D-029); if no allowed version exists, stop. The Prometheus server image for Compose, pinned like the others (D-079).
- **Open issues to settle:** how `/metrics` is served on its own port (D-entry with the alternatives); cardinality and tenant leakage (D-entry); the histogram buckets (D-entry); the label value of a request that never reached the cache or the alias check; which rate-limit result a shed request (503 `rate_limit_timeout`) is; whether an abandoned attempt (cancelled, a bug, a client that left) is an attempt outcome; whether cache hits count as tokens; whether the limiter's and the cache's Redis breakers appear in the breaker gauge.
- **Settled:** D-125 (prometheus-client 0.26.0, Prometheus v3.16.0), D-126 (the metrics server on its own port, in a thread; a bind failure fails open), D-127 (the metrics, eleven with the owner's transitions counter: `-` for a request with no accepted alias, `bypass` for one that never reached the cache, a shed request is `unavailable`, abandoned attempts and cache-hit tokens not counted, only config instances in the breaker gauge), D-128 (cardinality and tenant leakage), D-129 (buckets), D-130 (per process; an update never fails a request), D-131 (Prometheus in Compose and its integration tests), D-132 (the measurement 1 rerun, its control runs, and the move to p50), D-133 (bullet 2 rewritten; metrics inside done).
- **Needs owner, not built here:** a 30 s outage run with fallback on, watched in the Prometheus UI, for a README screenshot: the gauge `gateway_breaker_state` going 0, 2, 0 (a 5 s scrape misses the one-probe half-open state), and `increase(gateway_breaker_transitions_total[1m])` by `from_state` and `to_state` showing the hop through `half_open`.

### M20 Public docs voice pass

Added by the owner on 2026-11-26.

- **Scope:** the public docs read as written for a reader, not as an agent's notes. Wording only: no fact, number, link or decision changes. Files: README.md, docs/USAGE.md, and docs/RESULTS.md below its "Results" heading. Not touched: RESULTS.md above that heading (pre-registered, D-121), the files in `docs/decisions/` (never rewritten), CLAUDE.md. "The builder", "the owner" and agent-process phrasing are replaced. The first person is used only for what the owner did (README's "How this was built" says what that is); what the agents did is in neutral voice. The "How this was built" disclosure stays as it is. Repetition is cut; every number keeps its link to RESULTS.md.
- **Proof:** the reviewer checks that no fact, number or link changed, and lists every changed sentence.
- **Dependencies allowed:** none.

## Measurements

These are the only measurements the results table will report. They are fixed here, before any runs, so that results cannot be cherry-picked later. Every run is recorded in `docs/RESULTS.md`, including runs that miss a target.

Every entry in `docs/RESULTS.md` records: machine (CPU, RAM), OS, Python version, concurrency, workload, and date. The table lists what else each measurement must record.

| # | Measurement | Target | Also record |
| --- | --- | --- | --- |
| 1 | p50/p95/p99 gateway overhead: latency through the gateway minus latency calling the mock provider directly | None set | Mock latency setting, request count |
| 2 | Throughput (requests/s) at a stated concurrency | None set | Concurrency level, run duration, error rate |
| 3 | Cache hit vs. miss latency, and hit rate, on a named workload | None set | Workload name and definition (request mix, repeat ratio) |
| 4 | Success rate under 30% injected provider failures, with fallback and without fallback | None set | Injected failure rate (30%), failure type, retry settings, both runs, request rate (req/s) of both runs |
| 5 | 429 behavior under a burst: requests over the limit get 429; requests within it do not | Correct behavior | Rate limit settings, burst size and duration, count of 429s and of successes |
| 6 | Upstream calls made when N identical requests arrive at once (stretch) | 1 | N, upstream call count |
| 7 | Spend-cap overshoot under concurrent load (stretch) | 0 | Cap value, concurrency, spend recorded vs. cap |
| 8 | Outage timeline: one provider at 100% failure for a fixed window mid-run; success rate per second with fallback on and off, and breaker state changes | None set | Window start and length, request rate, breaker thresholds |

## Open design questions

Each question is answered in a D-entry (its own file in `docs/decisions/`, indexed in `DECISIONS.md`) when the step that needs it starts. Decided questions link their entry; any part still open is listed under the question.

- (a) How the request's `model` field maps to a provider, and which Gemini model is the fallback for which Claude model. **Decided in D-010, not implemented:** clients send an alias, and config maps each alias to an ordered list of (provider, model) pairs; fallback is the next entry. **The lists are decided in D-047**, with the config format in D-044.
- (b) Whether `ChatResponse.id` is the provider's ID or a gateway-generated request ID. Cache hits and mock responses need one either way. **Decided in D-011 and D-020:** the gateway generates the response ID, and the provider's ID goes in the separate `provider_response_id` field. D-020 sets the format: `gw_` plus a random UUID4 in hex, also returned in the `x-request-id` header.
- (c) How cache hits are represented in accounting, since no tokens are billed. Likely response metadata or headers. **Decided in D-012 and D-021, implemented with the cache:** hits are billed zero via a `cache_hit` flag in accounting, and also exposed in the `x-gateway-cache` response header (`hit` or `miss`).
- (d) `stop=[]` and `stop=None` mean the same thing and must normalize to one cache key. **Decided in D-013:** an empty `stop` is normalized to `None` in the schema.

## Stretch (not required for done)

Not needed for the project to be done (D-031). Streaming is required. Measurements 6 and 7 depend on stretch items and stay in the table; if they are not run, the results table says so. Prometheus metrics left this list on 2026-11-26, when the owner approved building them as M19 (D-124); since 2026-11-27 they are part of the definition of done, because the owner's bullet 2 names them (D-133).

- Request coalescing
- Atomic per-key spend caps
- Grafana dashboard
- Cloud deploy

## Out of scope

More providers, semantic cache, admin UI, Kubernetes.
