# PRD: WhatsApp Hospital Appointment Agent (LangGraph)

Nov 29, 2026 · @AK

## 1. Overview

Build a multi-hospital WhatsApp assistant that lets patients book, cancel and reschedule appointments in natural language, remembers their preferences over time, and automatically offers earlier slots from a waitlist when cancellations happen. The agent is built with **LangGraph** using a **ReAct loop** (reason → pick tool → observe → repeat) with human-in-the-loop confirmation before any write.

**Problem.** Patients book by phone calls and hospital portals: long hold times, no memory of who they usually see, and freed slots from cancellations go unused because nobody waiting for an earlier slot hears about them.

**Goals (v1)**

1. Book, cancel, reschedule and list appointments across many hospitals over WhatsApp.
2. Personalize every interaction from a long-term memory: preferred doctor, hospital/branch, treatment, timing, language, family members.
3. Waitlist: patients with a booking can ask for an earlier slot and get a time-boxed WhatsApp offer when one frees up.
4. Reminders and confirmations through approved WhatsApp templates.
5. Answer hospital FAQs (timings, departments, insurance) from hospital documents via RAG.

**Success metrics**

| Metric | Target |
| --- | --- |
| Booking completed without human handoff | ≥ 85% of booking conversations |
| Median bot reply latency (p50 / p95) | < 3 s / < 8 s |
| Double bookings | 0 (enforced by lock + DB constraint) |
| Freed slots re-filled from waitlist | ≥ 60% within 30 min |
| Bookings using a remembered preference | ≥ 50% for returning patients |

**Non-goals (v1)**

