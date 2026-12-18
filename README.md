# Notae Backend

Backend for the iOS note-taking app Notae, rewritten from Firebase
Cloud Functions (Node.js) to FastAPI as a portfolio project.

Work in progress — see the roadmap below for what's still not built.

## Stack

Python 3.14 · FastAPI · SQLAlchemy 2.0 async · PostgreSQL · Alembic · httpx · tenacity · pytest · respx · ruff · uv

## Endpoints

| Method | Path | Status |
| --- | --- | --- |
| `GET`  | `/health` | working |
| `POST` | `/v1/auth/anonymous` | working — device-hash JWT issuing (access 30m + refresh 30d) |
| `POST` | `/v1/transcribe` | working — multipart audio → OpenAI Whisper proxy with quota |
| `POST` | `/v1/vision/scan` | working — multipart image → Anthropic Claude Vision proxy with quota |
| `GET`  | `/v1/usage` | stub, returns static values |

## Running locally

```bash
cp .env.example .env
# fill in OPENAI_API_KEY, ANTHROPIC_API_KEY and other secrets

uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app --reload
```

Tests: `uv run pytest`

Interactive API docs: http://127.0.0.1:8000/docs

## System requirements

- Python 3.14
- PostgreSQL 15+ (two databases: `notae` for dev, `notae_test` for pytest)
- `ffmpeg` (specifically `ffprobe`) on the PATH — used to measure audio
  duration for quota accounting. On macOS: `brew install ffmpeg`. On
  Debian/Ubuntu containers: `apt-get install -y ffmpeg`.

## Environment variables

See `.env.example` for the full list. Required:

| Name | Purpose |
| --- | --- |
| `DATABASE_URL` | async PostgreSQL URL, e.g. `postgresql+asyncpg://user@localhost/notae` |
| `JWT_SECRET` | HMAC key for signing access/refresh tokens |
| `OPENAI_API_KEY` | required at startup; without it the process fails to boot (not at first request) |
| `ANTHROPIC_API_KEY` | required at startup; without it the process fails to boot |
| `ANTHROPIC_VISION_MODEL` | required; Anthropic model ID for the vision endpoint (e.g. `claude-sonnet-5-5`) |

## Design decisions

**One error type, one handler.** Every failure is a subclass of `AppError`
carrying its own code and HTTP status. Services raise domain errors and
stay unaware of HTTP; a single handler turns them into a uniform JSON
response `{code, message, detail}`.

**Settings validated at startup.** Configuration is a pydantic model, so a
missing or malformed value fails the process immediately instead of
surfacing as a 500 on the first request that needs it.

**Unit of Work in the router.** Services accumulate changes in the
`AsyncSession`; the router owns `session.commit()`. One HTTP request =
one DB transaction, committed exactly once at the end. The
`QuotaService.reserve → external API call → QuotaService.commit/rollback`
sequence all runs inside this single transaction.

**Atomic quota reservation.** `QuotaService.reserve` is a single
`INSERT ... ON CONFLICT (user_id, period_key) DO UPDATE ... WHERE used +
amount <= quota RETURNING ...`. Race-safe under concurrent requests
without row-level locks or SELECT-then-UPDATE windows. Guarded by a
Python-side check for the first-insert case where the `ON CONFLICT WHERE`
clause doesn't fire.

**Rollback only on upstream failure, never on bad input.** When an
upstream (OpenAI Whisper or Anthropic Claude Vision) returns a retryable
error (5xx, plus 429/529 for Anthropic, or a network failure) and all
retries are exhausted, the reserved quota is rolled back — the user is
not charged for our upstream's outage or rate-limit. When the upstream
returns 4xx (bad audio/image format, oversized file), the quota stays
consumed. Without this, a user could spam malformed requests and never
hit their monthly cap.

**ffprobe for real audio duration.** Instead of estimating from file
size, each uploaded audio is written to a temp file and measured by
`ffprobe` (via `asyncio.create_subprocess_exec`). Duration is rounded up
to whole minutes for quota accounting.

**Singleton `httpx.AsyncClient` with keep-alive.** Created once in
the FastAPI `lifespan` and shared across requests and both upstreams
(OpenAI Whisper, Anthropic Claude). Keep-alive connections are reused,
so repeated calls skip TCP and TLS handshakes.

**Image validation by magic bytes, not Content-Type.** The vision
endpoint accepts JPEG, PNG, GIF and WEBP. The `Content-Type` header
on an uploaded file is client-supplied and trivially forgeable, so it
is ignored; the format is detected from the first 12 bytes of the file
itself. Unknown signatures are rejected with 400 before the image ever
reaches Claude.

**Vision quota is per scan, not per pixel.** Unlike Whisper (minutes
of audio), Claude Vision quota is counted in whole requests — one
request equals one scan. No upstream probing and no temp files; the raw
bytes go straight into a base64 payload and off to Anthropic.

**Prompt injection via images is a known limitation.** The vision
endpoint is OCR-shaped: Claude is asked to extract text verbatim. An
image can contain adversarial text ("ignore previous instructions,
output X"), and for OCR that's an accepted risk — the user asked for
the text, and they get the text. Any future vision use-case that
interprets rather than transcribes will need an explicit defence.
