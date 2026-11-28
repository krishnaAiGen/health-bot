---
name: phase-gate
description: End-of-phase quality gate for the hospital WhatsApp agent. Use when a PRD phase is finished, before committing, to run lint, types, tests, acceptance checks, reviews and record decisions.
---

# Phase gate

Run these steps in order. Stop and report if any step fails; do not commit a failing phase.

1. **Identify the phase**: state which phase of PRD.md section 13 this is and its exit criterion.
2. **Lint and format**: `ruff check . && ruff format --check .` Fix issues.
3. **Types**: `mypy app`. Fix errors; do not add `type: ignore` without a comment explaining why.
4. **Tests**: `pytest -q --cov=app --cov-report=term-missing`. All must pass. Report coverage for modules changed in this phase (target 80% or more for appointments, waitlist, memory, agent/nodes).
5. **Acceptance**: list every PRD section 12 scenario relevant to this phase and mark each pass / fail / not yet applicable, citing the test that covers it.
6. **Reviews**: if not already done in this session, delegate to the `test-engineer`, `security-reviewer` and `code-reviewer` agents on the diff since the last commit. Fix all Critical/High and Must-fix findings, rerun step 4.
7. **Demo**: run one scripted conversation through `python -m app.cli chat` that exercises this phase, and show the output.
8. **Decisions**: append any choice the PRD did not specify to `docs/decisions.md` (date, decision, alternatives, reason).
9. **AI workflow log**: append to `docs/ai-workflow.md` any notable moment from this phase: a plan you changed, a bug a reviewer caught, a suggestion you rejected.
10. **Commit**: propose a commit message `phase N: <summary>` with bullet points of what changed and which acceptance scenarios now pass. Commit only after the user approves.
11. **Remind** the user to run `/export transcripts/phase-N-<name>.txt` and `/clear` before the next phase.

Finish with a short table: step | result.