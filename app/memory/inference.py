"""Behaviour inference on `appointment.booked` (PRD 6.2, write path 3).

Rules run over the patient's last 10 bookings (CONFIRMED or COMPLETED) *as of the booking that
triggered the event*, and an inferred preference is only written or reinforced when that
booking is part of the rule's evidence. So each booking counts once: three evening bookings give
exactly the PRD confidences (0.8 doctor, 0.7 window), a fourth reinforces by 0.1, and replaying
or reordering events changes nothing. The rules are pure functions of the history."""

from __future__ import annotations

import itertools
import statistics
import uuid
from collections import Counter
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.appointments.service import AppointmentService, VisitView
from app.errors import DomainError
from app.events.envelope import APPOINTMENT_BOOKED, EventEnvelope
from app.memory.keys import TIME_WINDOWS
from app.memory.service import MemoryService
from app.waitlist.queries import declined_offer_counts

log = structlog.get_logger(__name__)

# Rescheduling emits appointment.booked for the new appointment, so booked covers it.
# Cancellations are not positive evidence for anything.
INFERENCE_EVENTS = {APPOINTMENT_BOOKED}

Visit = VisitView


@dataclass(frozen=True)
class Inferred:
    category: str
    key: str
    value: Any
    scope: dict[str, str]
    confidence: float
    reason: str
    # Appointments that support the rule. None: evidence is not bookings (declined offers),
    # so the preference is only created, never reinforced by unrelated bookings.
    support: frozenset[uuid.UUID] | None


def _window(v: Visit) -> str:
    t = v.start.astimezone(ZoneInfo(v.timezone)).strftime("%H:%M")
    for label, w in TIME_WINDOWS.items():
        if w["start"] <= t < w["end"]:
            return label
    return "other"


def infer(
    history: list[Visit], declined: dict[uuid.UUID, tuple[int, str | None]] | None = None
) -> list[Inferred]:
    """history: most recent first. declined: doctor_id -> (declined offers, specialty)."""
    out: list[Inferred] = []
    by_spec: dict[str, list[Visit]] = {}
    for v in history:
        if v.specialty:
            by_spec.setdefault(v.specialty, []).append(v)

    # 1. same doctor in >= 3 of the last 4 visits for a specialty -> preferred_doctor 0.8
    for spec, visits in by_spec.items():
        last4 = visits[:4]
        doc, n = Counter(v.doctor_id for v in last4).most_common(1)[0]
        if n >= 3:
            support = [v for v in last4 if v.doctor_id == doc]
            out.append(
                Inferred(
                    "doctor",
                    "preferred_doctor",
                    {"doctor_id": str(doc), "name": support[0].doctor_name},
                    {"specialty": spec},
                    0.8,
                    f"{n} of last {len(last4)} {spec} visits",
                    frozenset(v.appointment_id for v in support),
                )
            )

    # 2. >= 70% of bookings in one time window -> preferred_time_window 0.7
    if len(history) >= 3:
        label, n = Counter(_window(v) for v in history).most_common(1)[0]
        if label in TIME_WINDOWS and n / len(history) >= 0.7:
            out.append(
                Inferred(
                    "timing",
                    "preferred_time_window",
                    dict(TIME_WINDOWS[label], label=label),
                    {},
                    0.7,
                    f"{n} of {len(history)} bookings in the {label}",
                    frozenset(v.appointment_id for v in history if _window(v) == label),
                )
            )

    # 3. same branch every time -> preferred_branch 0.7
    branches = {(v.hospital_id, (v.branch or "").lower()) for v in history}
    if len(history) >= 3 and len(branches) == 1 and history[0].branch:
        out.append(
            Inferred(
                "hospital",
                "preferred_branch",
                {"branch": history[0].branch},
                {},
                0.7,
                f"all {len(history)} bookings at {history[0].branch}",
                frozenset(v.appointment_id for v in history),
            )
        )

    # 4. visits ~N days apart (+-15%) 3+ times -> follow_up_cycle_days N 0.6
    for spec, visits in by_spec.items():
        ordered = sorted(visits, key=lambda v: v.start)
        gaps = [(b.start - a.start).days for a, b in itertools.pairwise(ordered)]
        if len(gaps) >= 3:
            n_days = round(statistics.median(gaps))
            if n_days >= 7 and all(abs(g - n_days) <= 0.15 * n_days for g in gaps):
                out.append(
                    Inferred(
                        "treatment",
                        "follow_up_cycle_days",
                        n_days,
                        {"specialty": spec},
                        0.6,
                        f"{len(gaps)} gaps of ~{n_days} days",
                        frozenset(v.appointment_id for v in ordered),
                    )
                )

    # 5. declined a doctor's offered slot twice while choosing others -> avoided_doctor 0.3,
    #    scoped to the declined doctor's own specialty
    for doc, (n, declined_spec) in (declined or {}).items():
        if n < 2 or not declined_spec:
            continue
        chose_others = any(v.doctor_id != doc for v in by_spec.get(declined_spec, []))
        if chose_others:
            out.append(
                Inferred(
                    "doctor",
                    "avoided_doctor",
                    {"doctor_id": str(doc)},
                    {"specialty": declined_spec},
                    0.3,
                    f"declined {n} offers",
                    None,
                )
            )
    return out


class InferenceWorker:
    consumer = "memory-inference"

    def __init__(
        self,
        memory: MemoryService,
        appointments: AppointmentService,
        sessions: async_sessionmaker[AsyncSession],
    ) -> None:
        self._memory = memory
        self._appointments = appointments
        self._sessions = sessions

    async def handle(self, env: EventEnvelope, session: AsyncSession) -> None:
        if env.type not in INFERENCE_EVENTS:
            return
        patient_id = uuid.UUID(env.payload["patient_id"])
        trigger = uuid.UUID(env.payload["appointment_id"])
        if not await self._memory.has_consent(patient_id):
            return
        history = await self._appointments.booking_history(patient_id, as_of=trigger)
        if trigger not in {v.appointment_id for v in history}:
            return  # cancelled since, or not a counted booking: no new evidence
        declined = await declined_offer_counts(self._sessions, patient_id)
        for item in infer(history, declined):
            if item.support is not None and trigger not in item.support:
                continue  # this booking is not evidence for that rule
            try:
                await self._memory.apply_inferred(
                    patient_id,
                    item.category,
                    item.key,
                    item.value,
                    item.scope,
                    item.confidence,
                    reason=item.reason,
                    session=session,
                    insert_only=item.support is None,
                )
            except DomainError as exc:
                log.info("inferred_item_rejected", key=item.key, reason=type(exc).__name__)
