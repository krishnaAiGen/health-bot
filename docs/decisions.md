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
- Reason: user decision; likely unnecessary at v1 scale. Domain events go to the Postgres `outbox` table in the same transaction and a polling dispatcher fans them out to in-process consumers behind an `EventBus` interface (phase 2). `processed_events` keeps consumers idempotent. The inbound WhatsApp queue is Redis Streams (see below).

## 2026-11-29 — Inbound WhatsApp queue: Redis Streams
- Alternatives: Kafka/Redpanda (PRD), Redis lists (`LPUSH`/`BRPOP`), a Postgres `SKIP LOCKED` queue.
- Reason: user decision. Kafka is too heavy for v1 load (50 msgs/s sustained, 200/s burst) and Redis is already a dependency. Streams give consumer groups, acks and redelivery, which lists do not. Streams are sharded by phone (`inbound:{hash(phone) % N}`) with one active consumer per shard, so each patient's messages are processed in order. Stuck messages are reclaimed with `XAUTOCLAIM`; after 5 deliveries they move to `inbound:dead`. Redis runs with AOF (`appendfsync everysec`). Trade-off: if Redis crashes, up to ~1 s of acked-but-unprocessed messages can be lost. That is acceptable because WhatsApp messages are also written to `message_log`. Domain events stay on the Postgres outbox because they need transactional writes.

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

## 2026-11-29 — Services own their transactions
- Alternatives: services take an `AsyncSession` and the caller commits.
- Reason: booking spans Redis, the hospital adapter and two DB transactions; concurrency tests need independent sessions. Each public service method is one unit of work built from an `async_sessionmaker`.

## 2026-11-29 — Booking writes a HELD row before calling the hospital
- Alternatives: Redis-only holds, insert CONFIRMED after the adapter call.
- Reason: code review. A crash between the hospital booking and the commit left an orphaned hospital booking that a replay could not finish. Now: Redis hold while the patient decides → on Confirm, HELD row (guarded by `uq_active_slot`) + `appointment.reconcile_held` job → `adapter.book` (idempotent on `action_id`) → CONFIRMED + `appointment.booked`. A replay of the same action or the reconcile job finishes a HELD row. If the adapter errors, the HELD row is cancelled and the patient told the hospital is unavailable; real adapters (phase 9) must support lookup by idempotency key so a timeout-after-success can be reconciled.

## 2026-11-29 — An expired Redis hold may be re-taken at booking time
- Alternatives: PRD 7.1 "verify lock token" strictly.
- Reason: a patient who takes longer than `SLOT_HOLD_TTL_S` to tap Confirm should still get the slot if nobody else took it (`SlotLocks.ensure`, atomic Lua). Callers must still check their own expiry: `pending_actions.expires_at` in the agent, offer expiry in the waitlist (phase 6).