- Medical advice, triage or diagnosis (bot refuses and routes emergencies to the hospital's emergency number).
- Payments and billing.
- Storing clinical records (diagnoses, prescriptions, reports); these stay in the hospital EMR.
- Voice notes and image understanding (text and interactive buttons only).

## 2. Users and functional requirements

**Personas**

- **Patient**: messages the hospital's WhatsApp number; may book for themselves or family members.
- **Hospital admin**: onboards the hospital, configures its integration adapter, uploads FAQ documents, sees handoff tickets.
- **Helpdesk agent**: receives escalated conversations.

**Functional requirements**

| ID | Requirement | Acceptance criteria |
| --- | --- | --- |
| FR-1 | Identify patient by WhatsApp phone; create on first contact; ask consent to remember preferences | New phone → patient row + consent prompt; no long-term memory written without consent |
| FR-2 | Search doctors by hospital, specialty, name, gender, language | Returns ≤ 5 doctors ranked by profile preferences |
| FR-3 | Show available slots for a doctor and date range | Top 3 slots ranked by preferences; served from slot cache in < 300 ms |
| FR-4 | Book an appointment | Slot held with Redis lock → user confirms via button → booked in hospital system → DB row → `appointment.booked` event |
| FR-5 | Cancel an appointment | Ownership checked → user confirms → hospital cancel → `slot.freed` event |
| FR-6 | Reschedule | New slot booked before old slot cancelled; never leaves the patient with no appointment |
| FR-7 | List my upcoming appointments | Includes dependants' appointments, labelled by person |
| FR-8 | Book for a family member | "for my mother" resolves to linked dependant; uses that person's preferences |
| FR-9 | Join waitlist for an earlier slot | Entry with doctor + acceptable window; confirmation message |
| FR-10 | Waitlist offer | On `slot.freed`, first matching entry gets an Accept/Decline template; slot held 10 min; accept = reschedule; decline/expiry = next candidate |
| FR-11 | Reminders | Template messages 24 h and 2 h before; cancelled on cancel/reschedule |
| FR-12 | Remember preferences | Explicit statements saved immediately; behaviour-inferred preferences saved with confidence; used in prompt + ranking |
| FR-13 | View / forget memory | "What do you remember about me?" lists prefs; "forget X" / "delete my data" removes and audits |
| FR-14 | FAQ answers | Grounded in that hospital's documents only; says "I don't know" when retrieval is empty |
| FR-15 | Human handoff | On request, low confidence, 3 failed turns, or emergency keywords → ticket + message to user |
| FR-16 | Multi-language | Reply in the patient's language (English, Hindi minimum) |
| FR-17 | Proactive follow-up | If `follow_up_cycle` is due and patient opted in, send a follow-up suggestion template |

## 3. Architecture and tech stack

The system is a **modular monolith** (one repo, one deployable `api` + separate worker processes) in four layers. The LLM never touches the database or hospital systems directly: it only reasons and calls tools; all business rules live in deterministic services.

&#91;embedded content: system architecture · 4 layers\]

Messages flow top-down into the agent; the waitlist engine also calls back into the Appointment service to reschedule an accepted offer, and the notification service sends through the WhatsApp Cloud API.

**Layers**

1. **Channel**: WhatsApp Cloud API → Webhook (verify signature, dedupe, ack 200) → Kafka `inbound-messages` (key = phone). Outbound WhatsApp client used by all components.
2. **Agent**: LangGraph ReAct agent (consumer of `inbound-messages`) with memory, RAG and tools; Postgres checkpointer per conversation thread.
3. **Domain**: Appointment service (single writer of appointments, Redis slot locks), Waitlist service, Notification service + scheduler, Memory service. Domain events on Kafka.
4. **Integration**: Hospital adapters (Adapter pattern) + slot cache + sync worker → hospital HIS/EMR (source of truth).

**Tech stack**

| Concern | Choice |
| --- | --- |
| Language / API | Python 3.12, FastAPI, Pydantic v2 |
| Agent | LangGraph (`StateGraph`), LangChain core for tool + model interfaces |
| LLM | Tool-calling chat model behind a provider-agnostic interface (`LLM_PROVIDER`, `LLM_MODEL` env vars); small fast model for memory extraction |
| Embeddings | Configurable embedding model, 1536-dim default |
| Database | PostgreSQL 16 + pgvector (relational + vectors in one DB) |
| ORM / migrations | SQLAlchemy 2.0 (async) + Alembic |
| Cache / locks / queues | Redis 7 |
| Event bus | Kafka (aiokafka); Redpanda in local docker-compose |
| LangGraph persistence | `langgraph-checkpoint-postgres` (`AsyncPostgresSaver`) |
| Scheduling | `scheduled_jobs` table + polling worker (`FOR UPDATE SKIP LOCKED`) |
| Observability | structlog JSON logs, OpenTelemetry traces, LangSmith (optional) for agent traces, Prometheus metrics |
| Testing | pytest, pytest-asyncio, testcontainers, fake LLM for deterministic agent tests |
| Local dev | docker-compose (postgres, redis, redpanda), ngrok for WhatsApp webhook |

## 4. LangGraph agent design

The agent is one LangGraph `StateGraph` per conversation thread, checkpointed in Postgres. It runs a ReAct loop: the LLM reasons, picks a tool, observes the result, and repeats until it can reply. Read-only tools run directly; any write (book, cancel, reschedule, join waitlist, forget data) pauses the graph with `interrupt()` and only runs after the patient taps **Confirm** in WhatsApp.

&#91;embedded content: LangGraph agent graph · 11 nodes\]

Read calls loop between `agent` and `tools`; a write call goes to `confirm`, pauses on `interrupt()` and resumes on the patient's next WhatsApp reply.

### 4.1 Threads and checkpointing

- `thread_id = f"{channel_id}:{phone}"` (`channel_id` = WhatsApp `phone_number_id`, so one patient talking to two hospital numbers has two threads).
- Checkpointer: `AsyncPostgresSaver`. Every inbound message invokes the graph with `config={"configurable": {"thread_id": ...}}`.
- If the thread is paused on an `interrupt`, the next inbound message resumes it with `Command(resume=<inbound payload>)` instead of starting a new turn.
- Inactivity > 30 min = conversation ended: the `post_turn` node schedules a `conversation.ended` event (debounced job) for memory extraction.

### 4.2 State

```python
class AgentState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    patient_id: str  # the WhatsApp user
    acting_for_id: str | None  # dependant being booked for ("my mother")
    hospital_id: str | None  # fixed by channel, or chosen in conversation
    profile: dict  # personalization profile, conf >= 0.6
    memories: list[str]  # top-k semantic notes for this message
    upcoming: list[dict]  # patient's upcoming appointments
    summary: str  # rolling summary of older turns
    steps: int  # ReAct iterations this turn (cap 6)
    handoff: bool
    pending_action_id: str | None  # write awaiting confirmation
    pending_reply: dict | None  # resume payload from interrupt()
```

### 4.3 Nodes

| Node | Responsibility |
| --- | --- |
| `ingest` | Normalize inbound (text / button payload), resolve patient by phone, consent check on first contact, reset `steps` |
| `safety` | Emergency keywords (chest pain, bleeding, unconscious, suicide…) → send emergency number + `handoff=True` → END. Medical-advice requests → polite refusal guidance added to context |
| `load_context` | Load profile (Memory service), top-5 semantic memories by similarity to the message, upcoming appointments, hospital info |
| `agent` | LLM with tools bound; system prompt (4.5) + summary + last 20 messages; returns an AIMessage with or without tool calls |
| `route_tools` (edge) | No tool calls → `respond`. Only read or no-confirm tools → `tools`. Any write tool → `confirm` |
| `tools` | LangGraph `ToolNode` for read tools; results appended as ToolMessages → back to `agent` |
| `confirm` | For the write call: hold the slot if booking, send a WhatsApp interactive message (summary + Confirm / Change buttons), then `interrupt()` |
| `execute_write` | On resume: payload `CONFIRM:<action_id>` → run the write tool, append ToolMessage with result. Anything else → release hold, append ToolMessage "not confirmed; user said: …" → `agent` |
| `respond` | Send final AIMessage text via WhatsApp client (split > 4096 chars; use list/buttons when the AI returns structured options) |
| `post_turn` | Trim messages > 30 into `summary`, debounce `conversation.ended`, record metrics |

Guards: `steps` > 6 or `recursion_limit` (25) hit → apologise + `handoff_to_human`. Tool exceptions become ToolMessages with a short error so the LLM can recover (`handle_tool_errors=True`).

### 4.4 Graph wiring

```python
g = StateGraph(AgentState)
g.add_node("ingest", ingest)
g.add_node("safety", safety)
g.add_node("load_context", load_context)
g.add_node("agent", agent)
g.add_node("tools", ToolNode(READ_TOOLS, handle_tool_errors=True))
g.add_node("confirm", confirm)  # calls interrupt()
g.add_node("execute_write", execute_write)
g.add_node("respond", respond)
g.add_node("post_turn", post_turn)

g.add_edge(START, "ingest")
g.add_edge("ingest", "safety")
g.add_conditional_edges("safety", lambda s: END if s["handoff"] else "load_context")
g.add_edge("load_context", "agent")
g.add_conditional_edges(
    "agent", route_tools, {"tools": "tools", "confirm": "confirm", "respond": "respond"}
)
g.add_edge("tools", "agent")
g.add_edge("confirm", "execute_write")  # runs after resume
g.add_edge("execute_write", "agent")
g.add_edge("respond", "post_turn")
g.add_edge("post_turn", END)

graph = g.compile(checkpointer=AsyncPostgresSaver(pool))
```

Confirm node sketch:

```python
async def confirm(state: AgentState):
    call = first_write_call(state["messages"][-1])
    action = await actions.create_pending(call, state)  # stores args, holds slot -> lock_token
    await wa.send_buttons(
        phone,
        action.summary_text,
        [(f"CONFIRM:{action.id}", "Confirm"), (f"CHANGE:{action.id}", "Change")],
    )
    reply = interrupt({"action_id": action.id})  # graph pauses here
    return {"pending_reply": reply, "pending_action_id": action.id}
```

If the AIMessage holds several tool calls, read calls run first; only one write is confirmed per turn (others get a ToolMessage asking the model to propose them one at a time).

### 4.5 System prompt (template)

```text
You are the appointment assistant for {hospital_name_or_network} on WhatsApp.
Today is {date} ({timezone}). Reply in {language}. Be brief: max 3 short sentences or a numbered list.

Patient: {name}. Acting for: {acting_for_name_or_self}.
Known preferences (use them as defaults, mention when you use one):
{profile_bullets}
Relevant notes: {memory_bullets}
Upcoming appointments: {upcoming_list}
Earlier conversation summary: {summary}

Rules:
- Use tools for every fact about doctors, slots and appointments. Never invent times or doctors.
- Offer at most 3 slots, best match first.
- To book/cancel/reschedule/join waitlist, call the tool; the system will ask the patient to confirm.
- When the patient states a lasting preference, call update_preference.
- No medical advice or diagnosis. Emergencies: tell them to call {emergency_number}.
- If unsure what they want after 2 tries, call handoff_to_human.
```

## 5. Tool specifications

Tools are thin async wrappers over domain services, defined with `@tool` and Pydantic arg schemas. Every tool receives the trusted `patient_id` / `acting_for_id` / `hospital_id` from graph state via `InjectedState`, never from LLM arguments, and enforces ownership server-side.

**Read tools** (run directly in `ToolNode`)

| Tool | Args (LLM-supplied) | Returns |
| --- | --- | --- |
| `search_doctors` | `specialty?`, `name?`, `gender?`, `language?`, `hospital_id?` | ≤ 5 doctors `{doctor_id, name, specialty, hospital, branch, languages}` ranked by profile |
| `get_available_slots` | `doctor_id`, `date_from`, `date_to`, `time_of_day?` (morning/afternoon/evening) | Top 3 ranked slots `{slot_id, doctor, start, end, branch}` + `more_available: int` |
| `list_my_appointments` | `include_family?` | Upcoming appointments with `appointment_id`, person, doctor, start, status |
| `list_hospitals` | `city?`, `specialty?` | Hospitals/branches on the network (multi-hospital channel only) |
| `answer_faq` | `question` | Answer + source titles from RAG over the current hospital's docs |
| `get_my_preferences` | – | Current profile entries with source and confidence |
| `select_family_member` | `relation_or_name` | Sets `acting_for_id`; creates dependant (name, relation, DOB asked) if new |

**Write tools** (always routed through `confirm` → `interrupt`)

| Tool | Args | Effect after confirmation |
| --- | --- | --- |
| `book_appointment` | `slot_id`, `reason?` | Appointment service `book` with the held lock token |
| `cancel_appointment` | `appointment_id`, `reason?` | Appointment service `cancel` → emits `slot.freed` |
| `reschedule_appointment` | `appointment_id`, `new_slot_id` | Book new, then cancel old |
| `join_waitlist` | `appointment_id`, `earliest_date?`, `latest_time_window?` | Waitlist entry created |
| `leave_waitlist` | `waitlist_entry_id` | Entry cancelled |
| `forget_my_data` | `scope` (`preference:<id>` / `all_preferences` / `everything`) | Memory deletion + audit |

**No-confirm writes** (low risk, reversible)

| Tool | Args | Effect |
| --- | --- | --- |
| `update_preference` | `category`, `key`, `value`, `scope?` | Explicit preference saved, confidence 1.0 |
| `handoff_to_human` | `reason` | Ticket created, `handoff=True`, user told a person will reply |

**Conventions**

- Tool names, descriptions and arg docstrings are written for the LLM: each says when to use it and when not to.
- Return compact JSON strings (no internal ids the user does not need except the ones later tools need).
- Errors: raise `ToolError(user_safe_message)`; e.g. `SlotUnavailable` returns "That slot was just taken" plus 3 alternatives.
- Registry: `tools/registry.py` exports `READ_TOOLS`, `WRITE_TOOLS`, `SAFE_WRITE_TOOLS`; `route_tools` uses these sets.

## 6. Memory and personalization

Memory has four tiers. Only the personalization profile and semantic notes are long-term memory owned by the Memory service; the other two come from the checkpointer and appointment history.

| Tier | Store | Content | Lifetime |
| --- | --- | --- | --- |
| Working memory | LangGraph state (Postgres checkpointer) | Messages of the current thread + rolling `summary` | Thread; trimmed at 30 messages |
| Personalization profile | Postgres `patient_preferences` | Structured, scoped, confidence-scored preferences | Permanent until changed/forgotten |
| Episodic history | Postgres `appointments` | Past visits, doctors, specialties, no-shows | Permanent |
| Semantic notes | pgvector `memory_notes` | Free-text facts ("anxious about blood tests", "uses wheelchair") | Permanent; decays if unused |

### 6.1 Personalization profile keys

| Category | Keys | Example value |
| --- | --- | --- |
| doctor | `preferred_doctor`, `avoided_doctor`, `doctor_gender`, `doctor_language` | `{"doctor_id":"d_42"}` scoped to `{"specialty":"cardiology"}` |
| hospital | `preferred_hospital`, `preferred_branch`, `max_travel_km` | `{"hospital_id":"h_1","branch":"Bandra"}` |
| treatment | `ongoing_treatment`, `specialties_visited`, `follow_up_cycle_days`, `consultation_mode` | `{"name":"physiotherapy","sessions_left":6}` |
| timing | `preferred_days`, `preferred_time_window`, `avoid_times` | `{"start":"17:00","end":"20:00"}` |
| communication | `language`, `reminder_lead_hours`, `waitlist_auto_offers` | `"hi"`, `[24, 2]`, `true` |
| practical | `insurance_provider`, `payment_mode`, `accessibility_needs` | `"Star Health"` |

Treatment preferences are stored, clinical data is not: no diagnoses, prescriptions or lab values. Dependants have their own `patient_id` and their own profile.

### 6.2 Write paths

1. **Explicit** (in-turn): LLM calls `update_preference` when the patient states a lasting preference. `source=EXPLICIT`, `confidence=1.0`. Bot acknowledges it.
2. **LLM extraction** (async): worker consumes `conversation.ended`, sends transcript + current profile to a small model with a JSON schema: `[{category, key, value, scope, explicit, quote}]`. Instructions: lasting preferences only, ignore one-off requests, no clinical facts. Free-text facts go to `memory_notes` with an embedding.
3. **Behaviour inference** (async): worker consumes `appointment-events` and runs rules over the last 10 appointments:
   - same doctor in ≥ 3 of last 4 visits for a specialty → `preferred_doctor` scoped, conf 0.8
   - ≥ 70% of bookings in one time window → `preferred_time_window`, conf 0.7
   - same branch every time → `preferred_branch`, conf 0.7
   - visits \~N days apart (± 15%) 3+ times → `follow_up_cycle_days = N`, conf 0.6
   - declined a doctor's offered slot twice while choosing others → `avoided_doctor`, conf 0.3

### 6.3 Merge rules

- New EXPLICIT → overwrite, conf 1.0, write history row.
- New INFERRED with same value → `evidence_count += 1`, `conf = min(0.95, conf + 0.1)`.
- New INFERRED conflicting → replace only if existing is INFERRED and new conf is higher. Inference never overrides EXPLICIT.
- Not reinforced for 180 days → conf × 0.8 per month; below 0.3 ignored by reads.
- Every change writes `patient_preference_history` (old, new, reason, conversation\_id).

### 6.4 Read paths

- **Prompt**: `load_context` fetches profile entries with conf ≥ 0.6 (scoped to the current specialty when known) and top-5 `memory_notes` by cosine similarity to the inbound message (threshold 0.75).
- **Ranking** (deterministic, in the Appointment service, not the LLM):

```python
def score_slot(slot, p) -> float:
    s = 5 * p.w("preferred_doctor", slot.doctor_id)
    s -= 10 * p.w("avoided_doctor", slot.doctor_id)
    s += 3 * p.w("preferred_branch", slot.branch)
    s += 2 * p.in_window("preferred_time_window", slot.start)
    s += 1 * p.w("doctor_gender", slot.doctor_gender)
    s += 1 * p.w("doctor_language", slot.doctor_languages)
    s -= 0.1 * days_from_now(slot.start)  # sooner is better
    return s  # p.w = match(0/1) * confidence
```

- **Waitlist matching** skips candidates whose profile avoids that doctor or whose window excludes the slot.
- **Follow-ups**: daily job finds patients whose `follow_up_cycle_days` is due within 7 days, opted in, no upcoming appointment → follow-up template.

### 6.5 Consent and control

- First contact: "Can I remember your preferences to make booking faster? \[Yes\] \[No\]". `No` → `patients.memory_consent=false`; all long-term writes are skipped.
- "What do you remember about me?" → `get_my_preferences`. "Forget …" → `forget_my_data`. All reads/writes audited.

## 7. Domain services

Each service is a Python module with a service class, a repository and (where needed) a Kafka consumer. Modules talk through service interfaces in-process and through Kafka events across processes.

### 7.1 Appointment service (single writer of appointments)

**Slot hold (Redis lock)**

- `hold(slot) → lock_token`: `SET lock:slot:{doctor_id}:{start_iso} {token} NX EX {ttl}`; ttl 120 s for chat booking, 600 s for waitlist offers. Fails → `SlotUnavailable`.
- `release(slot, token)`: Lua compare-and-delete (only the owner releases).

**Book**

1. Verify lock token.
2. `adapter.book(slot, patient)` → `external_ref` (timeout 8 s, 2 retries with idempotency key = `action_id`).
3. DB transaction: insert appointment `CONFIRMED`; partial unique index on `(doctor_id, slot_start) WHERE status IN ('HELD','CONFIRMED')`.
4. Release lock, invalidate slot cache key, publish `appointment.booked` (transactional outbox, 7.6).

**Cancel**: ownership check → `adapter.cancel` → status `CANCELLED` → publish `appointment.cancelled` and `slot.freed`.

**Reschedule**: hold + book new slot first → cancel old (status `RESCHEDULED`, `rescheduled_to` = new id) → publish `appointment.rescheduled` + `slot.freed` (old). If the cancel of the old one fails, retry via outbox job; never cancel old before new is confirmed.

**States**: `HELD → CONFIRMED → COMPLETED | CANCELLED | RESCHEDULED | NO_SHOW`.

**Idempotency**: every write takes `action_id` (from the confirm step); repeated calls with the same `action_id` return the first result.

### 7.2 Waitlist service

- **Join**: insert `waitlist_entries` (patient, current appointment, doctor or specialty, earliest date, time window), `ZADD waitlist:{doctor_id} {joined_at_epoch} {entry_id}`.
- **On `slot.freed`** (consumer, key = doctor\_id so one doctor's events are serial):
  1. Candidates = entries for that doctor, status ACTIVE, slot within window, slot earlier than their current appointment, profile not avoiding doctor; order by joined\_at.
  2. Take first; `hold(slot, ttl=600)`; insert `waitlist_offers` (PENDING, expires\_at).
  3. Send template `waitlist_offer` with buttons `OFFER_ACCEPT:<offer_id>` / `OFFER_DECLINE:<offer_id>`.
  4. Schedule job `offer.expire` at expires\_at.
- **Button reply** arrives through the webhook. The `ingest` node recognises `OFFER_*` payloads and calls the Waitlist service directly (no LLM). Accept → `reschedule(current_appt, slot, lock_token)` → entry FULFILLED → confirmation. The old slot's `slot.freed` naturally triggers the next chain.
- **Decline / expire** → offer DECLINED/EXPIRED, release hold, offer to next candidate; none left → slot back to general pool (cache refresh).
- Entries auto-expire when their current appointment passes or is cancelled.

### 7.3 Notification service and scheduler

- Consumes `appointment-events` and `waitlist-events`.
- `booked` → confirmation template + `scheduled_jobs` rows for reminders at `start - 24h` and `start - 2h` (skip ones already in the past).
- `cancelled` / `rescheduled` → cancel pending reminder jobs for that appointment; send notice.
- Scheduler worker: every 30 s `SELECT … WHERE status='PENDING' AND run_at <= now() ORDER BY run_at LIMIT 100 FOR UPDATE SKIP LOCKED`, execute, mark DONE/FAILED with retry (max 5, exponential backoff).
- All proactive messages use approved templates; free text only within 24 h of the user's last message (`patients.last_inbound_at`).

**Templates (to register in Meta)**: `appointment_confirmed`, `appointment_reminder`, `appointment_cancelled`, `waitlist_offer`, `waitlist_offer_expired`, `follow_up_due`, `consent_request`.

### 7.4 Hospital integration (adapters + slot cache)

```python
class HospitalAdapter(Protocol):
    async def list_doctors(self) -> list[DoctorDTO]: ...
    async def get_slots(self, doctor_ext_id: str, start: date, end: date) -> list[SlotDTO]: ...
    async def book(
        self, slot: SlotDTO, patient: PatientDTO, idem_key: str
    ) -> str: ...  # external_ref
    async def cancel(self, external_ref: str, idem_key: str) -> None: ...
```

- Implementations: `MockAdapter` (in-DB fake schedule, used for dev and tests, required for v1), `FhirAdapter` (FHIR R4 `Schedule`/`Slot`/`Appointment`), `GenericRestAdapter` (configurable endpoints + field mapping).
- `AdapterRegistry.get(hospital_id)` builds from `hospitals.adapter_type` + decrypted `adapter_config`.
- Each adapter wrapped with timeout, retry (tenacity) and a circuit breaker (open after 5 failures / 60 s).
- **Sync worker**: every 5 min per hospital, fetch slots for the next 14 days per doctor, write `slots:{doctor_id}:{date}` as a JSON list (TTL 10 min). Doctor list synced nightly into `doctors`.
- Reads use the cache; on cache miss call the adapter and fill. Writes always go through the adapter.

### 7.5 RAG / FAQ service

- Admin uploads PDF/MD/HTML per hospital → chunk (800 tokens, 100 overlap) → embed → `doc_chunks` with `hospital_id`.
- Query: embed → top-5 with `WHERE hospital_id = :h` → small model answers from chunks only, cites titles; empty/low-score retrieval → "I don't have that information" + offer handoff.

### 7.6 Events and outbox

- Services write domain events to an `outbox` table in the same DB transaction as the state change; an outbox relay publishes to Kafka and marks sent. Guarantees no lost events.
- Event envelope: `{event_id, type, occurred_at, hospital_id, payload, version}`. Consumers are idempotent by `event_id` (`processed_events` table).

## 8. Data model

All ids are UUIDv7; all timestamps `timestamptz` in UTC, converted with `hospitals.timezone` for display.

### 8.1 Postgres

```sql
CREATE TABLE hospitals (
  id uuid PRIMARY KEY, name text NOT NULL, city text, timezone text NOT NULL DEFAULT 'Asia/Kolkata',
  adapter_type text NOT NULL,            -- mock | fhir | rest
  adapter_config bytea,                  -- encrypted JSON (Fernet / KMS)
  emergency_number text, created_at timestamptz DEFAULT now()
);
CREATE TABLE channels (                  -- WhatsApp numbers
  id text PRIMARY KEY,                   -- Meta phone_number_id
  hospital_id uuid REFERENCES hospitals, -- NULL = network number serving all hospitals
  display_number text
);
CREATE TABLE doctors (
  id uuid PRIMARY KEY, hospital_id uuid REFERENCES hospitals, external_id text NOT NULL,
  name text, specialty text, branch text, gender text, languages text[],
  active bool DEFAULT true, UNIQUE (hospital_id, external_id)
);
CREATE TABLE patients (
  id uuid PRIMARY KEY, phone text UNIQUE,  -- NULL for dependants without WhatsApp
  name text, dob date, gender text, preferred_language text DEFAULT 'en',
  memory_consent bool, last_inbound_at timestamptz, created_at timestamptz DEFAULT now()
);
CREATE TABLE patient_relations (
  guardian_id uuid REFERENCES patients, dependant_id uuid REFERENCES patients,
  relation text, PRIMARY KEY (guardian_id, dependant_id)
);
CREATE TABLE appointments (
  id uuid PRIMARY KEY, patient_id uuid REFERENCES patients, booked_by uuid REFERENCES patients,
  doctor_id uuid REFERENCES doctors, hospital_id uuid REFERENCES hospitals,
  slot_start timestamptz NOT NULL, slot_end timestamptz NOT NULL,
  status text NOT NULL,                  -- HELD|CONFIRMED|COMPLETED|CANCELLED|RESCHEDULED|NO_SHOW
  external_ref text, reason text, rescheduled_to uuid, action_id uuid UNIQUE,
  created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now()
);
CREATE UNIQUE INDEX uq_active_slot ON appointments (doctor_id, slot_start)
  WHERE status IN ('HELD','CONFIRMED');

CREATE TABLE patient_preferences (
  id uuid PRIMARY KEY, patient_id uuid REFERENCES patients ON DELETE CASCADE,
  category text NOT NULL, key text NOT NULL, value jsonb NOT NULL,
  scope jsonb NOT NULL DEFAULT '{}',
  source text NOT NULL,                  -- EXPLICIT | INFERRED
  confidence real NOT NULL, evidence_count int DEFAULT 1,
  last_confirmed_at timestamptz, created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now(),
  UNIQUE (patient_id, category, key, scope)
);
CREATE TABLE patient_preference_history (
  id uuid PRIMARY KEY, preference_id uuid, patient_id uuid, old_value jsonb, new_value jsonb,
  reason text, conversation_thread text, changed_at timestamptz DEFAULT now()
);
CREATE TABLE memory_notes (
  id uuid PRIMARY KEY, patient_id uuid REFERENCES patients ON DELETE CASCADE,
  text text NOT NULL, embedding vector(1536), confidence real, last_used_at timestamptz,
  created_at timestamptz DEFAULT now()
);
CREATE INDEX ON memory_notes USING hnsw (embedding vector_cosine_ops);

CREATE TABLE pending_actions (           -- writes awaiting confirmation
  id uuid PRIMARY KEY, thread_id text, patient_id uuid, tool_name text, args jsonb,
  lock_token text, status text,          -- PENDING|CONFIRMED|REJECTED|EXPIRED
  expires_at timestamptz, created_at timestamptz DEFAULT now()
);
CREATE TABLE waitlist_entries (
  id uuid PRIMARY KEY, patient_id uuid, appointment_id uuid REFERENCES appointments,
  doctor_id uuid, specialty text, earliest_date date, time_window jsonb,
  status text,                           -- ACTIVE|FULFILLED|CANCELLED|EXPIRED
  created_at timestamptz DEFAULT now()
);
CREATE TABLE waitlist_offers (
  id uuid PRIMARY KEY, entry_id uuid REFERENCES waitlist_entries, doctor_id uuid,
  slot_start timestamptz, lock_token text,
  status text,                           -- PENDING|ACCEPTED|DECLINED|EXPIRED
  expires_at timestamptz, created_at timestamptz DEFAULT now()
);
CREATE TABLE doc_chunks (
  id uuid PRIMARY KEY, hospital_id uuid, source_title text, content text,
  embedding vector(1536), created_at timestamptz DEFAULT now()
);
CREATE TABLE scheduled_jobs (
  id uuid PRIMARY KEY, type text, payload jsonb, run_at timestamptz,
  status text DEFAULT 'PENDING', attempts int DEFAULT 0, dedupe_key text UNIQUE
);
CREATE TABLE outbox (
  id uuid PRIMARY KEY, topic text, key text, payload jsonb, created_at timestamptz DEFAULT now(), sent_at timestamptz
);
CREATE TABLE message_log (
  id uuid PRIMARY KEY, wa_message_id text UNIQUE, channel_id text, phone text,
  direction text, type text, body jsonb, status text, created_at timestamptz DEFAULT now()
);
CREATE TABLE processed_events (event_id uuid PRIMARY KEY, consumer text, processed_at timestamptz DEFAULT now());
CREATE TABLE handoff_tickets (
  id uuid PRIMARY KEY, hospital_id uuid, patient_id uuid, thread_id text, reason text,
  status text DEFAULT 'OPEN', created_at timestamptz DEFAULT now()
);
CREATE TABLE audit_log (
  id uuid PRIMARY KEY, actor text, action text, entity text, entity_id text, payload jsonb, at timestamptz DEFAULT now()
);
```

LangGraph checkpoint tables are created by `AsyncPostgresSaver.setup()`.

### 8.2 Redis keys

| Key | Type | TTL | Purpose |
| --- | --- | --- | --- |
| `wa:seen:{message_id}` | string | 24 h | Webhook dedupe |
| `lock:slot:{doctor_id}:{start_iso}` | string (token) | 120 s / 600 s | Slot hold |
| `slots:{doctor_id}:{date}` | string (JSON) | 10 min | Slot cache |
| `waitlist:{doctor_id}` | sorted set | none | Entry order by joined\_at |
| `rl:{phone}` | counter | 60 s | Rate limit (20 msgs/min) |
| `thread:lock:{thread_id}` | string | 30 s | One graph run per thread at a time |

### 8.3 Kafka topics

| Topic | Key | Producers → consumers | Events |
| --- | --- | --- | --- |
| `inbound-messages` | phone | webhook → agent worker | `message.received` |
| `appointment-events` | doctor\_id | appointment outbox → waitlist, notification, memory-inference | `appointment.booked`, `appointment.cancelled`, `appointment.rescheduled`, `slot.freed` |
| `waitlist-events` | patient\_id | waitlist outbox → notification | `waitlist.joined`, `offer.created`, `offer.accepted`, `offer.expired` |
| `conversation-events` | patient\_id | agent → memory-extractor | `conversation.ended` |
| `*.dlq` | same | failed after 5 retries | for inspection / replay |

## 9. WhatsApp integration and HTTP APIs

### 9.1 Webhook

| Endpoint | Behaviour |
| --- | --- |
| `GET /webhooks/whatsapp` | Meta verification: if `hub.verify_token` matches `WA_VERIFY_TOKEN`, return `hub.challenge` |
| `POST /webhooks/whatsapp` | Verify `X-Hub-Signature-256` (HMAC-SHA256 of raw body with `WA_APP_SECRET`, constant-time compare) → 401 if bad. For each message: dedupe on `wa:seen:{id}`, rate-limit, normalize, produce to `inbound-messages`. Status callbacks (sent/delivered/read/failed) → update `message_log`. Always return 200 within 1 s |

Normalized inbound message:

```json
{"message_id": "wamid...", "channel_id": "1234567890", "phone": "+9198xxxxxxx",
 "type": "text|button|list_reply", "text": "book dr sharma tomorrow",
 "payload": "CONFIRM:7c1e...", "timestamp": "2026-11-29T10:21:00Z"}
```

### 9.2 Agent worker

- Kafka consumer on `inbound-messages`. Per message: acquire `thread:lock:{thread_id}`; if the thread has a pending interrupt, `graph.ainvoke(Command(resume=msg), config)`, else `graph.ainvoke({"messages": [HumanMessage(text)], ...}, config)`; release lock; commit offset.
- `OFFER_ACCEPT` / `OFFER_DECLINE` payloads bypass the LLM and go straight to the Waitlist service.
- Unsupported types (audio, image, location) → "I can only read text for now" reply.

### 9.3 Outbound WhatsApp client

`whatsapp/client.py` wraps Graph API `POST /{phone_number_id}/messages`:

- `send_text(channel, to, text)`: only if within 24 h of `last_inbound_at`, else raises `OutsideSessionWindow`.
- `send_buttons(channel, to, body, buttons[≤3])`, `send_list(channel, to, body, sections)` for slot pickers (≤ 10 rows).
- `send_template(channel, to, name, lang, params, buttons_payloads)`.
- Retries on 5xx/429 with backoff; logs every send to `message_log`.
- `FakeWhatsAppClient` records sends in memory for tests and a `/dev/chat` CLI.

### 9.4 Admin / internal API (FastAPI, JWT auth, hospital-scoped roles)

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/admin/hospitals` | Create hospital + adapter config |
| POST | `/admin/hospitals/{id}/sync` | Trigger doctor + slot sync |
| POST | `/admin/hospitals/{id}/documents` | Upload FAQ docs for RAG |
| GET | `/admin/hospitals/{id}/appointments` | List / filter appointments |
| GET | `/admin/handoffs` | Open handoff tickets |
| POST | `/admin/handoffs/{id}/reply` | Agent replies to patient (pauses bot for that thread 30 min) |
| GET | `/patients/{id}/profile` | Profile (admin/debug) |
| DELETE | `/patients/{id}/data` | Right-to-erasure |
| GET | `/healthz`, `/readyz`, `/metrics` | Ops |

### 9.5 Dev chat endpoint

`POST /dev/chat {phone, text|payload}` runs the same graph with `FakeWhatsAppClient` and returns what would have been sent. Enabled only when `ENV=dev`. A `python -m app.cli chat --phone +91...` REPL uses it.

## 10. Non-functional requirements

| Area | Requirement |
| --- | --- |
| Latency | Webhook ack < 1 s p99; bot reply p50 < 3 s, p95 < 8 s; slot search from cache < 300 ms |
| Throughput | 50 inbound msgs/s sustained, 200/s burst (Kafka buffers); horizontal scaling of agent workers by partition count (12 partitions to start) |
| Availability | 99.5% for booking path; one hospital's adapter failure must not affect others (per-adapter circuit breaker) |
| Consistency | Zero double bookings: Redis hold + partial unique index + hospital system confirmation |
| Delivery | At-least-once processing everywhere; idempotency via `wa:seen`, `action_id`, `processed_events`, `scheduled_jobs.dedupe_key` |
| Privacy / compliance | India DPDP Act 2023 (consent, purpose limitation, erasure); HIPAA-style controls if deployed elsewhere. No clinical data in memory. PII columns (name, dob, phone) encrypted at rest (pgcrypto or app-level); TLS everywhere |
| LLM data handling | Send only minimum context to the LLM: first name, preferences, slots. Never send other patients' data. Redact phone numbers in traces |
| Security | Webhook HMAC verification; admin JWT with hospital-scoped RBAC; secrets via env / secret manager; adapter credentials encrypted; tool calls authorise against graph-state identity, not LLM args |
| Prompt-injection defence | Tool results and FAQ chunks are wrapped as data; write tools always confirm with the human; the LLM can never set `patient_id` |
| Safety | Emergency keyword detection before the LLM; refusal of diagnosis/medication advice; handoff path always available ("talk to a human") |
| Observability | Structured logs with `thread_id`, `patient_id` (hashed), `trace_id`; OpenTelemetry spans per graph node and tool; metrics: bookings, cancels, waitlist fills, handoffs, LLM tokens/cost, tool error rate, latency per node |
| Cost | Main model only in `agent` node; small model for extraction, FAQ answering and summaries; cap 6 ReAct steps per turn |
| Audit | Every write tool, preference change and admin action in `audit_log`; retained 3 years |
| Data retention | Message logs and transcripts 180 days; appointments per hospital policy; erasure request completes within 7 days |

## 11. Project structure, configuration, local dev

### 11.1 Repository layout

```text
hospital-agent/
├── pyproject.toml            # uv / poetry; ruff, mypy, pytest config
├── docker-compose.yml        # postgres(pgvector), redis, redpanda, app, workers
├── alembic/                  # migrations
├── app/
│   ├── main.py               # FastAPI app factory
│   ├── config.py             # pydantic-settings
│   ├── db.py  redis.py  kafka.py
│   ├── channel/
│   │   ├── webhook.py        # GET/POST /webhooks/whatsapp
│   │   ├── normalize.py
│   │   └── whatsapp_client.py  fake_client.py
│   ├── agent/
│   │   ├── state.py          # AgentState
│   │   ├── graph.py          # StateGraph wiring + compile
│   │   ├── nodes/            # ingest, safety, load_context, agent, confirm, execute_write, respond, post_turn
│   │   ├── prompts.py
│   │   ├── llm.py            # model factory (provider-agnostic)
│   │   └── worker.py         # Kafka consumer -> graph
│   ├── tools/
│   │   ├── registry.py       # READ_TOOLS, WRITE_TOOLS, SAFE_WRITE_TOOLS
│   │   ├── appointment_tools.py  waitlist_tools.py  memory_tools.py  faq_tools.py  handoff_tools.py
│   ├── appointments/         # service.py, repository.py, locks.py, ranking.py, models.py
│   ├── waitlist/             # service.py, consumer.py, models.py
│   ├── notifications/        # service.py, consumer.py, templates.py
│   ├── scheduler/            # jobs.py, worker.py
│   ├── memory/               # service.py, extractor.py, inference.py, merge.py, models.py
│   ├── rag/                  # ingest.py, retrieve.py
│   ├── integrations/         # base.py, registry.py, mock.py, fhir.py, rest.py, sync_worker.py, slot_cache.py
│   ├── events/               # envelope.py, outbox.py, relay.py, idempotency.py
│   ├── patients/             # service.py, models.py (identity, relations, consent)
│   ├── admin/                # routers
│   └── cli.py                # dev chat REPL, seed data
├── scripts/seed.py           # 2 hospitals, 10 doctors, 14 days of mock slots, 3 patients
└── tests/                    # unit/, integration/, agent/, e2e/
```

**Processes** (same image, different command): `api` (FastAPI), `agent-worker`, `domain-workers` (waitlist + notification + memory consumers), `scheduler`, `outbox-relay`, `sync-worker`.

### 11.2 Configuration (env)

```text
ENV=dev|staging|prod
DATABASE_URL=postgresql+asyncpg://...
REDIS_URL=redis://...
KAFKA_BOOTSTRAP=localhost:9092
LLM_PROVIDER=...        LLM_MODEL=...        LLM_SMALL_MODEL=...
EMBEDDING_MODEL=...     EMBEDDING_DIM=1536
WA_APP_SECRET=...       WA_VERIFY_TOKEN=...  WA_ACCESS_TOKEN=...   WA_API_VERSION=v21.0
ENCRYPTION_KEY=...      JWT_SECRET=...
LANGSMITH_API_KEY=...   (optional)
SLOT_HOLD_TTL_S=120     OFFER_HOLD_TTL_S=600    MAX_AGENT_STEPS=6
```

### 11.3 Local dev

1. `docker compose up -d postgres redis redpanda`
2. `alembic upgrade head && python scripts/seed.py`
3. `python -m app.cli chat --phone +919800000001` to talk to the agent with the mock adapter and fake WhatsApp client.
4. For real WhatsApp: run `api` + workers, `ngrok http 8000`, set the webhook URL in Meta's app dashboard, use Meta's test number.

## 12. Testing and acceptance criteria

**Test layers**

| Layer | Tooling | Must cover |
| --- | --- | --- |
| Unit | pytest | Slot ranking, preference merge rules, inference rules, signature verification, normalizer, lock compare-and-delete |
| Integration | testcontainers (Postgres, Redis, Redpanda) | Booking with concurrent holds, unique-index guard, outbox → Kafka, consumers idempotent on replay, scheduler `SKIP LOCKED` |
| Agent (deterministic) | Scripted fake chat model returning predefined tool calls | Graph routing: read tools loop, write → confirm → interrupt → resume CONFIRM / other text, step cap → handoff, safety short-circuit |
| Agent (evals) | Real LLM, 40+ scripted conversations, LangSmith or pytest-based eval | Correct tool chosen, correct args, uses preferences, no invented slots, language matches, refuses medical advice |
| E2E | `/dev/chat` + fake WhatsApp + mock adapter | Full scenarios below |

**Acceptance scenarios (all must pass)**

- [ ] New patient says "hi" → consent prompt → "Yes" → `memory_consent=true`.
- [ ] "Book a cardiologist tomorrow evening" → ≤ 3 evening slots shown → pick one → Confirm button → appointment CONFIRMED, confirmation + 2 reminder jobs created.
- [ ] Two patients confirm the same slot concurrently → exactly one booked; the other gets "just taken" + alternatives.
- [ ] Patient types "actually make it Friday" instead of tapping Confirm → hold released, agent proposes Friday slots.
- [ ] "Cancel my appointment" with two upcoming → agent asks which one → cancels after confirmation → `slot.freed` emitted, reminders cancelled.
- [ ] Reschedule → new slot booked before old cancelled; if hospital cancel fails, new appointment still exists and a retry job is queued.
- [ ] Patient B on waitlist; A cancels → B gets offer within 30 s → Accept → B rescheduled, B's old slot offered to C.
- [ ] Offer not answered in 10 min → expired, next candidate offered.
- [ ] "I always want Dr. Sharma for heart checkups" → explicit preference saved (scoped cardiology); next "book a heart checkup" proposes Dr. Sharma first without asking.
- [ ] After 3 evening bookings with same doctor, inference worker creates `preferred_time_window` + `preferred_doctor` with conf ≥ 0.7.
- [ ] "Book for my mother" → dependant selected or created; her preferences used; appointment `patient_id` = mother, `booked_by` = user.
- [ ] "What do you remember about me?" lists preferences; "forget my doctor preference" deletes it and writes audit + history rows.
- [ ] "What are OPD timings?" answered from that hospital's docs only; unknown question → "I don't have that information" + handoff offer.
- [ ] "I have severe chest pain" → emergency number sent, no LLM call, handoff ticket created.
- [ ] Duplicate webhook delivery of the same `message_id` → processed once.
- [ ] Hospital adapter down → friendly error, circuit opens, other hospitals unaffected.
- [ ] Message 25 h after last inbound → reminders still go out as templates; free text blocked.

**Quality gates**: ruff + mypy clean, ≥ 80% line coverage on `appointments`, `waitlist`, `memory`, `agent/nodes`; agent eval pass rate ≥ 90%.

## 13. Build plan for Claude Code

Build in the phases below, in order. Each phase ends with its tests passing and a short demo through `python -m app.cli chat`. Do not start a phase until the previous one is green.

**Instructions to the coding agent**

- Follow this PRD; where it is silent, choose the simplest option and record the decision in `docs/decisions.md`.
- Keep business rules out of prompts: locking, ownership, ranking and confirmation are code.
- Use the `MockAdapter` and `FakeWhatsAppClient` until phase 7; no external network needed for tests.
- Write tests alongside each module; run `ruff`, `mypy`, `pytest` before finishing a phase.
- Keep the LLM provider swappable through `agent/llm.py`; never hardcode a model name outside config.

**Phases**

1. **Foundation**: repo scaffold, config, docker-compose, Alembic migration with every table in 8.1, seed script, health endpoints. Exit: `docker compose up` + migrations + seed run clean.
2. **Domain core (no LLM)**: patients (identity, relations, consent), `MockAdapter`, slot cache, Appointment service with hold/book/cancel/reschedule, ranking, outbox + relay. Exit: concurrency test proves no double booking; events land in Kafka.
3. **Agent skeleton**: `AgentState`, all nodes, graph wiring, Postgres checkpointer, read tools, `confirm`/`interrupt`/`execute_write`, write tools, CLI chat with fake WhatsApp. Exit: deterministic agent tests pass; manual booking/cancel/reschedule in CLI works.
4. **Memory**: Memory service, `update_preference` / `get_my_preferences` / `forget_my_data` tools, profile in prompt, ranking uses profile, LLM extractor worker, inference worker, merge + decay, history and audit. Exit: memory acceptance scenarios pass.
5. **Events, notifications, scheduler**: notification consumer, templates, reminder jobs, scheduler worker, follow-up job. Exit: reminders created/cancelled correctly in tests.
6. **Waitlist**: join/leave tools, `slot.freed` consumer, offers with holds, accept/decline handling in `ingest`, expiry, chain reaction. Exit: waitlist scenarios pass end to end.
7. **WhatsApp channel**: webhook with signature verification + dedupe + rate limit, Kafka inbound, agent worker with thread lock and resume, real Graph API client, message log, 24 h window rule. Exit: live test with Meta test number via ngrok.
8. **RAG / FAQ + safety + handoff**: document ingest, retrieval scoped by hospital, `answer_faq`, emergency detection, handoff tickets and admin reply endpoint. Exit: FAQ, emergency and handoff scenarios pass.
9. **Admin API, real adapters, hardening**: admin routers with JWT/RBAC, `FhirAdapter` and `GenericRestAdapter`, circuit breakers, PII encryption, observability (OTel, metrics), agent eval suite. Exit: all acceptance scenarios and quality gates in section 12 pass.

**Open questions (decide before phase 7)**

- One WhatsApp number per hospital, or one network number with hospital selection, or both? (Schema supports both.)
- Which hospitals and integration types come first (FHIR vs custom REST vs manual)?
- Should waitlist offers go to one patient at a time (fair, slower) or top 3 at once (faster)? v1 default: one at a time.
- Languages beyond English and Hindi for v1?
