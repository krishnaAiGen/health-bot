"""Phase 6 waitlist: offers on slot.freed, accept / decline / expiry, chain reaction, matching
rules and entry expiry (PRD 7.2, FR-9, FR-10, PRD 12 waitlist scenarios)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import time, timedelta

import pytest
from sqlalchemy import select

from app.appointments.models import Appointment, AppointmentStatus
from app.appointments.service import AppointmentView
from app.channel.fake_client import SentMessage
from app.db import new_id
from app.errors import InvalidState, NotFound, ValidationFailed
from app.events.models import OutboxEvent
from app.notifications import templates
from app.notifications.consumer import OFFER_CREATED as N_OFFER_CREATED
from app.notifications.consumer import OFFER_EXPIRED as N_OFFER_EXPIRED
from app.patients.models import Patient
from app.scheduler.models import JobStatus
from app.waitlist import consumer as waitlist_consumer
from app.waitlist.models import (
    WaitlistEntry,
    WaitlistEntryStatus,
    WaitlistOffer,
    WaitlistOfferStatus,
)
from app.waitlist.service import (
    OFFER_CREATED,
    OFFER_EXPIRE_JOB,
    OFFER_EXPIRED,
    OFFER_EXPIRED_REPLY,
    OFFER_GONE_REPLY,
    WaitlistService,
    in_window,
    normalize_window,
    zset_key,
)
from tests.helpers import PHONE_B, Services, World
from tests.phase5_helpers import (
    Clock,
    Phase5,
    book,
    build_phase5,
    isolated_job_registry,  # noqa: F401
    jobs_of,
)

PHONE_C = "+919800000003"


def setup(services: Services, clock: Clock | None = None) -> tuple[Phase5, WaitlistService]:
    p5 = build_phase5(services, clock)
    assert p5.ctx.waitlist is not None
    waitlist_consumer.register(p5.bus, p5.ctx.waitlist)
    return p5, p5.ctx.waitlist


async def third_patient(services: Services) -> uuid.UUID:
    async with services.sessions() as s:
        p = Patient(id=new_id(), phone=PHONE_C, name="Chitra Rao", preferred_language="en")
        s.add(p)
        await s.commit()
        return p.id


async def join(p5: Phase5, wl: WaitlistService, appt: AppointmentView, **kw: object) -> uuid.UUID:
    p5.clock.advance(seconds=1)  # distinct joined_at
    entry = await wl.join(
        actor_id=appt.patient_id,
        appointment_id=appt.id,
        hospital_scope=appt.hospital_id,
        **kw,  # type: ignore[arg-type]
    )
    return entry.id


async def cancel(services: Services, appt: AppointmentView) -> None:
    await services.appointments.cancel(
        action_id=new_id(),
        appointment_id=appt.id,
        actor_id=appt.patient_id,
        hospital_scope=appt.hospital_id,
    )


def offers_to(p5: Phase5, phone: str) -> list[SentMessage]:
    return [m for m in p5.templates(templates.WAITLIST_OFFER) if m.to == phone]


def offer_id_of(msg: SentMessage) -> uuid.UUID:
    accept, decline = (p for p, _ in msg.buttons)
    assert accept.startswith("OFFER_ACCEPT:") and decline.startswith("OFFER_DECLINE:")
    return uuid.UUID(accept.split(":", 1)[1])


async def offer_row(services: Services, offer_id: uuid.UUID) -> WaitlistOffer:
    async with services.sessions() as s:
        row = await s.get(WaitlistOffer, offer_id)
        assert row is not None
        return row


async def entry_row(services: Services, entry_id: uuid.UUID) -> WaitlistEntry:
    async with services.sessions() as s:
        row = await s.get(WaitlistEntry, entry_id)
        assert row is not None
        return row


async def event_types(services: Services) -> list[str]:
    async with services.sessions() as s:
        rows = await s.scalars(select(OutboxEvent).order_by(OutboxEvent.created_at))
        return [str((r.payload or {})["type"]) for r in rows]


async def three_way(
    services: Services, world: World
) -> tuple[Phase5, WaitlistService, AppointmentView, AppointmentView, AppointmentView]:
    """A has the earliest slot; B and C (in that order) wait for earlier ones."""
    p5, wl = setup(services)
    c_id = await third_patient(services)
    a = await book(services, world, world.at(0, 9), patient=world.asha)
    b = await book(services, world, world.at(3, 17), patient=world.rahul)
    c = await book(services, world, world.at(4, 17), patient=c_id)
    await join(p5, wl, b)
    await join(p5, wl, c)
    await p5.pump()
    p5.wa.drain()
    return p5, wl, a, b, c


def test_event_names_match_the_notification_contract() -> None:
    assert OFFER_CREATED == N_OFFER_CREATED and OFFER_EXPIRED == N_OFFER_EXPIRED


def test_time_window_parsing() -> None:
    assert normalize_window("evening") == {"start": "17:00", "end": "24:00", "label": "evening"}
    assert normalize_window("09:00-12:30") == {"start": "09:00", "end": "12:30"}
    assert normalize_window(None) is None and normalize_window("any") is None
    w = normalize_window("morning")
    assert in_window(w, time(9, 0)) and not in_window(w, time(17, 0))
    assert in_window(normalize_window("evening"), time(23, 30))
    for bad in ("late", "12:00-09:00", "25:00-26:00"):
        with pytest.raises(ValidationFailed):
            normalize_window(bad)


# --------------------------------------------------------------------------- PRD 12 scenarios


async def test_cancel_offers_b_accept_reschedules_b_and_offers_c_the_old_slot(
    services: Services, world: World
) -> None:
    p5, wl, a, b, c = await three_way(services, world)
    assert await services.redis.zcard(zset_key(world.sharma)) == 2

    await cancel(services, a)
    await p5.pump()  # one dispatcher run: slot.freed -> B offered
    [offer_msg] = offers_to(p5, PHONE_B)
    assert offers_to(p5, PHONE_C) == []  # one offer at a time per slot
    assert offer_msg.params[0] == "Rahul" and offer_msg.params[2] == "Dr. Anil Sharma"
    assert offer_msg.params[-1] == "10"
    offer_id = offer_id_of(offer_msg)
    row = await offer_row(services, offer_id)
    assert row.status == WaitlistOfferStatus.PENDING and row.slot_start == world.at(0, 9)
    assert row.expires_at == p5.clock.now + timedelta(seconds=600)
    assert await services.redis.ttl(f"lock:slot:{world.sharma}:{world.at(0, 9).isoformat()}") > 500
    [job] = await jobs_of(services, OFFER_EXPIRE_JOB)
    assert job.run_at == row.expires_at and job.payload == {"offer_id": str(offer_id)}

    reply = await wl.accept(offer_id, world.rahul)
    assert reply.startswith("Done! Your appointment with Dr. Anil Sharma is now")
    old_b = await services.appointments.get_unscoped(b.id)
    assert old_b.status == AppointmentStatus.RESCHEDULED and old_b.rescheduled_to is not None
    new_b = await services.appointments.get_unscoped(old_b.rescheduled_to)
    assert new_b.slot_start == world.at(0, 9) and new_b.status == AppointmentStatus.CONFIRMED
    assert (await offer_row(services, offer_id)).status == WaitlistOfferStatus.ACCEPTED
    entries = {e.patient_id: e for e in await all_entries(services)}
    assert entries[world.rahul].status == WaitlistEntryStatus.FULFILLED

    p5.wa.drain()
    await p5.pump()  # B's old slot is freed -> C is offered it
    [c_offer] = offers_to(p5, PHONE_C)
    c_row = await offer_row(services, offer_id_of(c_offer))
    assert c_row.slot_start == world.at(3, 17) and c_row.status == WaitlistOfferStatus.PENDING
    assert c.slot_start == world.at(4, 17)
    types = await event_types(services)
    assert types.count("offer.created") == 2 and "offer.accepted" in types
    assert "waitlist.joined" in types


async def all_entries(services: Services) -> list[WaitlistEntry]:
    async with services.sessions() as s:
        return list(await s.scalars(select(WaitlistEntry).order_by(WaitlistEntry.created_at)))


async def test_unanswered_offer_expires_after_10_minutes_and_next_candidate_is_offered(
    services: Services, world: World
) -> None:
    p5, _wl, a, b, _c = await three_way(services, world)
    await cancel(services, a)
    await p5.pump()
    b_offer = offer_id_of(offers_to(p5, PHONE_B)[0])
    p5.wa.drain()

    p5.clock.advance(minutes=9)
    await p5.worker().run_once()
    assert (await offer_row(services, b_offer)).status == WaitlistOfferStatus.PENDING

    p5.clock.advance(minutes=1, seconds=1)
    outcomes = await p5.worker().run_once()
    assert any(o.type == OFFER_EXPIRE_JOB and o.status == JobStatus.DONE for o in outcomes)
    assert (await offer_row(services, b_offer)).status == WaitlistOfferStatus.EXPIRED
    [c_offer] = offers_to(p5, PHONE_C)
    c_row = await offer_row(services, offer_id_of(c_offer))
    assert c_row.slot_start == world.at(0, 9)
    assert c_row.lock_token != (await offer_row(services, b_offer)).lock_token

    await p5.pump()  # offer.expired -> notifications send waitlist_offer_expired to B
    [expired] = p5.templates(templates.WAITLIST_OFFER_EXPIRED)
    assert expired.to == PHONE_B
    # B stays on the waitlist with the current appointment.
    assert (await services.appointments.get_unscoped(b.id)).status == AppointmentStatus.CONFIRMED
    entries = {e.patient_id: e.status for e in await all_entries(services)}
    assert entries[world.rahul] == WaitlistEntryStatus.ACTIVE


async def test_decline_offers_next_and_nobody_left_returns_slot_to_pool(
    services: Services, world: World
) -> None:
    p5, wl, a, _b, c = await three_way(services, world)
    await cancel(services, a)
    await p5.pump()
    b_offer = offer_id_of(offers_to(p5, PHONE_B)[0])
    assert "keep your current appointment" in await wl.decline(b_offer, world.rahul)
    assert (await offer_row(services, b_offer)).status == WaitlistOfferStatus.DECLINED
    c_offer = offer_id_of(offers_to(p5, PHONE_C)[0])
    assert "offer.declined" in await event_types(services)

    # Re-tapping decline is harmless; C declines too -> nobody left.
    await wl.decline(b_offer, world.rahul)
    c_id = (await services.appointments.get_unscoped(c.id)).patient_id
    await wl.decline(c_offer, c_id)
    assert len(p5.templates(templates.WAITLIST_OFFER)) == 2
    slot = await services.appointments.find_slot(
        world.sharma, world.at(0, 9), hospital_scope=world.hospital_id
    )
    assert slot.start == world.at(0, 9)  # no hold left: back in the general pool
    async with services.sessions() as s:
        pending = await s.scalar(
            select(WaitlistOffer).where(WaitlistOffer.status == WaitlistOfferStatus.PENDING)
        )
    assert pending is None


# --------------------------------------------------------------------------- matching rules


async def test_avoided_doctor_is_skipped(services: Services, world: World) -> None:
    p5, _wl, a, _b, _c = await three_way(services, world)
    await services.patients.set_consent(world.rahul, True)
    assert p5.ctx.memory is not None
    await p5.ctx.memory.set_explicit(
        world.rahul,
        "doctor",
        "avoided_doctor",
        {"doctor_id": str(world.sharma)},
        actor=f"patient:{world.rahul}",
    )
    await cancel(services, a)
    await p5.pump()
    assert offers_to(p5, PHONE_B) == []
    assert len(offers_to(p5, PHONE_C)) == 1


async def test_time_window_and_earliest_date_are_respected(
    services: Services, world: World
) -> None:
    p5, wl = setup(services)
    c_id = await third_patient(services)
    a1 = await book(services, world, world.at(0, 9), patient=world.asha)
    a2 = await book(services, world, world.at(1, 17), patient=world.asha)
    b = await book(services, world, world.at(3, 17), patient=world.rahul)
    c = await book(services, world, world.at(4, 17), patient=c_id)
    await join(p5, wl, b, time_window="evening")
    await join(p5, wl, c, earliest_date=world.day1 + timedelta(days=1))
    await p5.pump()
    p5.wa.drain()

    await cancel(services, a1)  # day 0, 09:00: B wants evenings, C not before day 1
    await p5.pump()
    assert p5.templates(templates.WAITLIST_OFFER) == []

    await cancel(services, a2)  # day 1, 17:00: B is first and it is an evening
    await p5.pump()
    assert len(offers_to(p5, PHONE_B)) == 1 and offers_to(p5, PHONE_C) == []


async def test_not_offered_a_slot_later_than_the_current_appointment(
    services: Services, world: World
) -> None:
    p5, wl = setup(services)
    c_id = await third_patient(services)
    b = await book(services, world, world.at(0, 10), patient=world.rahul)
    c = await book(services, world, world.at(4, 17), patient=c_id)
    a = await book(services, world, world.at(1, 9), patient=world.asha)
    await join(p5, wl, b)
    await join(p5, wl, c)
    await p5.pump()
    p5.wa.drain()
    await cancel(services, a)
    await p5.pump()
    assert offers_to(p5, PHONE_B) == [] and len(offers_to(p5, PHONE_C)) == 1


async def test_redelivered_slot_freed_does_not_make_a_second_offer(
    services: Services, world: World
) -> None:
    p5, wl, a, _b, _c = await three_way(services, world)
    await cancel(services, a)
    await p5.pump()
    first = offer_id_of(offers_to(p5, PHONE_B)[0])
    assert await wl.on_slot_freed(world.sharma, world.at(0, 9)) == first
    assert len(p5.templates(templates.WAITLIST_OFFER)) == 1


# --------------------------------------------------------------------------- answers


async def test_double_tap_accept_reschedules_once(services: Services, world: World) -> None:
    p5, wl, a, _b, _c = await three_way(services, world)
    await cancel(services, a)
    await p5.pump()
    offer_id = offer_id_of(offers_to(p5, PHONE_B)[0])
    first, second = await asyncio.gather(
        wl.accept(offer_id, world.rahul), wl.accept(offer_id, world.rahul)
    )
    assert any(r.startswith("Done!") for r in (first, second))
    third = await wl.accept(offer_id, world.rahul)
    assert third == next(r for r in (first, second) if r.startswith("Done!"))
    async with services.sessions() as s:
        rows = list(
            await s.scalars(select(Appointment).where(Appointment.patient_id == world.rahul))
        )
    assert sorted(r.status for r in rows) == sorted(
        [AppointmentStatus.CONFIRMED, AppointmentStatus.RESCHEDULED]
    )
    # Declining after accepting changes nothing either.
    assert (await wl.decline(offer_id, world.rahul)).startswith("Done!")
    assert (await offer_row(services, offer_id)).status == WaitlistOfferStatus.ACCEPTED


async def test_accept_after_expiry_does_nothing_harmful(services: Services, world: World) -> None:
    p5, wl, a, b, c = await three_way(services, world)
    await cancel(services, a)
    await p5.pump()
    b_offer = offer_id_of(offers_to(p5, PHONE_B)[0])

    # Expired by the clock but the job has not run yet: treated as expired, next one offered.
    p5.clock.advance(minutes=10, seconds=1)
    assert await wl.accept(b_offer, world.rahul) == OFFER_EXPIRED_REPLY
    assert (await services.appointments.get_unscoped(b.id)).status == AppointmentStatus.CONFIRMED
    assert (await offer_row(services, b_offer)).status == WaitlistOfferStatus.EXPIRED
    c_offer = offer_id_of(offers_to(p5, PHONE_C)[0])

    # The job then finds nothing to do; a late tap still does nothing.
    await p5.worker().run_once()
    assert await wl.accept(b_offer, world.rahul) == OFFER_EXPIRED_REPLY
    assert (await offer_row(services, c_offer)).status == WaitlistOfferStatus.PENDING

    # C's offer expires through the job; C's late tap must not book the (re-held) slot.
    p5.clock.advance(minutes=10, seconds=1)
    await p5.worker().run_once()
    c_patient = (await services.appointments.get_unscoped(c.id)).patient_id
    assert await wl.accept(c_offer, c_patient) == OFFER_EXPIRED_REPLY
    assert (await services.appointments.get_unscoped(c.id)).slot_start == world.at(4, 17)


async def test_someone_else_cannot_answer_the_offer(services: Services, world: World) -> None:
    p5, wl, a, _b, _c = await three_way(services, world)
    await cancel(services, a)
    await p5.pump()
    offer_id = offer_id_of(offers_to(p5, PHONE_B)[0])
    assert await wl.accept(offer_id, world.asha) == OFFER_GONE_REPLY
    assert await wl.decline(offer_id, world.asha) == OFFER_GONE_REPLY
    assert await wl.accept(new_id(), world.rahul) == OFFER_GONE_REPLY
    assert (await offer_row(services, offer_id)).status == WaitlistOfferStatus.PENDING


async def test_slot_taken_after_lock_lost_tells_patient(services: Services, world: World) -> None:
    p5, wl, a, b, _c = await three_way(services, world)
    await cancel(services, a)
    await p5.pump()
    offer_id = offer_id_of(offers_to(p5, PHONE_B)[0])
    # The hold vanished (e.g. Redis restart) and a chat booking took the slot.
    row = await offer_row(services, offer_id)
    await services.appointments.release(world.sharma, world.at(0, 9), row.lock_token or "")
    await book(services, world, world.at(0, 9), patient=world.asha)
    reply = await wl.accept(offer_id, world.rahul)
    assert "just taken" in reply
    assert (await services.appointments.get_unscoped(b.id)).status == AppointmentStatus.CONFIRMED
    assert (await offer_row(services, offer_id)).status == WaitlistOfferStatus.EXPIRED


# --------------------------------------------------------------------------- entry lifecycle


async def test_entry_expires_when_current_appointment_is_cancelled(
    services: Services, world: World
) -> None:
    p5, _wl, _a, b, _c = await three_way(services, world)
    await cancel(services, b)
    await p5.pump()
    entries = {e.patient_id: e for e in await all_entries(services)}
    assert entries[world.rahul].status == WaitlistEntryStatus.EXPIRED
    assert await services.redis.zscore(zset_key(world.sharma), str(entries[world.rahul].id)) is None
    # B's freed slot (day 3 17:00) went to C, the remaining candidate.
    assert len(offers_to(p5, PHONE_C)) == 1


async def test_entry_with_pending_offer_withdrawn_when_appointment_cancelled(
    services: Services, world: World
) -> None:
    p5, _wl, a, b, _c = await three_way(services, world)
    await cancel(services, a)
    await p5.pump()
    b_offer = offer_id_of(offers_to(p5, PHONE_B)[0])
    await cancel(services, b)
    await p5.pump()
    assert (await offer_row(services, b_offer)).status == WaitlistOfferStatus.EXPIRED
    c_slots = {
        (await offer_row(services, offer_id_of(m))).slot_start for m in offers_to(p5, PHONE_C)
    }
    assert world.at(0, 9) in c_slots  # A's slot moved on to C


async def test_past_appointment_entry_expires_lazily(services: Services, world: World) -> None:
    p5, _wl, a, b, _c = await three_way(services, world)
    async with services.sessions() as s:  # B's appointment is now in the past
        row = await s.get(Appointment, b.id)
        assert row is not None
        row.slot_start = p5.clock.now - timedelta(hours=1)
        await s.commit()
    await cancel(services, a)
    await p5.pump()
    entries = {e.patient_id: e.status for e in await all_entries(services)}
    assert entries[world.rahul] == WaitlistEntryStatus.EXPIRED
    assert offers_to(p5, PHONE_B) == [] and len(offers_to(p5, PHONE_C)) == 1


async def test_join_rules_and_leave(services: Services, world: World) -> None:
    p5, wl = setup(services)
    b = await book(services, world, world.at(3, 17), patient=world.rahul)
    first = await join(p5, wl, b)
    assert await join(p5, wl, b) == first  # idempotent
    with pytest.raises(NotFound):  # not Asha's appointment
        await wl.join(actor_id=world.asha, appointment_id=b.id, hospital_scope=world.hospital_id)
    with pytest.raises(NotFound):  # another hospital's channel
        await wl.join(
            actor_id=world.rahul, appointment_id=b.id, hospital_scope=world.other_hospital_id
        )
    with pytest.raises(ValidationFailed):  # earliest date after the current appointment
        await wl.join(
            actor_id=world.rahul,
            appointment_id=b.id,
            hospital_scope=world.hospital_id,
            earliest_date=world.day1 + timedelta(days=5),
        )
    left = await wl.leave(actor_id=world.rahul, entry_id=first, hospital_scope=world.hospital_id)
    assert left.status == WaitlistEntryStatus.CANCELLED
    assert await services.redis.zcard(zset_key(world.sharma)) == 0
    # Leaving again is a no-op; a cancelled appointment cannot join.
    await wl.leave(actor_id=world.rahul, entry_id=first, hospital_scope=world.hospital_id)
    await cancel(services, b)
    with pytest.raises(InvalidState):
        await wl.join(actor_id=world.rahul, appointment_id=b.id, hospital_scope=None)


async def test_expire_job_waits_while_offer_is_busy(services: Services, world: World) -> None:
    p5, _wl, a, _b, _c = await three_way(services, world)
    await cancel(services, a)
    await p5.pump()
    offer_id = offer_id_of(offers_to(p5, PHONE_B)[0])
    p5.clock.advance(minutes=11)
    await services.redis.set(f"lock:waitlist:offer:{offer_id}", "someone", ex=60)
    outcomes = await p5.worker(backoff_base_s=1).run_once()
    assert [o.status for o in outcomes if o.type == OFFER_EXPIRE_JOB] == [JobStatus.PENDING]
    await services.redis.delete(f"lock:waitlist:offer:{offer_id}")
    p5.clock.advance(seconds=5)
    await p5.worker().run_once()
    assert (await offer_row(services, offer_id)).status == WaitlistOfferStatus.EXPIRED
