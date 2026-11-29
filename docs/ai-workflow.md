# AI workflow log

Notable moments per phase: plans changed, bugs reviewers caught, suggestions rejected.

## Phase 1 — Foundation (2026-11-29)
- Plan proposed Anthropic as the default LLM provider and Kafka from phase 2 as in the PRD; user chose OpenRouter and deferred Kafka. Plan updated before any code was written.
- Found the PRD file was never committed to git (`git mv` failed), so it was renamed with a plain `mv`.
- Local machine already ran Postgres on 5432 and Redis on 6379: the first `alembic` run silently connected to the local Postgres ("role hospital does not exist"). Containers moved to 5433/6380 and bound to loopback.
- Code reviewer reproduced two latent bugs in a scratch container before phase 2 could depend on them: server-side-only `updated_at` raises `MissingGreenlet` after an async UPDATE, and a lowercase `'confirmed'` status bypassed the partial unique index. Fixed with Python-side `onupdate` and enum-typed status columns with CHECK constraints; regression tests added in `tests/integration/test_schema_hardening.py`.
- Security reviewer found nothing exploitable but pushed three schema-level items forward from phase 9: erasure cascades (done), fail-closed settings (done), PII-at-rest design (left as an open decision for the user before phase 2).
- Test engineer took the suite from 13 to 174 tests and found the PRD `DEFAULT` clauses were ORM-only; marked it strict-xfail so the suite stayed green until server defaults landed.
- Rejected: the code reviewer's suggestion to move the stray `commit.md`/`plan.md` into `.claude/`; they are not part of this work and are git-ignored.
- A `git mv -k` silently did nothing (file untracked), leaving imports pointing at a module that did not exist; caught by the seed script failing, fixed with a plain `mv`.
- pip-audit could not run: blocked by the permission classifier. Surfaced to the user instead of worked around.

## Phases 2–4 — Domain core, agent skeleton, memory (2026-11-29)
- Plan changed before code: the user replaced the PRD's message-count window ("last 20 messages", trim at 30) with turn-based working memory after discussing how a booking turn is 4–6 messages and trimming by count can split a tool call from its result.
- User asked whether to swap pgvector for ChromaDB to run locally; kept pgvector because it already runs in the local Postgres container and erasure/consent/hospital filters need one transactional store. The external dependency is the embedding model, not the vector store.
- Code reviewer (phase 2) caught that a crash between the hospital booking and the DB commit orphaned a hospital booking, and that the reschedule retry job could flip a CANCELLED appointment to RESCHEDULED and emit a second `slot.freed`. Booking was redesigned to write a HELD row first (the PRD's own HELD state) with a reconcile job; the retry only moves rows from CONFIRMED.
- Security reviewer (phase 2) found no hospital scope check: an LLM-supplied doctor id from another hospital could be booked, sending the patient's details to that hospital. Scope is now a required argument on every tool-facing service method.
- A poison outbox event blocked all topics; the dispatcher now blocks per key and dead-letters after 5 attempts.
- Phase 3 reviewers found: settings defaulted to `dev` (unauthenticated `/dev/chat` on in a deploy that forgets ENV); "Can you fit me in?" triggered the emergency path; a typed "yes" was recorded as memory consent; a crashed turn left a dangling tool call that broke the thread for ~10 turns; the 30 s thread lock was never renewed. All fixed with regression tests. The scripted fake model now asserts the tool-call/ToolMessage pairing on every call, which a reviewer suggested.
- LangGraph re-runs a node from the top on resume, so the PRD's single `confirm` node (hold + buttons + interrupt) would have created a second hold and second buttons on every resume; it was split into `confirm` and `wait_confirm`.
- `AsyncPostgresSaver.setup()` put checkpoint tables in `public`, which broke the Alembic drift and downgrade tests; moved to a `langgraph` schema. The stray tables the CLI demo had created in the local dev DB (5 demo threads) were dropped.
- Demo model bug: the prompt window shortens old tool results, so they are no longer valid JSON; the offline demo model crashed parsing one. Real models read shortened text fine; the demo model now skips them.
- Rejected: making `select_family_member` a confirmed write (security reviewer's option); kept it a read tool per PRD 5 with an audit row and a 10-dependant cap.
