"""Recording a consent answer, including what a withdrawal triggers (DPDP)."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.agent.deps import AgentDeps


async def record_consent(deps: AgentDeps, patient_id: uuid.UUID, yes: bool) -> None:
    """Set memory_consent. Changing yes -> no withdraws consent: everything remembered for the
    patient (and dependants following their consent) is erased and audited."""
    before = (await deps.patients.get(patient_id)).memory_consent
    await deps.patients.set_consent(patient_id, yes)
    if before is True and not yes and deps.memory is not None:
        await deps.memory.withdraw_consent(patient_id, actor=f"patient:{patient_id}")
