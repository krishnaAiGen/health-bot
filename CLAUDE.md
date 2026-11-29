# CLAUDE.md — hospital WhatsApp appointment agent

Read `PRD.md` first. It is the source of truth for behaviour; this file covers how to work in the repo.

## Stack
Python 3.12, uv, FastAPI, Pydantic v2, SQLAlchemy 2.x async (2.1 resolved, pinned <2.2) + asyncpg, Alembic, PostgreSQL 16 + pgvector, Redis 7, LangGraph (from phase 3), structlog, pytest + testcontainers.

Decisions that differ from or refine the PRD are in `docs/decisions.md`. Key ones:
- Package manager is **uv**. Run everything as `uv run <cmd>`.
- LLM provider is **OpenRouter** (OpenAI-compatible) behind `app/agent/llm.py`. Model names only in env/config.
- **Kafka is deferred.** Domain events use the Postgres `outbox` table plus a polling dispatcher behind an `EventBus` interface. Inbound WhatsApp messages go on **Redis Streams** (sharded by phone, consumer group, `XAUTOCLAIM`, dead-letter). Do not add a broker without a recorded decision.

## Commands
```
docker compose up -d                       # postgres (pgvector) + redis
uv run alembic upgrade head                # migrations
uv run python scripts/seed.py              # 2 hospitals, 10 doctors, 14 days of mock slots, 3 patients
uv run uvicorn app.main:app --reload       # API on :8000 (ENV=dev adds POST /dev/chat)
uv run python -m app.cli chat --phone +919800000001   # dev chat; offline demo model if no OPENROUTER_API_KEY
uv run ruff check . && uv run ruff format --check .
uv run mypy app
uv run pytest -q                           # integration tests need Docker (testcontainers)
```

## Layout
`app/<module>/` per domain (patients, hospitals, appointments, memory, waitlist, rag, scheduler, events, channel, admin). Each module owns its `models.py`; `app/models.py` imports them all so Alembic sees the full metadata. `app/db.py` has `Base`, `new_id()` (UUIDv7) and the session factory.

## Rules
- The LLM never touches the DB, Redis or hospital adapters; only tools call domain services.
- Appointment service is the single writer of `appointments`.
- Events are written to `outbox` in the same transaction as the state change.
- Store UTC `timestamptz`; never use naive `datetime.now()`. Use `datetime.now(UTC)`.
- Tools take `patient_id` / `acting_for_id` / `hospital_id` from graph state, never from LLM args.
- No clinical data in preferences or memory notes. No long-term memory write without `memory_consent`.
- Tests never call a real LLM or WhatsApp. Use the fakes.
- Write tests alongside each module. Before finishing a phase run `/phase-gate`.
- Record any choice the PRD does not specify in `docs/decisions.md`.
