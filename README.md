# health-bot — WhatsApp Hospital Appointment Agent

A multi-hospital WhatsApp assistant that books, cancels and reschedules appointments in natural
language, remembers patient preferences, and re-fills freed slots from a waitlist. Built with
LangGraph (ReAct loop with human-in-the-loop confirmation), FastAPI, PostgreSQL + pgvector and Redis.

See [PRD.md](PRD.md) for the full requirements and [docs/decisions.md](docs/decisions.md) for
choices made along the way. Build progress follows the phases in PRD section 13.

## Status

| Phase | Scope | State |
| --- | --- | --- |
| 1 | Foundation: scaffold, config, compose, schema, seed, ops endpoints | done |
| 2 | Domain core: patients, mock adapter, slot cache, appointment service, outbox | next |
| 3–9 | Agent, memory, notifications, waitlist, WhatsApp, RAG, admin | planned |

## Quick start

Requirements: Python 3.12, [uv](https://docs.astral.sh/uv/), Docker.

```bash
cp .env.example .env            # fill in OPENROUTER_API_KEY when you reach phase 3
uv sync
docker compose up -d --wait     # postgres (pgvector) on 127.0.0.1:5433, redis on 127.0.0.1:6380
uv run alembic upgrade head
uv run python scripts/seed.py   # 2 hospitals, 10 doctors, 14 days of mock slots, 3 patients
uv run uvicorn app.main:app --reload
curl localhost:8000/readyz      # {"postgres":"ok","redis":"ok"}
```

## Development

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy app
uv run pytest -q --cov=app      # integration tests start their own containers via testcontainers
```

Layout: one package per domain under `app/` (patients, hospitals, appointments, memory, waitlist,
rag, scheduler, events, channel, admin), each owning its `models.py`. `app/models.py` imports them
all so Alembic sees the complete metadata.
