"""Patient identity by WhatsApp phone, dependants (family members) and memory consent.

Every phone lookup goes through `PatientService` so a later switch to an encrypted phone column
with a blind index touches only this module (docs/decisions.md, PII at rest)."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.admin.service import audit
from app.db import new_id, utcnow
from app.errors import NotFound, ValidationFailed
from app.patients.models import Patient, PatientRelation

_NON_DIGITS = re.compile(r"\D")

# "my mother" / "mom" / "amma" all resolve to the same relation label.
RELATION_ALIASES: dict[str, str] = {
    "mother": "mother",
    "mom": "mother",
    "mum": "mother",
    "mummy": "mother",
    "maa": "mother",
    "amma": "mother",
    "father": "father",
    "dad": "father",
    "papa": "father",
    "son": "son",
    "daughter": "daughter",
    "wife": "spouse",
    "husband": "spouse",
    "spouse": "spouse",
    "brother": "brother",
    "sister": "sister",
    "grandmother": "grandmother",
    "grandfather": "grandfather",
    "child": "child",
}
SELF_WORDS = frozenset({"me", "myself", "self", "i"})
MAX_DEPENDANTS = 10


def normalize_phone(phone: str) -> str:
    """E.164-style: leading '+' and digits only. WhatsApp sends digits without '+'."""
    digits = _NON_DIGITS.sub("", phone)
    if not 8 <= len(digits) <= 15:
        raise ValidationFailed("That phone number doesn't look right.", detail="bad phone length")
    return f"+{digits}"


def normalize_relation(text: str) -> str | None:
    words = re.findall(r"[a-z]+", text.lower())
    for word in words:
        if word in RELATION_ALIASES:
            return RELATION_ALIASES[word]
    return None


@dataclass(frozen=True)
class PatientView:
    id: uuid.UUID
    name: str | None
    phone: str | None
    dob: date | None
    gender: str | None
    preferred_language: str
    memory_consent: bool | None
    last_inbound_at: datetime | None

    @classmethod
    def of(cls, p: Patient) -> PatientView:
        return cls(
            id=p.id,
            name=p.name,
            phone=p.phone,
            dob=p.dob,
            gender=p.gender,
            preferred_language=p.preferred_language,
            memory_consent=p.memory_consent,
            last_inbound_at=p.last_inbound_at,
        )

    @property
    def first_name(self) -> str:
        return (self.name or "").split(" ")[0] or "there"


@dataclass(frozen=True)
class Dependant:
    patient: PatientView
    relation: str | None


class PatientService:
    """Each public method is one unit of work (opens and commits its own session)."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def get(self, patient_id: uuid.UUID) -> PatientView:
        async with self._sessions() as s:
            row = await s.get(Patient, patient_id)
            if row is None:
                raise NotFound("I couldn't find that person.")
            return PatientView.of(row)

    async def get_by_phone(self, phone: str) -> PatientView | None:
        async with self._sessions() as s:
            row = await s.scalar(select(Patient).where(Patient.phone == normalize_phone(phone)))
            return PatientView.of(row) if row else None

    async def get_or_create_by_phone(self, phone: str) -> tuple[PatientView, bool]:
        """Find the patient for a WhatsApp number, creating one on first contact.

        INSERT .. ON CONFLICT DO NOTHING makes two concurrent first messages from the same
        phone produce one row."""
        normalized = normalize_phone(phone)
        async with self._sessions() as s:
            inserted = await s.scalar(
                insert(Patient)
                .values(id=new_id(), phone=normalized)
                .on_conflict_do_nothing(index_elements=[Patient.phone])
                .returning(Patient.id)
            )
            await s.commit()
            row = await s.scalar(select(Patient).where(Patient.phone == normalized))
            assert row is not None
            return PatientView.of(row), inserted is not None

    async def set_consent(self, patient_id: uuid.UUID, consent: bool) -> None:
        async with self._sessions() as s:
            await s.execute(
                update(Patient).where(Patient.id == patient_id).values(memory_consent=consent)
            )
            await s.commit()

    async def set_name(self, patient_id: uuid.UUID, name: str) -> None:
        async with self._sessions() as s:
            await s.execute(update(Patient).where(Patient.id == patient_id).values(name=name))
            await s.commit()

    async def touch_inbound(self, patient_id: uuid.UUID, at: datetime | None = None) -> None:
        async with self._sessions() as s:
            await s.execute(
                update(Patient)
                .where(Patient.id == patient_id)
                .values(last_inbound_at=at or utcnow())
            )
            await s.commit()

    async def list_dependants(self, guardian_id: uuid.UUID) -> list[Dependant]:
        async with self._sessions() as s:
            rows = await s.execute(
                select(Patient, PatientRelation.relation)
                .join(PatientRelation, PatientRelation.dependant_id == Patient.id)
                .where(PatientRelation.guardian_id == guardian_id)
                .order_by(Patient.created_at)
            )
            return [Dependant(PatientView.of(p), rel) for p, rel in rows.all()]

    async def match_dependants(
        self, guardian_id: uuid.UUID, relation_or_name: str
    ) -> list[Dependant]:
        """Dependants matching a relation word ("my mom") or whole name words ("Sunita").

        Whole-word matching only, so "Raj" never matches "Rajesh"; the caller asks the patient
        to choose when more than one matches."""
        relation = normalize_relation(relation_or_name)
        words = set(re.findall(r"[a-z]+", relation_or_name.lower()))
        out = []
        for dep in await self.list_dependants(guardian_id):
            name_words = set(re.findall(r"[a-z]+", (dep.patient.name or "").lower()))
            if (relation and dep.relation == relation) or (name_words and name_words & words):
                out.append(dep)
        return out

    async def find_dependant(
        self, guardian_id: uuid.UUID, relation_or_name: str
    ) -> Dependant | None:
        """The single matching dependant, or None when there is no match or it is ambiguous."""
        matches = await self.match_dependants(guardian_id, relation_or_name)
        return matches[0] if len(matches) == 1 else None

    async def add_dependant(
        self,
        guardian_id: uuid.UUID,
        *,
        name: str,
        relation: str | None,
        dob: date | None = None,
        gender: str | None = None,
    ) -> Dependant:
        name = name.strip()
        if not name or len(name) > 120:
            raise ValidationFailed("Please tell me the person's name.")
        async with self._sessions() as s:
            guardian = await s.get(Patient, guardian_id)
            if guardian is None:
                raise NotFound()
            existing = await s.scalar(
                select(func.count())
                .select_from(PatientRelation)
                .where(PatientRelation.guardian_id == guardian_id)
            )
            if (existing or 0) >= MAX_DEPENDANTS:
                raise ValidationFailed(
                    "You already have the maximum number of family members. A colleague can help."
                )
            dep = Patient(
                id=new_id(),
                phone=None,
                name=name,
                dob=dob,
                gender=gender,
                preferred_language=guardian.preferred_language,
            )
            s.add(dep)
            await s.flush()
            s.add(PatientRelation(guardian_id=guardian_id, dependant_id=dep.id, relation=relation))
            audit(
                s,
                actor=f"patient:{guardian_id}",
                action="dependant.created",
                entity="patient",
                entity_id=str(dep.id),
                payload={"relation": relation},
            )
            await s.commit()
            return Dependant(PatientView.of(dep), relation)

    async def can_act_for(self, actor_id: uuid.UUID, patient_id: uuid.UUID) -> bool:
        if actor_id == patient_id:
            return True
        async with self._sessions() as s:
            rel = await s.get(PatientRelation, (actor_id, patient_id))
            return rel is not None

    async def family_ids(self, actor_id: uuid.UUID) -> list[uuid.UUID]:
        """The actor plus every dependant they manage."""
        return [actor_id] + [d.patient.id for d in await self.list_dependants(actor_id)]

    async def guardians_of(self, patient_id: uuid.UUID) -> list[uuid.UUID]:
        async with self._sessions() as s:
            rows = await s.scalars(
                select(PatientRelation.guardian_id).where(
                    PatientRelation.dependant_id == patient_id
                )
            )
            return list(rows)
