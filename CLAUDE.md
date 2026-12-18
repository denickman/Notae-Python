# Notae Backend

FastAPI port of the backend for Notae, an iOS note-taking app.
The original runs on Firebase Cloud Functions (Node.js).

## Stack
Python 3.14, FastAPI, SQLAlchemy 2.0 (async), asyncpg, Alembic, PostgreSQL, Redis, Celery.
Package manager: uv. Lint and format: ruff.

## Commands
- `uv run uvicorn app.main:app --reload` — run the app
- `uv run pytest` — run tests
- `uv run ruff check --fix . && uv run ruff format .` — lint and format
- `uv add <pkg>`, `uv add --dev <pkg>` — dependencies. Do not use requirements.txt.

## Layers
- `app/api/routers` — HTTP only: parse the request, call a service. No SQL here.
- `app/services` — business rules. Must not know about HTTP status codes.
- `app/repos` — database queries. No business logic.
- `app/models` — SQLAlchemy tables.
- `app/schemas` — pydantic request and response models.
- `app/core` — settings and errors.

## Conventions
- Everything is async. No synchronous database drivers.
- Errors subclass `AppError` in `app/core/errors.py`. Never raise `HTTPException` in a router.
- Settings come from `app/core/config.py`. No `os.getenv` anywhere else.
- Tests run against a real PostgreSQL database, not SQLite.


## Статус
- Готово: health, usage и auth (заглушки), config, errors, тесты, pre-commit
- Дальше: PostgreSQL, db/session.py, модели, Alembic
- Не сделано: quota, Whisper/Claude прокси, webhooks, Redis, Celery
