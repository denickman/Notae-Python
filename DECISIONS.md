# Engineering Decisions

ADR-light notes on non-obvious choices in this codebase. Each entry: the decision, what else was considered, and why the chosen option won. Interview talking points as much as technical documentation.

## Contents

1. [Atomic quota reservation via `ON CONFLICT ... RETURNING` with `WHERE`](#1-atomic-quota-reservation-via-on-conflict--returning-with-where)
2. [Savepoint-per-test against real Postgres](#2-savepoint-per-test-against-real-postgres)
3. [Rollback policy: upstream failures yes, 4xx no](#3-rollback-policy-upstream-failures-yes-4xx-no)
4. [`period_key` as `YYYY-MM` string, not a timestamp](#4-period_key-as-yyyy-mm-string-not-a-timestamp)
5. [Unit of Work at the router, not the service](#5-unit-of-work-at-the-router-not-the-service)
6. [Multi-stage Docker with non-root user and Python-based HEALTHCHECK](#6-multi-stage-docker-with-non-root-user-and-python-based-healthcheck)
7. [Alembic reads `sqlalchemy.url` from Settings in `env.py`](#7-alembic-reads-sqlalchemyurl-from-settings-in-envpy)
8. [Pure ASGI middleware for logging, request_id in two places](#8-pure-asgi-middleware-for-logging-request_id-in-two-places)
9. [JWT refresh: re-issue, not rotation](#9-jwt-refresh-re-issue-not-rotation)
10. [Rate limiting: sliding window counter in Redis, no Lua](#10-rate-limiting-sliding-window-counter-in-redis-no-lua)
11. [Model chain fallback for Claude Vision](#11-model-chain-fallback-for-claude-vision)

---

### 1. Atomic quota reservation via `ON CONFLICT ... RETURNING` with `WHERE`

**Decision.** Quota reservation is a single SQL statement:
`INSERT INTO quotas (...) VALUES (...) ON CONFLICT (user_id, period_key) DO UPDATE SET used = quotas.used + EXCLUDED.used WHERE quotas.used + EXCLUDED.used <= quotas.quota RETURNING used, quota`. If the `WHERE` fails, no row comes back; the service reads that as `QuotaExceeded`.

**Alternatives.** The textbook pattern is `SELECT ... FOR UPDATE` to lock the row, check the limit in Python, then `UPDATE`. A SERIALIZABLE transaction with a retry loop was also on the table.

**Why.** The upsert does the check and the increment in one atomic statement, acquiring only a row-level write lock that lasts microseconds. `SELECT FOR UPDATE` holds the lock for the whole Python round-trip — minimal, but under concurrent requests from the same device it still serialises them unnecessarily. SERIALIZABLE would need serialization-failure handling in application code. One subtlety: `WHERE` only fires on the `DO UPDATE` branch, so the very first insert for a (user, period) has no limit check — a Python guard clause in `reserve()` catches that edge case.

### 2. Savepoint-per-test against real Postgres

**Decision.** Tests hit a real `notae_test` Postgres database, not SQLite. Each test opens a connection, starts a transaction + savepoint, runs, then rolls back the savepoint. One migration run per session.

**Alternatives.** SQLite in-memory (fast, no infra). Dropping and recreating the schema between tests. Transaction-per-test without savepoints. Testcontainers spinning up a fresh Postgres per module.

**Why.** The quota path depends on `ON CONFLICT ... RETURNING` with Postgres-specific semantics (§1); SQLite silently diverges. Dropping schema between tests multiplied suite time by ~30x. Transaction-per-test without savepoints breaks because the application code itself issues `commit()` in the router (§5) — the test transaction would end mid-test. Savepoints let the app `commit()` into the outer test transaction and still be rolled back cleanly at teardown. Testcontainers is overkill when developers already run `docker compose up`.

### 3. Rollback policy: upstream failures yes, 4xx no

**Decision.** Quota is rolled back when the upstream call fails with 5xx / 429 / 529 or a network error. It is **not** rolled back on 4xx responses from the upstream (bad input, oversized image, unsupported format).

**Alternatives.** Always roll back (user-friendly). Never roll back (strict accounting). Partial credit based on failure kind.

**Why.** 4xx means the user burned an upstream slot with a bad request — Anthropic and OpenAI charge for the call attempt regardless. Refunding the quota would create an abuse vector: send garbage images in a tight loop, get infinite effective quota. 5xx / 429 / 529 / network errors are not the user's fault; refunding is both fair and necessary (otherwise a flaky upstream drains the user's monthly limit). The rollback itself is best-effort (`contextlib.suppress`) — if the rollback statement fails for some reason, the original error still propagates; we don't want to mask upstream failure with a DB bookkeeping issue.

### 4. `period_key` as `YYYY-MM` string, not a timestamp

**Decision.** The quota period is identified by a string column `period_key TEXT` with values like `"2026-12"`. Indexed as part of the composite PK `(user_id, period_key)`.

**Alternatives.** `TIMESTAMPTZ period_start`. `DATE period_start`. Separate `year INT, month INT` columns.

**Why.** Three practical wins. First, the ON CONFLICT upsert (§1) needs exact equality on the conflict target — string comparison is trivially exact, timestamp equality in a timezone-aware column is a foot-gun (`2026-12-01 00:00:00+00` vs the same instant in another zone). Second, logs, JSON payloads, and Redis keys all stay human-readable: `period_key=2026-12` is grep-friendly. Third, the "current period" computation is a one-liner `datetime.now(UTC).strftime("%Y-%m")` with no risk of DST or month-boundary ambiguity. The trade-off is you can't do date arithmetic in SQL — but the app never needs to; it only reads one period at a time.

### 5. Unit of Work at the router, not the service

**Decision.** Services accept an `AsyncSession` and mutate it (writing rows, updating counters) but never commit. The router commits at the end of the handler, after the service call returns. One HTTP request = one DB transaction.

**Alternatives.** Commit inside each service method. A context-manager-based UoW object passed through dependencies. Commit in a middleware after the handler.

**Why.** Commits inside services make them impossible to compose: `vision_service.scan()` and `quota_service.commit()` would each be atomic in isolation, but they'd be two transactions when called back-to-back — if the second one failed, the first would already be durable. Moving the commit to the router keeps the whole request atomic: either everything persists or nothing does. Compared to a dedicated UoW object: FastAPI's dependency injection already gives us exactly that via `Depends(get_session)` with the commit on the handler's path. No new abstraction earned its keep. A commit middleware was rejected because exception handling (rollback on `AppError`, commit on success) belongs next to the handler, not as magic one layer removed.

### 6. Multi-stage Docker with non-root user and Python-based HEALTHCHECK

**Decision.** Two-stage Dockerfile: `uv` builder image resolves and builds the virtualenv, then copies it into a `python:3.14-slim-bookworm` runtime. The runtime runs as a non-root user `app` created in the image. HEALTHCHECK uses `python -c 'import urllib.request; ...'` rather than `curl`.

**Alternatives.** Single-stage with uv in production. Running as root for simplicity. Adding `curl` to the runtime for a one-line HEALTHCHECK.

**Why.** Multi-stage keeps the runtime free of build tooling (uv, compilers, dev headers) — smaller image, smaller attack surface, less to audit. Non-root user is a cheap mitigation: even if something in the app is exploited, the attacker doesn't own the container filesystem outright. The HEALTHCHECK quirk is more interesting: `slim-bookworm` ships without `curl`, and installing it just for the healthcheck adds ~10 MB and a stdlib-equivalent dependency. `urllib.request` is already in Python's stdlib, so the healthcheck costs zero extra bytes.

### 7. Alembic reads `sqlalchemy.url` from Settings in `env.py`

**Decision.** `alembic.ini` has the `sqlalchemy.url` line commented out. The real URL is injected in `alembic/env.py` by calling `get_settings().database_url` and setting the config value programmatically.

**Alternatives.** Hardcoding the URL in `alembic.ini`. Templating `alembic.ini` with environment-variable substitution at startup.

**Why.** Hardcoding couples migrations to one environment or requires per-environment .ini files. ENV-var templating in .ini is awkward to debug (interpolation errors are opaque). Pulling from Settings means migrations use the exact same URL the app uses — if the app can connect, Alembic can too, and there's a single source of truth for `DATABASE_URL`. The dev-setup instruction becomes "set `DATABASE_URL`" instead of "set it in two places".

### 8. Pure ASGI middleware for logging, request_id in two places

**Decision.** The access-logging middleware is a plain ASGI callable (`async def __call__(self, scope, receive, send)`), not a Starlette `BaseHTTPMiddleware`. Each request's ID lives both in a `ContextVar` (for application loggers) and in `scope["state"]` (for the middleware's own send-wrapper).

**Alternatives.** `BaseHTTPMiddleware` (simpler API). Just a ContextVar. Just `scope["state"]`.

**Why.** `BaseHTTPMiddleware` wraps the request in an anyio task group to let you await the response body; this changes the task structure in ways that break ContextVar propagation from downstream code in some edge cases (documented Starlette issue). A pure ASGI middleware is a few more lines but avoids the task-group entirely. For request_id: application loggers can't see `scope["state"]` directly (they get a `LogRecord`, not a request), so the ContextVar is necessary for them. The middleware itself reads `scope["state"]` because it runs outside the request context during the response-send phase, where the ContextVar may not be live. Two storage sites, one value, written once per request.

### 9. JWT refresh: re-issue, not rotation

**Decision.** `/v1/auth/refresh` returns a new access token and **the same** refresh token the client sent in. True rotation (issue a new refresh, invalidate the old one) is deferred.

**Alternatives.** Full rotation with a `revoked_tokens` table. Rotation with a `token_version` column on `users`. No refresh endpoint, just long-lived access tokens.

**Why.** Rotation without a revocation table is theatre: if the old refresh token leaks, nothing stops the attacker from using it in parallel with the legitimate client — there's no server-side state that marks it invalid. Shipping decorative rotation gives a false sense of security. The honest move is to acknowledge the gap, keep refresh re-issue (which still rotates the *access* token every 30 minutes, limiting damage from a leaked access token), and add real rotation together with a `revoked_tokens` table when the product actually needs it. The `/refresh` endpoint also checks that the user still exists in the DB — a cheap guard against "deleted user with an unexpired refresh".

### 10. Rate limiting: sliding window counter in Redis, no Lua

**Decision.** Per-key sliding-window counter implemented with two Redis commands (`ZREMRANGEBYSCORE` + `ZADD` + `ZCARD`) wrapped in a `MULTI/EXEC` pipeline. One dependency factory `rate_limit(bucket, limit, window, scope)` per endpoint. Client IP is parsed from `X-Forwarded-For` in middleware before the dep runs.

**Alternatives.** Fixed window (single `INCR` + `EXPIRE`). Token bucket. Lua-script-based sliding window. A library like `slowapi` or `fastapi-limiter`.

**Why.** Fixed window is one command but suffers from edge bursts: a user can send `limit` requests at second 59 and another `limit` at second 61, doubling their effective rate. Token bucket is the gold standard but either needs a Lua script to update atomically or two round-trips with a race window. Sliding window counter via sorted set is a middle ground: atomic enough via pipeline, no Lua maintenance, cost is `O(log n)` on the set size which is bounded by the limit itself (typically ≤100 elements). Libraries were rejected because the per-endpoint quota semantics (per-IP vs per-device, custom bucket names) and the `X-RateLimit-*` + `Retry-After` header shape I wanted were simpler to write than to configure. `fakeredis` in tests means rate-limit tests run in-process with zero network — the same code path as prod Redis.

### 11. Model chain fallback for Claude Vision

**Decision.** `ANTHROPIC_VISION_MODELS` is a comma-separated chain. The Vision client tries models in order; on HTTP 404 with `error.type == "not_found_error"` (Anthropic's documented deprecation signal), it advances to the next model without retrying. Other errors (429 / 5xx / 529 / network) retry on the current model via tenacity and never trigger fallback. Chain exhaustion raises `VisionFailed(reason="all_models_not_found", models_tried=[...])` and rolls back the quota.

**Alternatives.** Single configured model (original behaviour). Fallback on any 4xx. Same-model retry on 404 as well, in case it's transient.

**Why.** The original single-model setup fails silently to end-users the day Anthropic deprecates the ID — the endpoint returns 502 with no indication it's a model issue. Chain fallback is a cheap insurance policy against the one upstream event that's guaranteed to happen eventually. Fallback on any 4xx is wrong: a 400 for an unsupported image format would cycle through all four models for the same bad input, wasting four API calls to tell the user the same thing. Retrying 404 on the same model is pointless — a deprecated model doesn't un-deprecate in 2 seconds. Each fallback logs a warning with `fallback_reason="not_found_error"` (room for future triggers) and `from_model` / `to_model`; successful calls log `final_model` so observability tooling can see when the first entry in the chain starts quietly dying and flag it for rotation.