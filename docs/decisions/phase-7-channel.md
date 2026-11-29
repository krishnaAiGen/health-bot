# Phase 7 — WhatsApp channel: decisions

Format as in `docs/decisions.md` (date, decision, alternatives, reason). To be merged into
`docs/decisions.md` when the parallel phases land.

## 2026-11-29 — WhatsApp goes through Twilio, not Meta's Cloud API
- Decision (user): `WA_PROVIDER=twilio` is the default. The Meta Graph client, JSON webhook
  parser and `X-Hub-Signature-256` check were already written and are kept as the alternate
  provider (`WA_PROVIDER=meta`). Both sit behind the unchanged `WhatsAppClient` protocol and
  `InboundMessage` shape, so the agent does not know which one is in use.
- Twilio specifics: inbound is form-encoded; `phone` = `From` without `whatsapp:`,
  `channel_id` = `To` without `whatsapp:` (so `channels.id` holds our Twilio sender number in
  E.164), `message_id` = `MessageSid`, `payload` = `ButtonPayload`. `NumMedia > 0`, a
  non-text `MessageType` or an empty body is type `unsupported`. Status callbacks
  (`MessageStatus`) update `message_log` by `wa_message_id` = MessageSid;
  `undelivered` is recorded as `failed`; queued/accepted/sending are not recorded.

## 2026-11-29 — Twilio signature over a configured public URL
- `X-Twilio-Signature` = base64(HMAC-SHA1(auth token, URL + sorted name+value params)),
  implemented in `app/channel/twilio_signature.py` (no twilio SDK dependency), compared with
  `hmac.compare_digest`. The URL is `TWILIO_WEBHOOK_URL` (the ngrok / load-balancer URL),
  never `request.url`, which behind a proxy is not what Twilio signed.
- Bad/missing signature → 403 (Twilio) / 401 (Meta). No token or URL configured → every
  request is rejected (fails closed). The webhook answers an empty TwiML `<Response/>`; the
  patient is never answered in the HTTP response, only by the worker through the REST API.

## 2026-11-29 — Reply buttons are Twilio Content quick-reply templates with all-variable slots
- Alternatives: one Content template per button set (consent, confirm, offer…).
- Reason: in-session quick replies need no Meta approval and Twilio allows variables in the
  body, titles and ids. `python -m app.channel.twilio_setup` creates one template per button
  count (1, 2, 3; the brief asked for 2 and 3, the 1-button one costs nothing and covers
  single-action prompts) and prints the SIDs for `TWILIO_CONTENT_SID_BUTTONS1/2/3`.
  ContentVariables layout: `"1"` = body; button *i* (0-based) id = `"2+2i"`, title = `"3+2i"`.
  Ids ≤ 128 chars (a `CONFIRM:<uuid>` is 44), titles clipped to 20.
- List pickers (`send_list`) exist on the Meta client, the fake and the logging wrapper but
  not on the Twilio client yet (optional per brief; the agent does not send lists today).
  `send_list` is on a separate `ListWhatsAppClient` protocol so existing clients stay valid.

## 2026-11-29 — Business-initiated templates map by name to approved ContentSids
- `TWILIO_TEMPLATE_SIDS` (JSON) maps a name from `app/notifications/templates.py` (optionally
  `name:lang`) to a ContentSid; params are variables `1..n`, quick-reply payloads `n+1..`.
  A missing mapping raises `TemplateNotConfigured`. Approval happens in the Twilio console.
- Sandbox caveat: the Twilio Sandbox cannot send custom templates business-initiated, so
  reminders and waitlist offers outside the 24 h window need a registered WhatsApp sender.

## 2026-11-29 — 24 h session window is enforced in the provider clients
- `send_text`/`send_buttons`/`send_list` raise `OutsideSessionWindow` when the patient's
  `last_inbound_at` is missing or older than `WA_SESSION_WINDOW_S` (24 h); templates always
  go. The worker wires the lookup from `PatientService`; `ingest` updates `last_inbound_at`
  before the agent replies, so in-conversation replies always pass.

