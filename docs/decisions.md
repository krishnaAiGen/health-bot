# Decisions log

Choices the PRD leaves open, or where we deviate from it. Format: date, decision, alternatives, reason.

## 2026-11-29 — Package manager: uv
- Alternatives: poetry.
- Reason: user decision; faster, single tool for Python + deps.

## 2026-11-29 — LLM provider: OpenRouter
- Alternatives: direct Anthropic / OpenAI SDKs.
- Reason: user decision; one key for many models. Implemented via `langchain-openai` `ChatOpenAI` with `base_url=https://openrouter.ai/api/v1` behind the `agent/llm.py` factory (phase 3). Model ids live only in env.

## 2026-11-29 — Kafka deferred
- Alternatives: Kafka/Redpanda as the PRD specifies.
- Reason: user decision; likely unnecessary at v1 scale. Domain events go to the Postgres `outbox` table in the same transaction and a polling dispatcher fans them out to in-process consumers behind an `EventBus` interface (phase 2). `processed_events` keeps consumers idempotent. The inbound WhatsApp queue technology is decided in phase 7.

## 2026-11-29 — PRD file renamed to `PRD.md`
- Reason: the reviewer agents and `phase-gate` skill read `PRD.md` and `CLAUDE.md` from the repo root.

## 2026-11-29 — `mock_slots` table added
- Alternatives: generate mock slots in memory on every call.
- Reason: PRD 7.4 says `MockAdapter` is an "in-DB fake schedule" and the seed script must create "14 days of mock slots", so the fake hospital schedule needs a table. It is an integration detail, not a domain table.

## 2026-11-29 — `app/hospitals/` module
- Alternatives: put hospitals/channels/doctors models under `integrations/` or `appointments/`.
- Reason: PRD layout has no owner for these three tables. A small `hospitals` module keeps `integrations/` about adapters and `appointments/` about bookings.

## 2026-11-29 — `handoff_tickets` and `audit_log` models live in `app/admin/`
- Reason: both are read primarily by the admin API; no better owner in the PRD layout.

## 2026-11-29 — `memory_consent` is nullable
- Reason: three states are needed: not yet asked (NULL), consented (true), declined (false). The PRD's `bool` column does not distinguish "not asked" from "declined".

## 2026-11-29 — `scheduled_jobs.status` gains `CANCELLED`
- Reason: PRD 7.3 says cancel/reschedule "cancel pending reminder jobs"; a distinct status is clearer than deleting rows and keeps an audit trail.

## 2026-11-29 — Containers bound to loopback on non-default ports (Postgres 5433, Redis 6380)
- Alternatives: default ports on all interfaces.
- Reason: the developer machine already runs a local Postgres on 5432 and a Redis on 6379; the containers use 5433/6380 so neither instance is touched. Ports are bound to `127.0.0.1` only (security review): the dev DB will hold test WhatsApp numbers from phase 7 and must not be reachable from the LAN. `DATABASE_URL` / `REDIS_URL` defaults match.

## 2026-11-29 — Settings fail closed outside dev/test
- Reason: security review. `Settings` raises at startup when `ENV` is `staging`/`prod` and `JWT_SECRET` is a placeholder or `ENCRYPTION_KEY` is empty, so a container missing its secrets cannot silently run with forgeable tokens. `DATABASE_URL`/`REDIS_URL` are `SecretStr` so DSN passwords never appear in `repr`/dumps.

## 2026-11-29 — PII redaction in logs from phase 1
- Reason: PRD section 10 requires hashed `patient_id` and masked phones in logs. A structlog processor (`app/logging.py`) hashes id keys and masks phone-shaped values now, before any module starts logging identifiers.

## 2026-11-29 — Demo emergency numbers are `112`
- Reason: security review. Fictional hospital landlines could leak into a prompt and be dialled by a real user; `112` is India's national emergency number and safe to show.

