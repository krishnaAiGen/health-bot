# Phase 6 decisions: waitlist

Choices the PRD (7.2, FR-9, FR-10, 6.4) leaves open. To be merged into `docs/decisions.md` by the integrator.

## 2026-11-30: An entry waits for an earlier slot with the same doctor
- Decision: `join_waitlist(appointment_id, earliest_date?, time_window?)` creates an entry for that appointment's doctor. The entry's `specialty` is stored for reporting only; it does not match other doctors. One ACTIVE entry per appointment (partial unique index `uq_waitlist_active_appointment`), so joining again is idempotent. The tool argument is named `time_window` instead of the PRD's `latest_time_window`. It takes `morning|afternoon|evening` (same hours as slot search) or `HH:MM-HH:MM` in hospital local time, and is stored as `{start, end[, label]}`, with `24:00` meaning end of day. `earliest_date` must be on or before the current appointment's date.
- `leave_waitlist` takes `waitlist_entry_id` or the `appointment_id` the entry is for, because `list_my_appointments` does not show entry ids. Both tools are confirmed writes, authorized through `get_for_actor` (self or live guardian, channel hospital scope).

## 2026-11-30: Candidate order and matching
- Order: `waitlist_entries.created_at, id`, which is the joined order. The `waitlist:{doctor_id}` sorted set is kept in step (ZADD on join, ZREM when an entry ends), but the database decides the order, so losing Redis does not reorder anyone.
- An entry is skipped for a slot when any of these holds: the slot is not earlier than its current appointment; the slot's local date is before `earliest_date`; the slot's local time is outside the entry's window; or the patient's ranking profile has an `avoided_doctor` match for the doctor (any confidence ≥ 0.3, scope-aware, consent-gated like every memory read). The profile's soft `preferred_time_window` does not exclude anyone. Only the entry's own window does.
- An entry that has already been offered this slot (declined or expired) is not offered it again. It stays ACTIVE for other slots.

## 2026-11-30: One offer at a time per slot
- PRD open-question default. Enforced by a partial unique index `uq_waitlist_pending_slot (doctor_id, slot_start) WHERE status='PENDING'` (migration `p6a1c3e5f7b9`) and a short per-slot Redis mutex around "pick next and offer". A redelivered `slot.freed` returns the existing PENDING offer.

## 2026-11-30: Offer lifecycle
- Hold `OFFER_HOLD_TTL_S` (600 s) through `AppointmentService.hold(..., hospital_scope=None)`. The slot is system-chosen, and the doctor's own hospital is used for the reschedule. Then the offer row, the `offer.expire` job (dedupe `offer_expire:{offer_id}`, run at `expires_at`) and `offer.created` are committed in one transaction, and then the template is sent.
- Accept: `reschedule(action_id = offer_id, lock_token = offer token, lock_ttl_s = 600)`, so a replay or a double tap reuses the same booking. Then offer ACCEPTED + entry FULFILLED + `offer.accepted`. A per-offer Redis mutex serializes taps and the expiry job. A second tap, or a Decline after Accept, repeats the confirmation text.
- Expiry is decided by `expires_at` and the offer status, never by whether the Redis hold still exists (an expired hold may be re-taken). If an Accept arrives after `expires_at` before the job ran, it expires the offer itself and passes the slot on. It emits no `offer.expired`, because the reply already tells the patient and the event would also send the expired template. If the slot was taken meanwhile (the hold was lost), the patient is told and keeps the current appointment. The slot is not passed on.
- If the hospital is unavailable, the offer stays open so the patient can tap again. If the appointment is being changed at that moment, the patient is asked to wait. If the current appointment is no longer CONFIRMED, the entry expires and the slot moves on.
- Decline → `offer.declined` (DECLINED rows feed avoided-doctor inference, phase 4). Expiry job → `offer.expired` with `patient_id` and `hospital_id`. The phase-5 notification consumer sends `waitlist_offer_expired`; the waitlist sends no expiry message of its own. Both then release the hold and offer the next candidate. If nobody is left, the slot's cache day is invalidated so the slot is back in the general pool.
- If the offer cannot be delivered (no recipient phone, no channel, send error), the offer is withdrawn quietly (EXPIRED, no event) and the next candidate is tried at once, without waiting 10 minutes.
- The expiry job raises (and is retried with backoff) when the offer mutex is busy or the job ran early.

## 2026-11-30: Recipient and channel for the offer
- Recipient: the entry's patient if they have WhatsApp, else a guardian with a phone (dependants). The tap must come from someone who `can_act_for` the entry's patient; anything else gets "That offer is no longer available."
- Channel: the same rule as notifications (`app.notifications.service.channel_for`): the number the recipient last wrote to that serves the doctor's hospital, else the hospital's number, else a network number.
- `waitlist_offer` params: [recipient first name, patient name, doctor, offered local date-time, hospital, current appointment local date-time, minutes to answer]. Buttons: `OFFER_ACCEPT:<offer_id>`, `OFFER_DECLINE:<offer_id>`. These must match the template registered with the provider.

## 2026-11-30: Entry expiry
- `appointment.cancelled` / `appointment.rescheduled` for an entry's appointment → entry EXPIRED. A reschedule made through chat ends the entry; it does not follow the new appointment. Any PENDING offer for the entry is withdrawn and passed on. A FULFILLED entry (accepted offer) is left alone.
- An appointment that has passed is caught lazily: the entry is expired when it comes up as a candidate. No sweep job.

## 2026-11-30: Wiring
- `app/workers.py`: `WorkerContext.waitlist`; `register_jobs` registers `offer.expire`; `register_waitlist(bus, ctx)` subscribes the `waitlist` consumer to appointment-events (`slot.freed`, `appointment.cancelled`, `appointment.rescheduled`) in `run()`. It is kept out of `build_bus`, because a phase-5 test pins that function's subscriber list. The integrator can fold it in and update that test.
- Tools and OFFER_* payload handlers build a `WaitlistService` from `AgentDeps` (`WaitlistService.for_agent`), so `AgentDeps` is unchanged.
- New waitlist-events types beyond PRD 8.3: `waitlist.left`, `offer.declined`.
