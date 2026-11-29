# health-bot — WhatsApp Hospital Appointment Agent

**Demo video:** [watch the demo](https://drive.google.com/file/d/124KEMmQ6EsrBk75LmklIolqTF6F1jYFI/view?usp=sharing)

A multi-hospital WhatsApp assistant. Patients book, cancel and reschedule appointments in plain
language, for themselves or a family member. The bot remembers their preferences (with consent),
offers freed slots to people on a waitlist, sends reminders, and answers hospital FAQs from the
hospital's own documents.

The agent is a LangGraph ReAct loop. The LLM only reasons and picks tools; every business rule
(locking, ownership, ranking, confirmation) lives in deterministic Python services. Every write
(book, cancel, reschedule, join waitlist, forget my data) pauses and waits for the patient to tap
**Confirm** on WhatsApp.

- Requirements: [PRD.md](PRD.md)
- Decisions that refine or differ from the PRD: [docs/decisions.md](docs/decisions.md) and
  [docs/decisions/](docs/decisions/) (one file per later phase)
- How the build went, including reviewer catches: [docs/ai-workflow.md](docs/ai-workflow.md)

## How it works

```
WhatsApp (Twilio or Meta Cloud API)
   │  webhook: signature check, dedupe, rate limit
   ▼
Redis Stream (inbound, sharded by phone)  ──►  agent worker
                                                  │  one LangGraph run per thread,
                                                  │  checkpointed in Postgres
                                                  ▼
   ingest → safety → load_context → agent ⇄ tools
                                       └─► confirm → wait_confirm (interrupt) → execute_write
                                       └─► respond → post_turn
                                                  │  tools call domain services only
                                                  ▼
   appointments · waitlist · memory · rag · notifications · patients
        │ state change + event in one transaction (Postgres outbox)
        ▼
   outbox dispatcher ──► consumers (notifications, waitlist, memory inference)
   scheduler ──► reminders, offer expiry, follow-ups, retries
   hospital adapters (mock / FHIR / REST) behind timeout, retry and a circuit breaker
```

Key guarantees:

- **No double bookings.** A Redis hold while the patient decides, a `HELD` row under a partial
  unique index once they confirm, then the hospital's own booking.
- **Identity never comes from the LLM.** Tools read patient, family member and hospital from
  graph state, and service calls are scoped to the channel's hospital.
- **Events are never lost.** They are written to the `outbox` table in the same transaction as
  the change, and consumers are idempotent (`processed_events`).
- **Emergencies skip the LLM.** Phrases like "chest pain" get the emergency number and a
  helpdesk ticket immediately.
- **Memory needs consent.** It holds booking preferences only (no clinical data), and
  "forget my data" erases it.
- **Working memory is kept by turn.** The last 8 patient turns are kept verbatim, older turns
  fold into a rolling summary, and the full transcript stays in `message_log`.

## Tech stack

Python 3.12 · [uv](https://docs.astral.sh/uv/) · FastAPI · Pydantic v2 · SQLAlchemy 2 (async) +
asyncpg · Alembic · PostgreSQL 16 + pgvector · Redis 7 · LangGraph · OpenRouter (any
OpenAI-compatible model) · structlog · pytest + testcontainers · Next.js (dev chat UI).

Kafka from the PRD is deferred. Domain events use the Postgres outbox and inbound WhatsApp
messages use Redis Streams.

## Project structure

```
health-bot/
├── app/
│   ├── main.py            FastAPI app: /healthz /readyz /metrics, webhook, admin, /dev/chat
│   ├── config.py          all settings (pydantic-settings, read from .env)
│   ├── db.py  redis.py    connections, Base, UUIDv7 ids
│   ├── extensions.py      plug-in lists for tools, routers and button handlers
│   ├── workers.py         background roles: scheduler | dispatcher | domain | sync
│   ├── cli.py             `python -m app.cli chat` terminal chat
│   ├── agent/             LangGraph graph, nodes/, prompts, turn window, runner, inbound worker
│   ├── tools/             LLM tools: appointments, family, memory, waitlist, FAQ, handoff
│   ├── appointments/      appointment service (single writer), slot locks, ranking, pending actions
│   ├── patients/          identity by phone, dependants, consent
│   ├── hospitals/         hospitals, channels, doctor directory
│   ├── integrations/      hospital adapters (mock, FHIR, REST), circuit breaker, slot cache, sync
│   ├── memory/            preferences, notes (pgvector), merge/decay, LLM extractor, inference
│   ├── waitlist/          waitlist entries, time-boxed offers, accept/decline/expiry
│   ├── notifications/     confirmations, reminders, templates, 24-hour window rule
│   ├── scheduler/         scheduled_jobs worker (FOR UPDATE SKIP LOCKED) and job registry
│   ├── events/            event envelope, outbox, dispatcher, idempotent consumers
│   ├── rag/               FAQ document ingest, hospital-scoped retrieval, grounded answers
│   ├── channel/           WhatsApp webhook, Twilio and Meta clients, Redis Stream queue, message log
│   ├── admin/             handoff tickets, document upload, JWT auth, audit log
│   └── dev/               POST /dev/chat (ENV=dev only, localhost only)
├── alembic/               migrations
├── scripts/seed.py        demo data: 2 hospitals, 10 doctors, 14 days of slots, 3 patients
├── tests/                 unit/, integration/ (real Postgres + Redis), agent/ (scripted fake LLM)
├── frontend/              Next.js dev chat page that talks to /dev/chat
├── docs/                  decisions and AI workflow log
├── docker-compose.yml     postgres (pgvector) and redis, bound to 127.0.0.1
└── PRD.md  CLAUDE.md
```

Each domain package owns its `models.py`; `app/models.py` imports them all so Alembic sees the
full schema.

## Installation

### Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/getting-started/installation/)
- Docker (for Postgres and Redis, and for the integration tests)
- Node.js 20+ (only for the dev chat UI)
- Optional: an [OpenRouter](https://openrouter.ai) API key. Without one, the chat uses an offline
  rule-based demo model.
- Optional, for real WhatsApp: a Twilio account (the WhatsApp sandbox is enough) and ngrok

### 1. Clone and install

```bash
git clone https://github.com/krishnaAiGen/health-bot.git
cd health-bot
uv sync
cp .env.example .env
```

Open `.env` and check `ENV=dev`. A missing `ENV` runs as production, which refuses placeholder
secrets and turns off `/dev/chat`. Add `OPENROUTER_API_KEY` and the model names if you have a key.

### 2. Start Postgres and Redis

```bash
docker compose up -d --wait
```

The containers use ports 5433 (Postgres) and 6380 (Redis) on localhost, so they don't clash with
local installs.

### 3. Create the schema and demo data

```bash
uv run alembic upgrade head
uv run python scripts/seed.py
```

### 4. Run

API (port 8000):

```bash
uv run uvicorn app.main:app --reload
curl localhost:8000/readyz        # {"postgres":"ok","redis":"ok"}
```

Background workers, each in its own terminal (needed for reminders, waitlist offers, memory
inference and slot sync):

```bash
uv run python -m app.workers scheduler
uv run python -m app.workers dispatcher
uv run python -m app.workers sync
uv run python -m app.agent.worker          # only for real WhatsApp traffic
```

### 5. Talk to the bot

In the terminal:

```bash
uv run python -m app.cli chat --phone +919800000001
```

Type as the patient. Tap buttons with `/confirm`, `/change`, `/yes`, `/no` or `/tap <PAYLOAD>`.
Add `--model demo` to force the offline model.

Or in the browser, with the API running:

```bash
cd frontend
cp .env.example .env.local       # BACKEND_URL=http://127.0.0.1:8000
npm install
npm run dev                      # http://localhost:3000
```

Try "Book a cardiologist tomorrow evening", "Cancel my appointment", "Book for my mother",
"I always want Dr. Sharma for heart checkups" or "What do you remember about me?".

### 6. Real WhatsApp through Twilio (optional)

1. In `.env` set `WA_PROVIDER=twilio`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` and
   `TWILIO_WHATSAPP_FROM`. For the sandbox, the sender is `+14155238886`.
2. Create the quick-reply button templates once, then copy the three printed IDs into `.env`:
   ```bash
   uv run python -m app.channel.twilio_setup
   ```
   Without them the consent and Confirm buttons cannot be sent.
3. Expose the API with `ngrok http 8000`. Set `TWILIO_WEBHOOK_URL` to
   `https://<your-ngrok-host>/webhooks/whatsapp` and put the same URL in the Twilio sandbox
   settings. Signatures are checked against this exact URL.
4. Add a `channels` row whose id is the sender number, linked to one of the seeded hospitals.
   Otherwise messages arrive with no hospital attached.
5. Join the sandbox from your phone by sending `join <your-sandbox-word>` to the sender number.
   Then run the API, `app.agent.worker` and the workers above.

The Meta Cloud API is supported as an alternative (`WA_PROVIDER=meta` with `WA_APP_SECRET`,
`WA_VERIFY_TOKEN` and `WA_ACCESS_TOKEN`).

## Configuration

All settings are environment variables; `.env.example` lists every one. The main groups:

| Group | Variables |
| --- | --- |
| Runtime | `ENV` (`dev`, `test`, `staging`, `prod`), `DATABASE_URL`, `REDIS_URL` |
| LLM | `LLM_PROVIDER`, `OPENROUTER_API_KEY`, `LLM_MODEL`, `LLM_SMALL_MODEL`, `EMBEDDING_MODEL`, `EMBEDDING_DIM` |
| WhatsApp | `WA_PROVIDER`, `TWILIO_*`, or `WA_*` for Meta |
| Security | `JWT_SECRET`, `ENCRYPTION_KEY` (both required in staging and prod) |
| Tunables | `SLOT_HOLD_TTL_S`, `OFFER_HOLD_TTL_S`, `MAX_AGENT_STEPS`, `AGENT_KEEP_TURNS`, `AGENT_SUMMARIZE_AFTER_TURNS` |

Model names live only in configuration, never in code.

## Development

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy app
uv run pytest -q --cov=app
```

Integration and agent tests start their own Postgres and Redis containers with testcontainers,
so Docker must be running. Tests never call a real LLM or WhatsApp: agent tests use a scripted
fake chat model and a fake WhatsApp client.

## Status

| Phase | Scope | State |
| --- | --- | --- |
| 1 | Foundation: config, compose, schema, seed, health endpoints | Done |
| 2 | Domain core: patients, mock adapter, slot cache, appointment service, outbox | Done |
| 3 | Agent: LangGraph graph, tools, confirm flow, checkpointer, CLI and dev chat | Done |
| 4 | Memory: preferences, notes, consent, extractor, inference, forget | Done |
| 5 | Scheduler, notifications, reminders, follow-ups | Done |
| 6 | Waitlist offers, accept/decline/expiry, chain reaction | Done |
| 7 | WhatsApp channel: webhook, Twilio and Meta clients, Redis Stream worker | Built; not yet tested with a live number |
| 8 | FAQ from hospital documents, safety, human handoff | Done |
| 9 | Real adapters, circuit breaker, sync worker | Done |
| 9 | Admin API with roles, PII encryption, erasure, observability, eval suite | To do |

Active work is on the `feature/phases-5-9` branch.
