"""Daily follow-up job (FR-17, PRD 6.4): due within 7 days, opted in, no upcoming appointment
→ `follow_up_due` template, once per cycle."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, time, timedelta

from app.appointments.models import Appointment, AppointmentStatus
from app.db import new_id, utcnow
from app.notifications import templates
from app.notifications.service import FOLLOW_UP_JOB, FOLLOW_UP_SCAN_JOB, follow_up_scan_key
from app.scheduler.models import JobStatus
from tests.helpers import Services, World
from tests.phase5_helpers import (
    Clock,
    Phase5,
    build_phase5,
    isolated_job_registry,  # noqa: F401
    jobs_of,
)


def scan_clock() -> Clock:
    """05:00 UTC today: after the 04:00 scan hour, so today's scan is due at once."""
    return Clock(datetime.combine(utcnow().date(), time(5), tzinfo=UTC))


async def visit(
    services: Services,
    world: World,
    start: datetime,
    *,
    patient: uuid.UUID | None = None,
    doctor: uuid.UUID | None = None,
    status: AppointmentStatus = AppointmentStatus.COMPLETED,
) -> uuid.UUID:
    async with services.sessions() as s:
        row = Appointment(
            id=new_id(),
            patient_id=patient or world.asha,
            booked_by=patient or world.asha,
            doctor_id=doctor or world.sharma,
            hospital_id=world.hospital_id,
            slot_start=start,
            slot_end=start + timedelta(minutes=30),
            status=status,
            action_id=new_id(),
        )
        s.add(row)
        await s.commit()
        return row.id


async def opt_in_with_cycle(p5: Phase5, world: World, days: int = 30) -> None:
    await p5.ctx.patients.set_consent(world.asha, True)
    await p5.ctx.memory.set_explicit(
        world.asha,
        "treatment",
        "follow_up_cycle_days",
        days,
        {"specialty": "cardiology"},
        actor="test",
    )


async def run_scan(p5: Phase5) -> None:
    async with p5.ctx.sessions() as s:
        await p5.ctx.notifications.ensure_follow_up_scan(s)
        await s.commit()
    await p5.worker().run_once()


async def test_due_follow_up_is_sent_once_per_cycle(services: Services, world: World) -> None:
    clock = scan_clock()
    p5 = build_phase5(services, clock)
    await opt_in_with_cycle(p5, world)
    await visit(services, world, clock.now - timedelta(days=25))  # due in 5 days

    await run_scan(p5)
    [sent] = p5.templates(templates.FOLLOW_UP_DUE)
    assert sent.to == "+919800000001"
    assert sent.params[0] == "Asha" and sent.params[2] == "cardiology"
    assert sent.params[4] == "Lotus Hospital"

    # The scan queued tomorrow's run; tomorrow the same cycle is not sent again.
    scans = await jobs_of(services, FOLLOW_UP_SCAN_JOB)
    tomorrow = (clock.now + timedelta(days=1)).date().isoformat()
    assert {j.dedupe_key for j in scans} == {
        follow_up_scan_key(clock.now.date().isoformat()),
        follow_up_scan_key(tomorrow),
    }
    clock.advance(days=1)
    await p5.worker().run_once()
    assert len(p5.templates(templates.FOLLOW_UP_DUE)) == 1
    [job] = await jobs_of(services, FOLLOW_UP_JOB)
    assert job.status == JobStatus.DONE

    # A new visit starts a new cycle: due again 30 days after it.
    await visit(services, world, clock.now - timedelta(days=1))
    clock.advance(days=25)
    async with p5.ctx.sessions() as s:
        await p5.ctx.notifications.ensure_follow_up_scan(s)
        await s.commit()
    await p5.worker().run_once()
    assert len(p5.templates(templates.FOLLOW_UP_DUE)) == 2


async def test_not_due_within_window_sends_nothing(services: Services, world: World) -> None:
    clock = scan_clock()
    p5 = build_phase5(services, clock)
    await opt_in_with_cycle(p5, world)
    await visit(services, world, clock.now - timedelta(days=10))  # due in 20 days
    await run_scan(p5)
    assert p5.templates(templates.FOLLOW_UP_DUE) == []


async def test_without_consent_nothing_is_sent(services: Services, world: World) -> None:
    clock = scan_clock()
    p5 = build_phase5(services, clock)
    await opt_in_with_cycle(p5, world)
    await services.patients.set_consent(world.asha, False)
    await visit(services, world, clock.now - timedelta(days=25))
    await run_scan(p5)
    assert p5.templates(templates.FOLLOW_UP_DUE) == []


async def test_upcoming_appointment_in_that_specialty_suppresses_it(
    services: Services, world: World
) -> None:
    clock = scan_clock()
    p5 = build_phase5(services, clock)
    await opt_in_with_cycle(p5, world)
    await visit(services, world, clock.now - timedelta(days=25))
    await visit(
        services,
        world,
        clock.now + timedelta(days=3),
        doctor=world.nair,
        status=AppointmentStatus.CONFIRMED,
    )
    await run_scan(p5)
    assert p5.templates(templates.FOLLOW_UP_DUE) == []


async def test_upcoming_appointment_in_another_specialty_does_not(
    services: Services, world: World
) -> None:
    clock = scan_clock()
    p5 = build_phase5(services, clock)
    await opt_in_with_cycle(p5, world)
    await visit(services, world, clock.now - timedelta(days=25))
    await visit(
        services,
        world,
        clock.now + timedelta(days=3),
        doctor=world.mehta,  # orthopedics
        status=AppointmentStatus.CONFIRMED,
    )
    await run_scan(p5)
    assert len(p5.templates(templates.FOLLOW_UP_DUE)) == 1


async def test_lapsed_cycle_is_not_chased(services: Services, world: World) -> None:
    clock = scan_clock()
    p5 = build_phase5(services, clock)
    await opt_in_with_cycle(p5, world)
    await visit(services, world, clock.now - timedelta(days=90))  # due 60 days ago
    await run_scan(p5)
    assert p5.templates(templates.FOLLOW_UP_DUE) == []


async def test_seeding_the_daily_scan_is_idempotent(services: Services, world: World) -> None:
    clock = Clock(datetime.combine(utcnow().date(), time(1), tzinfo=UTC))  # before 04:00
    p5 = build_phase5(services, clock)
    for _ in range(3):
        async with p5.ctx.sessions() as s:
            await p5.ctx.notifications.ensure_follow_up_scan(s)
            await s.commit()
    [scan] = await jobs_of(services, FOLLOW_UP_SCAN_JOB)
    assert scan.run_at == datetime.combine(clock.now.date(), time(4), tzinfo=UTC)
    assert await p5.worker().run_once() == []  # not due before 04:00
