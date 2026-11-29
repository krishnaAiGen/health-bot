"""PRD 12: "Message 25 h after last inbound → reminders still go out as templates; free text
blocked." Also the reschedule notice, the one free-text notification, respects the window."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.notifications import templates
from app.notifications.service import REMINDER_JOB
from app.notifications.session_window import OutsideSessionWindow
from app.scheduler.models import JobStatus
from tests.helpers import CHANNEL_ID, PHONE_A, Services, World
from tests.phase5_helpers import (
    Clock,
    book,
    build_phase5,
    isolated_job_registry,  # noqa: F401
    reschedule,
)


async def test_free_text_blocked_after_25h_but_reminder_template_goes(
    services: Services, world: World
) -> None:
    clock = Clock()
    p5 = build_phase5(services, clock)
    appt = await book(services, world, world.at(2, 9))
    await p5.pump()
    await services.patients.touch_inbound(world.asha, clock.now)

    clock.now = appt.slot_start - timedelta(hours=23)
    await services.patients.touch_inbound(world.asha, clock.now - timedelta(hours=25))
    p5.wa.drain()

    with pytest.raises(OutsideSessionWindow):
        await p5.ctx.wa.send_text(CHANNEL_ID, PHONE_A, "free text")
    outcomes = await p5.worker().run_once()
    assert [o.status for o in outcomes if o.type == REMINDER_JOB] == [JobStatus.DONE]
    sent = p5.wa.drain()
    assert [(m.kind, m.template) for m in sent] == [("template", templates.APPOINTMENT_REMINDER)]


async def test_free_text_allowed_within_24h(services: Services, world: World) -> None:
    clock = Clock()
    p5 = build_phase5(services, clock)
    await services.patients.touch_inbound(world.asha, clock.now - timedelta(hours=2))
    await p5.ctx.wa.send_text(CHANNEL_ID, PHONE_A, "hello")
    assert [m.kind for m in p5.wa.sent] == ["text"]


async def test_reschedule_notice_is_free_text_inside_window(
    services: Services, world: World
) -> None:
    clock = Clock()
    p5 = build_phase5(services, clock)
    await services.patients.touch_inbound(world.asha, clock.now - timedelta(minutes=5))
    old = await book(services, world, world.at(2, 9))
    await p5.pump()
    await reschedule(services, world, old, world.at(3, 17))
    await p5.pump()
    texts = [m for m in p5.wa.sent if m.kind == "text"]
    assert len(texts) == 1 and "moved from" in texts[0].body


async def test_reschedule_notice_skipped_outside_window(services: Services, world: World) -> None:
    clock = Clock()
    p5 = build_phase5(services, clock)
    await services.patients.touch_inbound(world.asha, clock.now - timedelta(hours=30))
    old = await book(services, world, world.at(2, 9))
    await p5.pump()
    await reschedule(services, world, old, world.at(3, 17))
    await p5.pump()  # must not fail (or retry forever) on OutsideSessionWindow
    assert [m for m in p5.wa.sent if m.kind == "text"] == []
    assert len(p5.templates(templates.APPOINTMENT_CONFIRMED)) == 2
