# Phase 5 decisions: events, notifications, scheduler

Choices the PRD (7.3, 6.4, 12) leaves open. To be merged into `docs/decisions.md` by the integrator.

## 2026-11-29 — Scheduler claims one job per transaction, up to 100 per poll
- Decision: each job is claimed with `SELECT … WHERE status='PENDING' AND run_at <= now() ORDER BY run_at LIMIT 1 FOR UPDATE SKIP LOCKED`; its handler runs in a savepoint of that transaction and the DONE / retry / FAILED update commits with the handler's writes. One poll repeats this up to `SCHEDULER_BATCH_SIZE` (100) times, then sleeps `SCHEDULER_POLL_INTERVAL_S` (30 s); a full batch polls again at once.
- Alternatives: claim 100 rows in one transaction and commit once (PRD wording).
- Reason: with one transaction per batch, a crash or a DB error after the 60th reminder re-sends the first 59; per-job transactions bound that to one, and keep row locks short. Two workers stay disjoint because SKIP LOCKED never hands out a row another worker holds, and a committed DONE row no longer matches `status='PENDING'`.

## 2026-11-29 — Retry policy
- Decision: on an exception the savepoint rolls back, `attempts += 1`, `run_at = now + base·2^(attempts-1)` (base 30 s, capped at 1 h); at 5 attempts the job is FAILED. A job whose type has no handler is FAILED immediately with an error log. Handlers must not commit or roll back the session themselves. No new job status (no RUNNING) and no migration.

## 2026-11-29 — Reminder jobs
- Decision: type `notification.reminder`, payload `{appointment_id, hours}`, dedupe key `reminder:{appointment_id}:{hours}`, run at `slot_start - hours`; lead times in the past are skipped. Lead times come from the appointment patient's unscoped `reminder_lead_hours` preference (consent-gated, as every memory read), else `REMINDER_LEAD_HOURS_DEFAULT` ([24, 2]).
- On `appointment.cancelled` / `appointment.rescheduled` (the old appointment) its PENDING reminder jobs become CANCELLED (matched by type + dedupe-key prefix). The reminder handler also re-checks the appointment when it runs (CONFIRMED, not linked to a reschedule, still in the future), so a cancel whose event has not been consumed yet still stops it.
- On `appointment.booked` for an appointment that is no longer CONFIRMED by the time the event is handled, nothing is sent: the later cancel/reschedule event sends its own notice.

## 2026-11-29 — Who receives a notification, and from which number
- Recipient: the patient if they have a phone; a dependant (no phone) → whoever booked it, else a guardian.
- Channel: the number the recipient last wrote to (`message_log` inbound) that serves the appointment's hospital — its 24 h window is the open one — else the hospital's own number, else a network number. No channel → logged and skipped. Notifications read `channels` and `message_log` directly (read-only).

## 2026-11-29 — Reschedule notice is free text, inside the window only
- Decision: no template exists for a reschedule; the new appointment's `appointment.booked` already sends `appointment_confirmed`. The old appointment's notice ("moved from X to Y") is free text through the window guard and is skipped (logged) outside 24 h. `appointment_cancelled` is sent only for real cancellations.

## 2026-11-29 — 24 h window guard lives in notifications, wraps any client
- Decision: `app.notifications.session_window.SessionWindowClient` raises `OutsideSessionWindow` for `send_text` / `send_buttons` when `now - patients.last_inbound_at >= 24 h` (or never wrote); `send_template` always goes. The workers wrap `LoggingWhatsAppClient(raw)` with it. Phase 7 may move the rule into the Graph API client (PRD 9.3); both layers agree.

## 2026-11-29 — Template parameters
- `appointment_confirmed` / `appointment_reminder` / `appointment_cancelled`: [recipient first name, patient name, doctor, local date-time, hospital]. `follow_up_due`: [recipient first name, patient name, specialty, local due date, hospital]. `waitlist_offer_expired`: [recipient first name]. Language = recipient's `preferred_language`. These must match the templates registered in Meta.

## 2026-11-29 — Daily follow-up job (FR-17)
- Decision: `notification.follow_up_scan` runs daily at `FOLLOW_UP_SCAN_HOUR_UTC` (04:00 ≈ 09:30 IST), dedupe `follow_up_scan:{UTC date}`; the scheduler seeds today's on start-up and each scan queues the next day's. For every patient with a `follow_up_cycle_days` preference (read through the consent-gated Memory service): last past CONFIRMED/COMPLETED visit in the preference's specialty (any if unscoped) + N days is due within `FOLLOW_UP_WINDOW_DAYS` (7), and no upcoming appointment in that specialty → a `notification.follow_up` job with dedupe `follow_up:{patient}:{specialty}:{last_visit_id}`, i.e. once per cycle. The send job re-checks consent and upcoming appointments.
- A cycle overdue by more than one full cycle is not chased (the patient has lapsed or was already reminded); an upcoming appointment in another specialty does not suppress it.

## 2026-11-29 — Waitlist events
- `offer.created` is a no-op here: PRD 7.2 step 3 has the Waitlist service send `waitlist_offer` with its Accept/Decline buttons. `offer.expired` sends `waitlist_offer_expired` when the payload has `patient_id` and `hospital_id`; otherwise it is logged and ignored. Phase 6 must emit these type names on `waitlist-events` with those keys, or drop its own expiry message, to avoid a duplicate.

## 2026-11-29 — Worker processes
- `python -m app.workers scheduler|dispatcher|domain`. With the in-process bus a consumer runs inside the publisher, so `domain` and `dispatcher` both run `OutboxDispatcher.run_forever` with every consumer (notifications + memory) subscribed; the advisory lock keeps one active. When a broker lands, `dispatcher` publishes to it and `domain` consumes.
- Until phase 7 wires the Graph API client into `app.workers.make_whatsapp_client`, workers use `FakeWhatsAppClient`, and refuse to start with it when `ENV` is staging/prod.