## 2026-11-29 — `processed_events` primary key is `(event_id, consumer)`
- Alternatives: `event_id` alone as in PRD 8.1.
- Reason: three consumers (waitlist, notification, memory inference) share `appointment-events`; each must record its own processing of the same event.

## 2026-11-29 — FK columns and `created_at` are NOT NULL where the PRD leaves them nullable
- Applies to `appointments.patient_id/booked_by/doctor_id/hospital_id`, `doctors.hospital_id`, `patient_preferences.patient_id`, `memory_notes.patient_id`, and every `created_at`.
- Reason: an appointment without a patient or doctor, or a preference without a patient, is never valid; enforcing it in the schema is cheaper than defensive code in every service.

## 2026-11-29 — Status columns are enum-typed with a CHECK constraint
- Alternatives: free `text` as in PRD 8.1.
- Reason: code review. The `uq_active_slot` partial index predicate is case-sensitive, so a stray `'confirmed'` would bypass the no-double-booking guarantee. Columns stay text-compatible (`Enum(native_enum=False)`) but accept only the enum's values; the index predicate is built from `ACTIVE_STATUSES` so there is one source of truth.

## 2026-11-29 — `updated_at` is maintained Python-side as well as server-side
- Reason: code review. A server-only `onupdate=func.now()` expires the attribute after UPDATE and the next read triggers an implicit refresh, which raises `MissingGreenlet` under asyncpg. Python-side `default`/`onupdate` keep the value populated; `server_default` remains for raw SQL.

## 2026-11-29 — Columns with PRD `DEFAULT`s carry `server_default` too
- Reason: code review. Python-only defaults break raw SQL inserts, data migrations and `insert().from_select()`.

## 2026-11-29 — Erasure strategy: cascade from `patients`, anonymise `appointments`
- Alternatives: soft delete with `erased_at` sweep.
- Reason: security review (DPDP right to erasure). `patient_relations`, `pending_actions`, `waitlist_entries`, `handoff_tickets`, `patient_preferences`, `patient_preference_history` and `memory_notes` cascade on patient delete. `appointments` keep their rows for hospital records; the erasure job (phase 9) nulls `reason` and re-points `patient_id`/`booked_by` to a per-hospital "erased patient" placeholder row before deleting the patient. `message_log` rows are deleted by phone hash in the same job.

## 2026-11-29 — PII at rest: decide before the patients service lands (phase 2)
- Open. Security review recommends a `phone_hash` blind index plus encrypted `bytea` for `phone`/`name`/`dob` now rather than in phase 9, because phase 2 lookups will otherwise depend on plaintext `UNIQUE(phone)`. Mitigation regardless of the decision: all phone lookups go through `PatientService.get_by_phone`, so the storage change touches one place.

## 2026-11-29 — `pending_actions` model lives in `app/appointments`
- Reason: the confirm step mostly holds slots; `app/agent` does not exist until phase 3. Revisit if it grows agent-specific fields.

## 2026-11-29 — Demo seed lives in `app/seed.py`, not inside a domain module
- Reason: code review. Seeding touches several modules' models; placing it under `hospitals` made that module reach into `patients`. `scripts/seed.py` is the CLI wrapper.

## 2026-11-29 — No `app`/worker services or Dockerfile in compose yet
- Reason: phase 1 only needs the backing stores; the application image and the six process commands from PRD 11.1 arrive with the processes that need them (phase 2 dispatcher onward).

## 2026-11-29 — `EMBEDDING_DIM` is a schema constant in `app/db.py`
- Alternatives: read the dimension from `Settings.embedding_dim` when declaring vector columns.
- Reason: code review. The dimension is baked into `vector(1536)` columns and the hnsw indexes; a config change cannot alter it. `Settings.embedding_dim` stays (PRD 11.2) and the app refuses to start if it disagrees with the schema constant.

## 2026-11-29 — `handoff_tickets.status` enum: OPEN | IN_PROGRESS | CLOSED
- Reason: PRD gives only the `OPEN` default; the admin reply endpoint (phase 8) needs an in-progress state and closure.
