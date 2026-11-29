# Phase 9 decisions: hospital adapters and resilience

## 2026-11-29 — `adapter_config` is Fernet-encrypted JSON keyed by `ENCRYPTION_KEY`
- Alternatives: pgcrypto, KMS envelope encryption.
- Reason: PRD 8.1 says "Fernet / KMS". `app/crypto.py` wraps `MultiFernet`, so `ENCRYPTION_KEY` can hold several comma-separated keys. The first key encrypts and all of them decrypt, which lets keys rotate without downtime. A missing key raises `EncryptionKeyMissing` with instructions. A config that cannot be decrypted makes that hospital `HospitalUnavailable`. The log records only the error class, never the key or the config.

## 2026-11-29 — The breaker counts each failed attempt, and an open circuit stops retries
- Alternatives: count one failure per logical call, after retries.
- Reason: "5 failures / 60 s" is read as 5 failed hospital requests. With 2 retries, a dead hospital opens the circuit within two patient requests instead of five (worst case 5 × 3 × 8 s). An attempt that finds the circuit open raises `CircuitOpen` and is not retried. `CircuitOpen` is an `AdapterError`, so the service returns `HospitalUnavailable`. `SlotTakenAtHospital` counts as a success because the hospital answered. After a 30 s cool-down exactly one half-open probe goes through, and other callers fail fast while it runs. The breaker lives on each hospital's `ResilientAdapter` instance, so isolation is per hospital and per process. It is not shared across replicas, which keeps a Redis round-trip off the hot path.

## 2026-11-29 — Retry uses tenacity; 4xx responses are not retried
- Reason: the behaviour is unchanged: 8 s per attempt, 2 retries, exponential backoff from 0.2 s, same idempotency key. The new `AdapterRejected(AdapterError)` covers 4xx responses, malformed replies and bad mappings. The patient still sees `HospitalUnavailable`, but the call is never retried because resending gets the same answer. 429 and 5xx are retried. Timeouts and the other resilience knobs are settings (`ADAPTER_*`).

## 2026-11-29 — FHIR booking idempotency: identifier search, then conditional create
- Reason: decisions.md requires real adapters to find a booking by idempotency key.
  - `FhirAdapter.book` first searches `Appointment?identifier={system}|{action_id}` and returns a live match if there is one.
  - The create carries `If-None-Exist` as a second guard.
  - If a reply is lost (timeout after the server committed), `ResilientAdapter` retries with the same key and finds the existing Appointment.
  - If the booking for this key was later cancelled at the hospital, it is never revived: book raises `SlotTakenAtHospital`.
- The doctor's external_id is the FHIR `Practitioner` id. Slots are found through `Schedule?actor=Practitioner/{id}` and booked by `Slot/{id}` reference. The slot is looked up from its start time because `SlotDTO` carries no hospital slot id.
- Patient data sent to the hospital is the minimum needed: our patient UUID as an identifier, plus the display name. No phone and no DOB. A REST hospital that needs them can opt in through its body template.

## 2026-11-29 — Cancel: "already cancelled" and "not found" both count as done
- Reason: the contract says cancel is idempotent.
  - FHIR: a 404, a 410 or `status=cancelled` succeeds without a write. Otherwise the adapter sends a PUT with `If-Match` on the ETag. A 409 or 412 version conflict is retried, which re-reads the Appointment.
  - REST: 404 and 410 succeed by default; `cancel.ok_statuses` overrides this.

## 2026-11-29 — GenericRestAdapter is driven entirely by config
- Reason: every hospital API is different. Each operation is an endpoint with:
  - a method, a path and query params;
  - a JSON body template with `{placeholder}` tokens;
  - dotted JSON paths for items, refs and status;
  - field maps for doctors and slots.
- Values in paths are URL-encoded. An unknown placeholder raises `AdapterRejected`. Naive slot times are read as the hospital's local wall-clock time. `book` calls `find_booking` (when configured) before posting and again after a 409. It always sends the idempotency key header.

## 2026-11-29 — HTTP adapters require https and never send credentials to another origin
- Reason: security. `http://` is accepted only for localhost unless the config sets `allow_insecure_http`. Redirects are not followed. FHIR paging `next` links that point outside `base_url` are refused, so the bearer token cannot leak. Client-credentials tokens are cached until 30 s before they expire and refreshed once on a 401.

## 2026-11-29 — Sync worker: one run per hospital at a time via Redis keys; empty doctor lists ignored
- Reason: several worker replicas may run at once.
  - `SET NX sync:slots:{hospital_id}` (TTL just under the 5-min interval) and `sync:doctors:{hospital_id}` (TTL 24 h) make sure each run happens only once.
  - "Nightly" doctor sync means at most once per `DOCTOR_SYNC_INTERVAL_S`, with the first run at start-up. A failed doctor sync clears its key so the next tick retries.
  - Slot sync writes every day of the 14-day window, including empty days, so reads hit the cache.
  - If a hospital returns zero doctors, that is treated as a glitch and nobody is deactivated.
  - Specialties are normalised with `normalize_specialty` on upsert.
- The worker exposes `run_sync_forever(sessions, redis, registry, stop=...)` for `app/workers.py` (phase 5) to wire in.

## 2026-11-29 — The registry caches one adapter per hospital; `invalidate()` after config changes
- Reason: all calls for a hospital must share one breaker. If two first calls run at once, only one instance is kept (`setdefault`). The admin API (later wave) must call `AdapterRegistry.invalidate(hospital_id)` after it edits a hospital's adapter config. Tests pass `transport=` to replace the network with `httpx.MockTransport`.

## 2026-11-29 — `find_booking` is exposed for reconciliation, but the service is unchanged
- Reason: `ResilientAdapter.find_booking` (with FHIR, REST and Mock implementations) lets a future reconcile path ask the hospital whether a booking exists. `AppointmentService._finish_held` still cancels the HELD row when the hospital call fails after retries. Because book is idempotent, this matters only if the hospital commits the booking and then stays unreachable for all three attempts.
- Left for the integrator: on `AdapterError`, keep the row HELD and let `appointment.reconcile_held` call `book` again (it is idempotent), instead of abandoning it.
