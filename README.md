# Notae Backend

Async FastAPI backend for the Notae iOS app: anonymous JWT auth, audio transcription (OpenAI Whisper), image OCR (Anthropic Claude Vision), and monthly usage quotas. Portfolio port of the original Firebase Cloud Functions implementation.

## Non-goals

Deliberately out of scope — these belong to the iOS product layer or don't exercise backend skills worth demonstrating:

- **Apple IAP receipt validation + App Store Server Notifications** — subscription state is an iOS concern; validating StoreKit JWTs would mostly be ceremony, not backend design.
- **iCloud aggregation / cross-device sync** — handled on-device by CloudKit; the backend is intentionally stateless per device.
- **Paid tiers (Plus/Pro)** — quota scaling + Stripe integration would double the surface area without adding new patterns beyond what's already shown.
- **Scheduled cleanup jobs** — no retention requirement yet; Postgres + monthly `period_key` partitioning keeps row counts bounded for the foreseeable future.

## Stack

Python 3.14, FastAPI, SQLAlchemy 2.0 (async), PostgreSQL, Alembic, httpx, tenacity, Redis (+ fakeredis in tests), pytest, respx, ruff, uv. Docker (multi-stage build, compose for dev/prod + override). GitHub Actions CI runs ruff + pytest on every PR and push to `main`.

## Endpoints

| Method | Path                  | Auth | Rate limit       | Purpose                                                  |
| ------ | --------------------- | ---- | ---------------- | -------------------------------------------------------- |
| GET    | `/health`             | —    | none             | Readiness probe                                          |
| POST   | `/v1/auth/anonymous`  | —    | 10/min per IP    | Device hash → access (30m) + refresh (30d) JWT pair      |
| POST   | `/v1/auth/refresh`    | —    | 30/min per IP    | Refresh JWT → new access JWT (same refresh re-issued)    |
| POST   | `/v1/transcribe`      | JWT  | 20/min per device| Multipart audio → Whisper; quota in minutes (via ffprobe)|
| POST   | `/v1/vision/scan`     | JWT  | 20/min per device| Multipart image → Claude Vision; quota in scans          |
| GET    | `/v1/usage`           | JWT  | 60/min per device| Current period's voice + image usage                     |

All responses include `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset`. 429 responses add `Retry-After`. Error bodies use the envelope `{code, message, detail, request_id}`.

## Quick start (Docker)

```bash
cp .env.example .env
# edit .env: set ANTHROPIC_API_KEY, OPENAI_API_KEY, JWT_SECRET

docker compose up -d
# API on http://localhost:8000, Postgres on :5433, Redis on :6379
```

The dev override mounts `./app` into the container with `--reload`, so edits picked up live.

## Quick start (bare-metal)

```bash
# Prerequisites: Python 3.14, uv, running Postgres + Redis, ffmpeg
uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app --reload
```

## Smoke tests

```bash
# 1. Health check (no auth)
curl -s http://localhost:8000/health
# {"status":"ok"}

# 2. Full flow: issue a token, run OCR on a local image
TOKEN=$(curl -s -X POST http://localhost:8000/v1/auth/anonymous \
  -H "Content-Type: application/json" \
  -d '{"device_hash":"'$(printf 'a%.0s' {1..64})'"}' | jq -r .access_token)

curl -X POST http://localhost:8000/v1/vision/scan \
  -H "Authorization: Bearer $TOKEN" \
  -F "image=@./my-receipt.png"

# 3. Check current usage for that device
curl -s http://localhost:8000/v1/usage \
  -H "Authorization: Bearer $TOKEN" | jq
```

Interactive OpenAPI docs are at `http://localhost:8000/docs`.

## Environment variables

See `.env.example` for the full list with inline comments. The ones worth calling out:

- `DATABASE_URL` — `postgresql+asyncpg://…` (async driver is required)
- `REDIS_URL` — rate-limit counters live here; `fakeredis` is used in tests only
- `JWT_SECRET` — HS256 signing key; rotate per environment
- `ANTHROPIC_VISION_MODELS` — comma-separated model chain; tried in order on deprecation (see [DECISIONS.md §11](./DECISIONS.md#11-model-chain-fallback-for-claude-vision))
- `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` — upstream credentials

## System requirements

- **ffmpeg** (provides `ffprobe`) — required for `/v1/transcribe` to compute audio duration before calling Whisper. The Docker image installs it; for bare-metal, `brew install ffmpeg` / `apt-get install ffmpeg`.
- **Postgres 15+** — uses `ON CONFLICT ... DO UPDATE ... WHERE ... RETURNING` for atomic quota reservation.
- **Redis 6+** — sliding-window counters, no scripting required.

## Tests & linting

```bash
# Requires a running Postgres with a `notae_test` database reachable at DATABASE_URL
DATABASE_URL="postgresql+asyncpg://notae:change_me_in_production@localhost:5433/notae" \
  uv run pytest -v

uv run ruff check app tests
uv run ruff format --check app tests
```

Tests run against a real Postgres (not SQLite) via a savepoint pattern — see [DECISIONS.md §2](./DECISIONS.md#2-savepoint-per-test-against-real-postgres). HTTP upstreams are mocked with `respx`; Redis is replaced with `fakeredis` per function.

## Architecture

Layered, strict separation:

```
app/api/routers/    HTTP only, no SQL
app/services/       business logic, no HTTP status codes
app/repos/          SQL
app/models/         SQLAlchemy ORM
app/schemas/        pydantic request/response models
app/clients/        httpx wrappers for OpenAI / Anthropic
app/core/           Settings, AppError hierarchy, logging
```

Unit-of-work on the HTTP layer: services accumulate changes in an `AsyncSession`, the router commits at the end of the request. One HTTP request = one DB transaction.

See [**DECISIONS.md**](./DECISIONS.md) for the engineering rationale behind the non-obvious choices (quota concurrency, test isolation, rollback policy, JWT refresh, rate limiting, model fallback, etc.).