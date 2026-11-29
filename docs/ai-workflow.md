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
