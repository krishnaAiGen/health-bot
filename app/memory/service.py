"""Memory service: personalization profile + semantic notes (PRD 6).

Every long-term write goes through the consent gate. Writes accept an optional session so an
event consumer's writes commit in the same transaction as its `processed_events` marker."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.admin.models import AuditLog
from app.admin.service import audit
from app.appointments.ranking import PrefEntry, Profile
from app.db import new_id, utcnow
from app.errors import ConsentRequired, NotFound, ValidationFailed
from app.hospitals.service import Directory
from app.memory import keys, merge
from app.memory.models import (
    MemoryNote,
    PatientPreference,
    PatientPreferenceHistory,
    PreferenceSource,
)
from app.patients.service import PatientService
from app.scheduler.models import JobStatus, ScheduledJob

log = structlog.get_logger(__name__)

NOTE_THRESHOLD = 0.75  # PRD 6.4: cosine similarity for prompt notes
NOTE_DEDUPE = 0.92  # a new note this close to an existing one refreshes it instead
NOTE_TOP_K = 5
CONVERSATION_ENDED_JOB = "conversation.ended"


class _LostRace(Exception):
    pass


@dataclass(frozen=True)
class PreferenceView:
    id: uuid.UUID
    patient_id: uuid.UUID
    category: str
    key: str
    value: Any
    scope: dict[str, Any]
    source: PreferenceSource
    confidence: float  # effective (decayed)
    evidence_count: int

    @property
    def label(self) -> str:
        return keys.describe(self.key, self.value, self.scope)

    def as_prompt(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "value": self.value,
            "scope": self.scope,
            "source": self.source.value,
            "confidence": round(self.confidence, 2),
        }


def _last_reinforced(p: PatientPreference) -> datetime:
    return p.last_confirmed_at or p.updated_at or p.created_at


def _view(p: PatientPreference, now: datetime) -> PreferenceView:
    return PreferenceView(
        id=p.id,
        patient_id=p.patient_id,
        category=p.category,
        key=p.key,
        value=p.value,
        scope=dict(p.scope or {}),
        source=p.source,
        confidence=merge.decayed(p.confidence, _last_reinforced(p), now),
        evidence_count=p.evidence_count,
    )


class MemoryService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        embeddings: Any,
        *,
        patients: PatientService | None = None,
        directory: Directory | None = None,
    ) -> None:
        self._sessions = sessions
        self._embeddings = embeddings
        self._patients = patients or PatientService(sessions)
        self._directory = directory or Directory(sessions)

    @asynccontextmanager
    async def _uow(self, session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
        if session is not None:
            yield session  # the caller commits
            return
        async with self._sessions() as s:
            yield s
            await s.commit()

    # ------------------------------------------------------------------ consent

    async def has_consent(self, patient_id: uuid.UUID) -> bool:
        """The patient's own answer; a dependant without WhatsApp follows their guardians'."""
        try:
            p = await self._patients.get(patient_id)
        except NotFound:
            return False
        if p.memory_consent is not None:
            return p.memory_consent
        if p.phone is None:
            # Every guardian must have said yes: one guardian's refusal is not overridden.
            guardians = await self._patients.guardians_of(patient_id)
            answers = [(await self._patients.get(g)).memory_consent for g in guardians]
            return bool(answers) and all(a is True for a in answers)
        return False

    async def _require_consent(self, patient_id: uuid.UUID) -> None:
        if not await self.has_consent(patient_id):
            raise ConsentRequired()

    # ------------------------------------------------------------------ reads

    async def list_preferences(
        self,
        patient_id: uuid.UUID,
        *,
        min_confidence: float = merge.MIN_READ_CONFIDENCE,
        now: datetime | None = None,
    ) -> list[PreferenceView]:
        if not await self.has_consent(patient_id):
            return []
        now = now or utcnow()
        async with self._sessions() as s:
            rows = await s.scalars(
                select(PatientPreference)
                .where(PatientPreference.patient_id == patient_id)
                .order_by(PatientPreference.category, PatientPreference.key)
            )
            views = [_view(r, now) for r in rows]
        return [v for v in views if v.confidence >= min_confidence]

    async def prompt_profile(self, patient_id: uuid.UUID) -> list[dict[str, Any]]:
        """PRD 6.4: entries with confidence >= 0.6, labelled with their scope."""
        prefs = await self.list_preferences(patient_id, min_confidence=merge.PROMPT_CONFIDENCE)
        return [p.as_prompt() for p in prefs]

    async def ranking_profile(self, patient_id: uuid.UUID) -> Profile:
        prefs = await self.list_preferences(patient_id)
        return Profile(PrefEntry(p.key, p.value, p.confidence, p.scope) for p in prefs)

    async def patients_with_preference(self, key: str) -> list[uuid.UUID]:
        """Patients holding a preference key (e.g. follow-up scans). Consent and confidence
        are still checked per patient by `list_preferences`."""
        async with self._sessions() as s:
            rows = await s.scalars(
                select(PatientPreference.patient_id).where(PatientPreference.key == key).distinct()
            )
            return list(rows)

    async def list_notes(self, patient_id: uuid.UUID) -> list[str]:
        if not await self.has_consent(patient_id):
            return []
        async with self._sessions() as s:
            rows = await s.scalars(
                select(MemoryNote.text)
                .where(MemoryNote.patient_id == patient_id)
                .order_by(MemoryNote.created_at)
            )
            return list(rows)

    async def relevant_notes(
        self,
        patient_id: uuid.UUID,
        text: str,
        *,
        k: int = NOTE_TOP_K,
        threshold: float = NOTE_THRESHOLD,
    ) -> list[str]:
        if not text.strip() or not await self.has_consent(patient_id):
            return []
        try:
            vec = await self._embeddings.aembed_query(text)
        except Exception:
            log.warning("embedding_failed_skipping_notes")
            return []
        now = utcnow()
        async with self._sessions() as s:
            distance = MemoryNote.embedding.cosine_distance(vec)
            rows = (
                await s.execute(
                    select(MemoryNote, distance.label("d"))
                    .where(MemoryNote.patient_id == patient_id, MemoryNote.embedding.is_not(None))
                    .order_by(distance)
                    .limit(k)
                )
            ).all()
            out: list[str] = []
            for note, d in rows:
                conf = merge.decayed(
                    0.7 if note.confidence is None else note.confidence,
                    note.last_used_at or note.created_at,
                    now,
                )
                if 1 - float(d) >= threshold and conf >= merge.MIN_READ_CONFIDENCE:
                    note.last_used_at = now
                    out.append(note.text)
            await s.commit()
        return out

    # ------------------------------------------------------------------ writes

    async def _check_entities(self, key: str, value: Any) -> Any:
        """Doctor / hospital ids must exist; the doctor's name is filled in for display."""
        if key in ("preferred_doctor", "avoided_doctor"):
            doctor = await self._directory.get_doctor(uuid.UUID(value["doctor_id"]))
            return {"doctor_id": str(doctor.id), "name": doctor.name}
        if key == "preferred_hospital":
            h = await self._directory.get_hospital(uuid.UUID(value["hospital_id"]))
            return {"hospital_id": str(h.id), "name": h.name}
        return value

    async def _apply(
        self,
        patient_id: uuid.UUID,
        category: str,
        key: str,
        value: Any,
        scope: Any,
        incoming_source: PreferenceSource,
        confidence: float,
        *,
        reason: str,
        thread: str | None,
        actor: str,
        session: AsyncSession | None,
        insert_only: bool = False,
        keep_explicit: bool = False,
    ) -> merge.Decision:
        await self._require_consent(patient_id)
        category, value, scope = keys.validate(category, key, value, scope)
        value = await self._check_entities(key, value)
        for _attempt in range(3):
            try:
                return await self._merge_write(
                    patient_id,
                    category,
                    key,
                    value,
                    scope,
                    incoming_source,
                    confidence,
                    reason=reason,
                    thread=thread,
                    actor=actor,
                    session=session,
                    insert_only=insert_only,
                    keep_explicit=keep_explicit,
                )
            except _LostRace:
                continue
        raise _LostRace

    async def _merge_write(
        self,
        patient_id: uuid.UUID,
        category: str,
        key: str,
        value: Any,
        scope: dict[str, str],
        incoming_source: PreferenceSource,
        confidence: float,
        *,
        reason: str,
        thread: str | None,
        actor: str,
        session: AsyncSession | None,
        insert_only: bool,
        keep_explicit: bool,
    ) -> merge.Decision:
        now = utcnow()
        async with self._uow(session) as s:
            row = await s.scalar(
                select(PatientPreference)
                .where(
                    PatientPreference.patient_id == patient_id,
                    PatientPreference.category == category,
                    PatientPreference.key == key,
                    PatientPreference.scope == scope,
                )
                .with_for_update()
            )
            current = (
                merge.Current(
                    row.value,
                    row.source,
                    merge.decayed(row.confidence, _last_reinforced(row), now),
                    row.evidence_count,
                )
                if row
                else None
            )
            decision = merge.merge(current, merge.Incoming(value, incoming_source, confidence))
            if current is not None and insert_only:
                decision = merge.Decision(merge.Action.SKIP)
            if (
                keep_explicit
                and current is not None
                and current.source == PreferenceSource.EXPLICIT
                and not merge.same_value(current.value, value)
            ):
                decision = merge.Decision(merge.Action.SKIP)  # only the patient overrides that
            if decision.action == merge.Action.SKIP:
                return decision
            old_value = row.value if row else None
            if row is None:
                pref_id = new_id()
                inserted = await s.scalar(
                    insert(PatientPreference)
                    .values(
                        id=pref_id,
                        patient_id=patient_id,
                        category=category,
                        key=key,
                        value=decision.value,
                        scope=scope,
                        source=decision.source,
                        confidence=decision.confidence,
                        evidence_count=decision.evidence_count,
                        last_confirmed_at=now,
                    )
                    .on_conflict_do_nothing(constraint="uq_patient_preference")
                    .returning(PatientPreference.id)
                )
                if inserted is None:
                    raise _LostRace  # a concurrent writer inserted it first: merge again
            else:
                pref_id = row.id
                row.value = decision.value
                row.source = decision.source or row.source
                row.confidence = decision.confidence
                row.evidence_count = decision.evidence_count
                row.last_confirmed_at = now
            if decision.writes_history:
                s.add(
                    PatientPreferenceHistory(
                        id=new_id(),
                        preference_id=pref_id,
                        patient_id=patient_id,
                        old_value=old_value,
                        new_value=decision.value,
                        reason=reason,
                        conversation_thread=thread,
                    )
                )
                audit(
                    s,
                    actor=actor,
                    action=f"preference.{decision.action.value}",
                    entity="patient_preference",
                    entity_id=str(pref_id),
                    payload={
                        "patient_id": str(patient_id),
                        "key": key,
                        "scope": scope,
                        "source": (decision.source or incoming_source).value,
                    },
                )
        return decision

    async def set_explicit(
        self,
        patient_id: uuid.UUID,
        category: str,
        key: str,
        value: Any,
        scope: Any = None,
        *,
        actor: str,
        thread: str | None = None,
        reason: str = "patient stated",
        session: AsyncSession | None = None,
        keep_explicit: bool = False,
    ) -> merge.Decision:
        return await self._apply(
            patient_id,
            category,
            key,
            value,
            scope,
            PreferenceSource.EXPLICIT,
            1.0,
            reason=reason,
            thread=thread,
            actor=actor,
            session=session,
            keep_explicit=keep_explicit,
        )

    async def apply_inferred(
        self,
        patient_id: uuid.UUID,
        category: str,
        key: str,
        value: Any,
        scope: Any,
        confidence: float,
        *,
        reason: str,
        thread: str | None = None,
        session: AsyncSession | None = None,
        insert_only: bool = False,
    ) -> merge.Decision:
        return await self._apply(
            patient_id,
            category,
            key,
            value,
            scope,
            PreferenceSource.INFERRED,
            confidence,
            reason=reason,
            thread=thread,
            actor="system:inference",
            session=session,
            insert_only=insert_only,
        )

    async def add_note(
        self,
        patient_id: uuid.UUID,
        text: str,
        *,
        confidence: float = 0.7,
        session: AsyncSession | None = None,
    ) -> bool:
        """Free-text fact ('uses a wheelchair'). Returns False when it was refused or merged."""
        await self._require_consent(patient_id)
        text = " ".join(text.split())[:200]
        if not text or keys.is_clinical(text) or keys.looks_like_instruction(text):
            return False
        vec = await self._embeddings.aembed_query(text)
        now = utcnow()
        async with self._uow(session) as s:
            distance = MemoryNote.embedding.cosine_distance(vec)
            nearest = (
                await s.execute(
                    select(MemoryNote, distance.label("d"))
                    .where(MemoryNote.patient_id == patient_id)
                    .order_by(distance)
                    .limit(1)
                )
            ).first()
            if nearest is not None and 1 - float(nearest[1]) >= NOTE_DEDUPE:
                nearest[0].last_used_at = now
                return False
            note = MemoryNote(
                id=new_id(),
                patient_id=patient_id,
                text=text,
                embedding=vec,
                confidence=confidence,
                last_used_at=now,
            )
            s.add(note)
            audit(
                s,
                actor="system:memory",
                action="note.added",
                entity="memory_note",
                entity_id=str(note.id),
                payload={"patient_id": str(patient_id)},
            )
        return True

    # ------------------------------------------------------------------ forget (FR-13)

    async def get_preference(self, preference_id: uuid.UUID) -> PreferenceView | None:
        async with self._sessions() as s:
            row = await s.get(PatientPreference, preference_id)
            return _view(row, utcnow()) if row else None

    async def forget(
        self,
        patient_id: uuid.UUID,
        scope: str,
        *,
        actor: str,
        thread: str | None = None,
    ) -> dict[str, int]:
        """scope: 'preference:<id>' | 'all_preferences' | 'everything'.

        Erasure removes the values everywhere memory keeps them: the preference rows, their
        history rows (old/new values are memory too) and, for 'everything', notes with their
        embeddings. A value-free history marker and an audit row record that it happened. Any
        pending conversation extraction is cancelled and later extraction ignores messages
        sent before the forget, so a transcript cannot bring the data back."""
        async with self._sessions() as s:
            counts = {"preferences": 0, "notes": 0}
            if scope.startswith("preference:"):
                try:
                    pref_id = uuid.UUID(scope.split(":", 1)[1])
                except ValueError as exc:
                    raise ValidationFailed("Use a preference id from get_my_preferences.") from exc
                row = await s.get(PatientPreference, pref_id)
                if row is None or row.patient_id != patient_id:
                    raise NotFound("I couldn't find that preference.")
                await s.execute(
                    delete(PatientPreferenceHistory).where(
                        PatientPreferenceHistory.preference_id == pref_id
                    )
                )
                marker_pref: uuid.UUID | None = row.id
                await s.delete(row)
                counts["preferences"] = 1
                reason = "forgotten by patient"
            elif scope in ("all_preferences", "everything"):
                result = await s.execute(
                    delete(PatientPreference).where(PatientPreference.patient_id == patient_id)
                )
                counts["preferences"] = int(result.rowcount or 0)  # type: ignore[attr-defined]  # DML Result has rowcount
                await s.execute(
                    delete(PatientPreferenceHistory).where(
                        PatientPreferenceHistory.patient_id == patient_id
                    )
                )
                if scope == "everything":
                    notes = await s.execute(
                        delete(MemoryNote).where(MemoryNote.patient_id == patient_id)
                    )
                    counts["notes"] = int(notes.rowcount or 0)  # type: ignore[attr-defined]  # see above
                marker_pref = None
                reason = f"{scope.replace('_', ' ')} forgotten by patient"
            else:
                raise ValidationFailed(
                    "scope must be preference:<id>, all_preferences or everything."
                )
            s.add(
                PatientPreferenceHistory(
                    id=new_id(),
                    preference_id=marker_pref,
                    patient_id=patient_id,
                    old_value=None,
                    new_value=None,
                    reason=reason,
                    conversation_thread=thread,
                )
            )
            await self._cancel_pending_extraction(s, patient_id)
            audit(
                s,
                actor=actor,
                action="memory.forget",
                entity="patient",
                entity_id=str(patient_id),
                payload={"scope": scope.split(":", 1)[0], **counts},
            )
            await s.commit()
        return counts

    async def _cancel_pending_extraction(self, s: AsyncSession, patient_id: uuid.UUID) -> None:
        await s.execute(
            update(ScheduledJob)
            .where(
                ScheduledJob.type == CONVERSATION_ENDED_JOB,
                ScheduledJob.status == JobStatus.PENDING,
                ScheduledJob.payload["patient_id"].astext == str(patient_id),
            )
            .values(status=JobStatus.CANCELLED)
        )

    async def last_forget_at(self, patient_id: uuid.UUID) -> datetime | None:
        """When the patient last asked to forget anything (from the audit trail)."""
        async with self._sessions() as s:
            at = await s.scalar(
                select(func.max(AuditLog.at)).where(
                    AuditLog.action.in_(("memory.forget", "memory.consent_withdrawn")),
                    AuditLog.entity == "patient",
                    AuditLog.entity_id == str(patient_id),
                )
            )
            return at

    async def withdraw_consent(self, patient_id: uuid.UUID, *, actor: str) -> dict[str, int]:
        """DPDP: withdrawing consent stops processing and erases what was kept, for the patient
        and the dependants whose memory followed their consent."""
        counts = {"preferences": 0, "notes": 0}
        subjects = [patient_id] + [
            d.patient.id
            for d in await self._patients.list_dependants(patient_id)
            if d.patient.phone is None and d.patient.memory_consent is None
        ]
        for subject in subjects:
            got = await self.forget(subject, "everything", actor=actor)
            counts = {k: counts[k] + got[k] for k in counts}
        async with self._sessions() as s:
            audit(
                s,
                actor=actor,
                action="memory.consent_withdrawn",
                entity="patient",
                entity_id=str(patient_id),
                payload=counts,
            )
            await s.commit()
        return counts

    async def audit_read(self, patient_id: uuid.UUID, *, actor: str) -> None:
        async with self._sessions() as s:
            audit(s, actor=actor, action="memory.read", entity="patient", entity_id=str(patient_id))
            await s.commit()

    # ------------------------------------------------------------------ conversation end

    async def schedule_conversation_end(
        self,
        *,
        patient_id: uuid.UUID,
        thread_id: str,
        channel_id: str,
        phone: str,
        started_at: str | None,
        idle_s: int | None = None,
        about_others: bool = False,
    ) -> None:
        """Debounced `conversation.ended` (PRD 4.1): one pending job per thread, pushed back to
        `now + CONVERSATION_IDLE_S` on every turn. The scheduler (phase 5) runs it."""
        if not await self.has_consent(patient_id):
            return
        if idle_s is None:
            from app.config import get_settings

            idle_s = get_settings().conversation_idle_s
        run_at = utcnow() + timedelta(seconds=idle_s)
        payload = {
            "patient_id": str(patient_id),
            "thread_id": thread_id,
            "channel_id": channel_id,
            "phone": phone,
            "started_at": started_at,
            "about_others": about_others,
        }
        async with self._sessions() as s:
            stmt = insert(ScheduledJob).values(
                id=new_id(),
                type=CONVERSATION_ENDED_JOB,
                payload=payload,
                run_at=run_at,
                status=JobStatus.PENDING,
                dedupe_key=f"conv_end:{thread_id}",
            )
            await s.execute(
                stmt.on_conflict_do_update(
                    index_elements=[ScheduledJob.dedupe_key],
                    set_={
                        "run_at": run_at,
                        "payload": payload,
                        "status": JobStatus.PENDING,
                        "attempts": 0,
                    },
                )
            )
            await s.commit()
