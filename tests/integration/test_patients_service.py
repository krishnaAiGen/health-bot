"""PatientService: identity by phone, dependants, consent (FR-1, FR-8)."""

from __future__ import annotations

import asyncio

from sqlalchemy import func, select

from app.patients.models import Patient
from tests.helpers import PHONE_A, Services, World


async def test_first_contact_creates_patient_without_consent(services: Services) -> None:
    p, created = await services.patients.get_or_create_by_phone("91 98111 22233")
    assert created
    assert p.phone == "+919811122233"
    assert p.memory_consent is None
    again, created_again = await services.patients.get_or_create_by_phone("+919811122233")
    assert again.id == p.id and not created_again


async def test_concurrent_first_messages_create_one_row(services: Services) -> None:
    results = await asyncio.gather(
        *[services.patients.get_or_create_by_phone("+919811100000") for _ in range(5)]
    )
    assert len({r[0].id for r in results}) == 1
    assert sum(1 for _, created in results if created) == 1
    async with services.sessions() as s:
        n = await s.scalar(select(func.count()).select_from(Patient))
    assert n == 1


async def test_consent_and_last_inbound(services: Services, world: World) -> None:
    await services.patients.set_consent(world.asha, True)
    await services.patients.touch_inbound(world.asha)
    p = await services.patients.get(world.asha)
    assert p.memory_consent is True
    assert p.last_inbound_at is not None


async def test_dependants_resolve_by_relation_or_name(services: Services, world: World) -> None:
    dep = await services.patients.add_dependant(world.asha, name="Sunita Verma", relation="mother")
    assert dep.patient.phone is None
    assert (
        await services.patients.find_dependant(world.asha, "my mom")
    ).patient.id == dep.patient.id  # type: ignore[union-attr]
    assert (
        await services.patients.find_dependant(world.asha, "Sunita")
    ).patient.id == dep.patient.id  # type: ignore[union-attr]
    assert await services.patients.find_dependant(world.asha, "my father") is None
    assert await services.patients.can_act_for(world.asha, dep.patient.id)
    assert not await services.patients.can_act_for(world.rahul, dep.patient.id)
    assert await services.patients.family_ids(world.asha) == [world.asha, dep.patient.id]
    assert await services.patients.guardians_of(dep.patient.id) == [world.asha]


async def test_get_by_phone_normalizes(services: Services, world: World) -> None:
    p = await services.patients.get_by_phone(PHONE_A.replace("+", ""))
    assert p is not None and p.id == world.asha


async def test_dependant_matching_is_whole_word_and_reports_ambiguity(
    services: Services, world: World
) -> None:
    await services.patients.add_dependant(world.asha, name="Raj Verma", relation="son")
    await services.patients.add_dependant(world.asha, name="Rajesh Verma", relation="brother")
    raj = await services.patients.find_dependant(world.asha, "book for Raj")
    assert raj is not None and raj.patient.name == "Raj Verma"
    assert await services.patients.find_dependant(world.asha, "Verma") is None  # ambiguous
    assert len(await services.patients.match_dependants(world.asha, "Verma")) == 2