## 2026-11-29 — Inbound queue: partitioned Redis Streams (provisional)
- Decision (coordinator, user confirmed): Redis Streams instead of Kafka, behind an
  `InboundQueue` interface (`publish` / `consume` / `ack` / `dead_letter`) so Kafka or a
  Postgres queue can replace it.
- Ordering: `INBOUND_PARTITIONS` (4) streams `inbound:messages:{n}`, n = crc32(phone) % N
  (stable across processes, unlike `hash()`), one consumer group `agent-workers`. A worker
  runs one sequential task per owned partition (`WORKER_PARTITIONS=0,1` to split them across
  processes). Alternative considered: a single stream plus the thread lock. Rejected: with
  several consumers two messages from one patient could run in either order (the lock only
  serialises, it does not order), e.g. "book 5 pm" overtaking "cancel my 3 pm".
- Delivery: at-least-once. A consumer first re-reads its own unacked entries (XREADGROUP
  `0`), then claims a crashed consumer's entries idle > `INBOUND_CLAIM_IDLE_MS` (XAUTOCLAIM),
  then reads new ones. A failed or `ThreadBusy` entry therefore blocks later entries of its
  partition until handled (head-of-line, like Kafka), with exponential backoff 0.5 s → 30 s.
  After `INBOUND_MAX_DELIVERIES` (5) failed deliveries an entry goes to `inbound:dlq` with the
  error and is acked. `ThreadBusy` never dead-letters (the lock has a 30 s TTL). Acked entries
  are deleted; streams are capped at `INBOUND_STREAM_MAXLEN` (approximate).
- Duplicate processing is still possible after a crash between the agent run and the ack;
  the graph's own idempotency (confirm buttons resolve once, `action_id`) covers writes.

## 2026-11-29 — Webhook dedupe, rate limit and failure handling
- `wa:seen:{MessageSid}` SET NX EX 24 h before anything else, so a provider retry never
  counts toward the rate limit. `rl:{phone}`: fixed 60 s window, 20 messages (config);
  over-limit messages are dropped and logged, no polite reply (a reply would need an
  outbound send from the request path and could itself be abused; revisit with metrics).
- If publishing to the stream fails, the dedupe key is deleted and the request fails (500)
  so the provider redelivers. A status-callback DB error is logged and swallowed.

## 2026-11-29 — message_log rows are keyed by the provider message id; statuses only move forward
- `LoggingWhatsAppClient` stores the id the provider returns (MessageSid / wamid) as
  `wa_message_id`; the protocol's send methods now return `str | None`.
- Status order sent < delivered < read < failed; a late "delivered" never overwrites "read".
  A callback that arrives before our outbound row is committed inserts a stub, which the
  outbound insert then fills (upsert with coalesce; bodies merged so status errors are kept).

## 2026-11-29 — Twilio auth token fails closed in deployed settings
- Requested: settings must fail in staging/prod if `WA_PROVIDER=twilio` and the token is
  empty. Implemented when the deployment configures the channel (`WA_PROVIDER` or any
  `TWILIO_*` set): validation raises. Not when nothing channel-related is set, because the
  existing settings tests (not edited) build prod settings without any channel config, and
  migration/admin tooling should load without WhatsApp secrets. The worker additionally
  refuses to start in staging/prod if `Settings.channel_config_problems()` is non-empty, and
  the webhook rejects every request without a token and URL.

## 2026-11-29 — Provider HTTP retries
- 429, 5xx and connect errors are retried (`WA_SEND_MAX_ATTEMPTS` 4, backoff 0.5 s doubling,
  jitter, Retry-After honoured up to 30 s). Read timeouts and other 4xx are not: neither API
  has an idempotency key, so a resend after a timeout could message the patient twice.
  Credentials are only in the auth header; logs carry status/code/title, never the token.