## 2026-11-29 — Hospital scope is enforced in the service layer
- Reason: security review. Every tool-facing AppointmentService method takes a required `hospital_scope` from graph state (the channel's hospital, `None` on a network number). Doctors and appointments outside the scope, inactive doctors, and other patients' appointments all surface as "not found".

## 2026-11-29 — Authorization is "self or live guardian relation"
- Alternatives: also allow `booked_by`.
- Reason: security review. A guardian whose link was removed must lose access; `booked_by` is recorded for audit only.

## 2026-11-29 — Reschedule links old → new and queues the retry job before the hospital cancel
- Reason: code review. The retry job (`appointment.complete_reschedule`) only moves the old row from CONFIRMED; if the patient cancelled the old one meanwhile it does nothing, and if the new one was cancelled it keeps the old appointment (FR-6). Cancel/reschedule/retry on one appointment are serialized with a short Redis mutex `lock:appt:{id}`. Reschedule emits `appointment.booked` for the new appointment plus `appointment.rescheduled` and `slot.freed` for the old.

## 2026-11-29 — Outbox: single active dispatcher, per-key blocking, dead-letter after 5
- Alternatives: stop the whole batch at the first failure (first version).
- Reason: code review. One poison event blocked every topic. Now a transaction-scoped advisory lock makes one dispatcher active (others are standbys, so per-key order holds); a failed row blocks only later rows with the same key; `attempts`/`last_error`/`dead_at` columns (migration `3b7d2e91c4a5`) dead-letter after 5 attempts, which stands in for PRD 8.3's `*.dlq` topic.

## 2026-11-29 — Tools get identity from a ToolContext built from graph state
- Alternatives: LangGraph `ToolNode` + `InjectedState`.
- Reason: the graph runs reads, the one-write-at-a-time rule and the confirm/interrupt flow itself, so tools are small classes with an LLM-visible Pydantic schema that has no identity fields; `ToolContext.from_state` supplies patient, acting-for, hospital and thread. Same guarantee as InjectedState: the LLM can never set `patient_id`. Non-domain exceptions reach the LLM only as a generic message.

## 2026-11-29 — Confirm step is two nodes: `confirm` then `wait_confirm`
- Reason: LangGraph re-runs a node from the top when it resumes after `interrupt()`. Keeping the side effects (hold, `pending_actions` row, WhatsApp buttons) in `confirm` and only the `interrupt()` call in `wait_confirm` makes them happen once. The pending action id is the write's `action_id`. If the patient types text instead of tapping Confirm, the text is appended as a new HumanMessage after the "not confirmed" ToolMessage and routed through `safety` again (an emergency typed during a confirmation still short-circuits).

## 2026-11-29 — Turn-based working memory instead of message counts
- Alternatives: PRD 4.3 "last 20 messages" in the prompt and "trim messages > 30".
- Reason: user decision. A booking turn is 4–6 messages, so counts mislead and can split a tool call from its result. A turn is one patient message plus everything the agent did in response. `post_turn` folds whole turns beyond `AGENT_KEEP_TURNS` (8) into the rolling summary once there are more than `AGENT_SUMMARIZE_AFTER_TURNS` (10), using the small model; if the summarizer fails, nothing is removed. Never trims while a confirmation is open. The prompt shows the kept turns verbatim, shortens tool results older than 2 turns, and drops the oldest turns from the prompt only if `AGENT_PROMPT_TOKEN_BUDGET` (6000) is exceeded. Every inbound and outbound message is also written to `message_log`, so trimming never loses the transcript.

## 2026-11-29 — LangGraph checkpoint tables live in a `langgraph` schema
- Reason: `AsyncPostgresSaver.setup()` creates its own tables; in `public` they showed up as Alembic drift and survived `downgrade base`. The checkpointer connects with `search_path=langgraph`.

## 2026-11-29 — Consent prompt is sent once per thread, alongside the first reply
- Reason: PRD 6.5 does not say whether the first message waits for consent. Ending the turn would drop a first message like "book a cardiologist tomorrow"; the buttons go first and the agent still answers. `CONSENT:YES/NO` taps (or a typed yes/no right after the prompt) are handled in `ingest` with no LLM call.

## 2026-11-29 — `ingest` ends the turn early for consent replies, stale buttons and unsupported types
- Reason: a `CONFIRM:`/`CHANGE:` tap with no paused confirmation (duplicate delivery, old message) must not reach the LLM or re-run a write; it gets "That request has expired". The graph has an extra `ingest → END` edge for this.

## 2026-11-29 — CLI chat runs the graph in-process, with an offline demo model
- Alternatives: the CLI calls `POST /dev/chat` over HTTP (PRD 9.5).
- Reason: no server needed for a demo. `--model auto` uses OpenRouter when `OPENROUTER_API_KEY` and `LLM_MODEL` are set, otherwise `DemoChatModel`, a small rule-based stand-in that drives the same tools. Tests use `FakeChatModel` (scripted) and never either of these. `/dev/chat` exists too, only when `ENV=dev`.

## 2026-11-29 — One hold per thread instead of a per-patient hold cap
- Reason: security review suggested capping holds per patient. The graph allows one open confirmation per thread and releases its hold on any non-confirm reply, so a patient can hold at most one slot per conversation. Revisit with the rate limiter in phase 7.

## 2026-11-29 — Settings default to `ENV=prod` (fail closed)
- Alternatives: default `dev` (phase 1).
- Reason: security review. A deploy that forgets `ENV` would have exposed the unauthenticated `/dev/chat`, which returns confirmation payloads. Now a missing `ENV` runs as prod (secret checks on, no dev routes); `.env` / `.env.example` set `ENV=dev` for local work. `/dev/chat` additionally refuses non-loopback clients.

## 2026-11-29 — Only the consent button records consent
- Alternatives: also accept a typed "yes"/"no" after the prompt (first version).
- Reason: code review. A typed "yes" may answer the agent's own question; recording consent from it is not informed consent under DPDP. A `CONSENT:` tap while a booking confirmation is open records consent and keeps waiting for Confirm/Change.

## 2026-11-29 — Crashed turns are repaired at the next `ingest`
- Reason: code review. A run that dies mid-graph (send failure, recursion limit, restart) leaves an AIMessage tool call with no ToolMessage, which providers reject on every later call. `ingest` answers dangling calls with an "interrupted" ToolMessage, expires any half-made pending action and releases its hold. `confirm` also releases the hold itself if sending the buttons fails. The runner replies with an apology on any unexpected failure; the recursion limit is derived from `MAX_AGENT_STEPS` (4×steps+15) so the step cap, not the limit, normally ends a runaway turn. The thread lock has a heartbeat.

## 2026-11-29 — Acting-for resets on a new conversation and is re-authorized every turn
- Reason: security review. A dependant chosen last week should not silently stay selected; a guardian whose link was removed must not get the dependant's profile in the prompt.

## 2026-11-29 — Dependant creation is audited and capped at 10 per guardian
- Alternatives: make `select_family_member` a confirmed write.
- Reason: security review flagged unconfirmed PII rows. PRD 5 lists it as a read tool; an audit row and a cap bound the risk without adding a confirmation step to every family booking.

## 2026-11-29 — Memory reads are consent-gated too
- Reason: PRD 6.5 gates writes; reading back a profile for a patient who said No (or was never asked) would still personalise from data they did not agree to keep. `list_preferences`, `prompt_profile`, `ranking_profile`, notes and the conversation-end job all return nothing without consent. A dependant without WhatsApp follows any guardian's consent.

## 2026-11-29 — Preference keys are a closed set with value normalization
- Reason: PRD 6.1 lists the keys. Anything else is rejected, the key decides the category, scope is only `{"specialty": <canonical>}`, doctor/hospital ids must exist (the name is stored for display), and a conservative keyword screen refuses clinical content (diagnoses, medicines, doses, lab values, named conditions) on every write path, including notes.

## 2026-11-29 — History rows on change, not on pure reinforcement
- Alternatives: a history row for every merge.
- Reason: PRD 6.3 says "every change writes history". Re-deriving the same inferred value (every booking re-runs inference) only bumps confidence and evidence; inserts, explicit overwrites, replacements and forgets write history and an audit row.

## 2026-11-29 — Decay is computed at read time from `last_confirmed_at`
- Reason: PRD 6.3 decay (×0.8 per month after 180 days unreinforced) needs no batch job if reads apply it; merges use the decayed confidence as the base. Notes decay the same way from `last_used_at`.

## 2026-11-29 — Extractor: explicit only with a verbatim quote; writes only the WhatsApp user's own profile
- Reason: the small model's "explicit" flag is a claim. An item is stored EXPLICIT (1.0) only if its quote appears in something the patient wrote (from `message_log`); otherwise it is an INFERRED 0.6. Unknown keys, clinical values and unparseable replies are dropped. Dependants get memory through the in-turn tool and their own appointment history, not transcript extraction.

## 2026-11-29 — `forget_my_data` scopes and what "everything" removes
- Reason: PRD gives the three scopes. `preference:<id>` (must belong to the patient or a dependant they manage) writes a history row (old → null); `all_preferences` writes one history row; `everything` deletes preferences, notes (with embeddings) and preference history, leaving one audit row with counts. Appointments are not memory and stay.

## 2026-11-29 — `conversation.ended` is debounced by the runner
- Alternatives: in `post_turn` (PRD 4.1).
- Reason: code review. `post_turn` does not run when a turn ends at an interrupt, in `ingest` or in `safety`. After every turn the runner upserts one `scheduled_jobs` row per thread (`dedupe_key=conv_end:{thread_id}`) at now + `CONVERSATION_IDLE_S`; the scheduler (phase 5) turns it into the event via `app.memory.jobs.emit_conversation_ended`.

## 2026-11-29 — Inference rule details the PRD leaves open
- Time window and branch rules need at least 3 bookings; follow-up cycle needs at least 3 gaps of ≥7 days within ±15% of the median; "visits" are CONFIRMED or COMPLETED appointments; avoided-doctor counts DECLINED waitlist offers (phase 6 produces them) and needs bookings with another doctor of that specialty. Embeddings default to an offline hashing embedder when no `EMBEDDING_MODEL`/key is set (demo only; it matches close paraphrases, not meaning).

## 2026-11-29 — Phone numbers in `message_log` and checkpoints: erasure lands in phase 9
- Open. Security review: `message_log.phone` is plaintext and LangGraph checkpoints (keyed by `channel:phone` thread ids) hold transcripts and the summary. The phase 9 erasure job must delete checkpoints by thread id and `message_log` rows by phone, and a 180-day retention sweep must cover both. This joins the still-open PII-at-rest decision (phone blind index + encrypted columns).

## 2026-11-29 — Inference counts each booking once
- Alternatives: re-run the rules over the last 10 visits on every appointment event (first version).
- Reason: code review. Re-deriving on every event inflated confidence (three bookings ended at ~0.95, not the PRD's 0.8/0.7), kept resetting `last_confirmed_at` so decay never started, and pushed a 0.3 avoided-doctor to 0.95 through unrelated bookings. Now only `appointment.booked` triggers inference (a reschedule emits it for the new appointment); rules run over the history as of the triggering booking; a preference is written or reinforced only if that booking is in the rule's evidence; avoided-doctor (evidence = declined offers) is insert-only and scoped to the declined doctor's specialty. Inference reads through `AppointmentService.booking_history` and `app.waitlist.queries`, not other modules' tables.

## 2026-11-29 — Forget erases history values and blocks re-learning
- Supersedes the earlier forget entry. Security + code review: history rows kept forgotten values, and the pending `conversation.ended` job re-extracted them from the transcript. Forget now deletes the affected history rows and leaves one value-free marker plus the audit row; cancels pending extraction jobs; and the extractor ignores messages sent before the patient's last forget (from the audit trail).

## 2026-11-29 — Withdrawing consent erases memory
- Reason: security review (DPDP: processing stops and data is erased on withdrawal). Tapping No after Yes runs `forget('everything')` for the patient and dependants whose memory followed their consent, audited as `memory.consent_withdrawn`. A dependant without WhatsApp needs every guardian's Yes.

## 2026-11-29 — Extraction skips conversations about family members
- Reason: security review. Transcript extraction writes the WhatsApp user's own profile, so a conversation in which a dependant was selected (`conversation_about_others`, set by `select_family_member`, reset per conversation) is not extracted at all. Explicit items need a quote of at least 3 words found verbatim in the patient's messages and never replace an existing EXPLICIT value.

## 2026-11-29 — Memory text is screened for clinical and instruction-like content and delimited in the prompt
- Reason: security review. The clinical screen adds Indian colloquial terms ("sugar patient", "BP", dialysis, Dolo, शुगर, doses with units); `ongoing_treatment` is an allowlist (physiotherapy, dressing, vaccination…); branch/hospital names are exempt (location, not clinical). Text that reads like an instruction ("ignore previous instructions", "assistant must…", URLs) is refused for notes and values. Preferences, notes, upcoming appointments and the summary sit inside a `<patient_data>` block the prompt declares to be data, never instructions.

## 2026-11-29 — Phone in job/outbox payloads accepted for now
- Reason: security review flagged the phone in `scheduled_jobs` and outbox payloads. The PRD's `thread_id` is `channel_id:phone`, so the phone travels with the thread id anyway; the phase 9 erasure and retention jobs must cover `scheduled_jobs`, `outbox` and checkpoints together with `message_log`.

## 2026-11-29 — LLM: DeepSeek V4.1 Flash via OpenRouter, reasoning off
- Alternatives: Claude Sonnet/Haiku (the earlier `.env.example` defaults), reasoning on.
- Reason: user decision on cost; booking is simple tool calling. `deepseek/deepseek-v4.1-flash-1017` for both `LLM_MODEL` and `LLM_SMALL_MODEL`. Smoke-tested live through `make_chat_model`: correct tool choice and arguments (search_doctors → get_available_slots with tomorrow's date and "evening"), ~1–2 s per call; the extraction prompt parsed 12/12 times. Reasoning is sent as disabled (`LLM_REASONING=false`): with it on, OpenRouter expects `reasoning_details` to be passed back on every tool turn, which LangChain does not do. The extractor requests JSON mode. Embeddings: `openai/text-embedding-3-small` via OpenRouter (1536 dims) works with the same key.

## 2026-11-29 — Inbound queue: Redis Stream (user decision)
- Alternatives: Kafka, Postgres queue.
- Reason: user decision; Redis is already in the stack. Behind an `InboundQueue` interface (phase 7).

## 2026-11-29 — WhatsApp provider: Twilio (user decision)
- Alternatives: Meta WhatsApp Cloud API (PRD 9).
- Reason: user already has Twilio set up. Same `WhatsAppClient` protocol and `InboundMessage` shape; Twilio specifics (form-encoded webhook, `X-Twilio-Signature` HMAC-SHA1 over URL + sorted params, `ButtonPayload` for taps, quick-reply buttons via Content templates whose button ids accept variables, approved Content templates for proactive messages) live in phase 7. Caveat: the Twilio Sandbox cannot send custom templates for business-initiated messages, so reminders, waitlist offers and follow-ups need a registered WhatsApp sender.

## 2026-11-29 — Demo seed: open every day, slots from today, top-up on re-run
- Alternatives: closed on Sundays, slots only when the hospitals are first created (phase 1).
- Reason: user request. A demo seeded on a Sunday (or a day later) had no slots "today". Demo hospitals are now open 7 days; slots start today and skip times within the 15-minute booking lead; every doctor has both sessions except the evening-only dermatologist. Re-running `scripts/seed.py` on an existing database adds the missing 14-day window without touching existing (or booked) slots, and clears the Redis slot cache. `get_available_slots` without `date_to` now searches 7 days and returns the range it searched, so the agent cannot claim a wider search than it ran.
