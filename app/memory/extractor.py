"""LLM memory extraction on `conversation.ended` (PRD 6.2, write path 2).

The small model reads the conversation transcript (from `message_log`) and the current profile
and returns lasting preferences and free-text notes as JSON. Everything it returns is validated
like a tool call: known keys only, no clinical data, consent required. An item marked explicit
is stored as EXPLICIT only if its quote appears verbatim in something the patient wrote;
otherwise it is a 0.6 inference."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta
from typing import Any

import structlog
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.window import message_text
from app.channel.message_log import MessageLogger
from app.errors import DomainError
from app.events.envelope import EventEnvelope
from app.memory.keys import PROFILE_KEYS, is_clinical
from app.memory.service import MemoryService

log = structlog.get_logger(__name__)

EXTRACTED_CONFIDENCE = 0.6
NOTE_CONFIDENCE = 0.7
MAX_ITEMS = 10

EXTRACT_PROMPT = """Extract LASTING preferences of the patient who is writing (not of family
members they book for) from this WhatsApp conversation with a hospital appointment assistant.
Ignore one-off requests ("tomorrow at 5" is not a preference;
"evenings always suit me" is). Never include symptoms, diagnoses, medicines, test results or
any clinical fact.

Allowed keys by category:
{keys}

Current profile (do not repeat unchanged items):
{profile}

Transcript:
{transcript}

Reply with JSON only:
{{"preferences": [{{"category": "...", "key": "...", "value": ...,
  "scope": {{}} or {{"specialty": "..."}}, "explicit": true/false,
  "quote": "the patient's exact words"}}],
 "notes": ["short non-clinical fact, e.g. uses a wheelchair"]}}"""


class ExtractedPreference(BaseModel):
    category: str
    key: str
    value: Any
    scope: dict[str, Any] = Field(default_factory=dict)
    explicit: bool = False
    quote: str = ""


class Extraction(BaseModel):
    preferences: list[ExtractedPreference] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


MIN_QUOTE_WORDS = 3


def parse_extraction(text: str) -> Extraction | None:
    """Tolerant parse: one malformed item is dropped, the valid ones are kept."""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.S)
    match = re.search(r"\{.*\}", cleaned, flags=re.S)
    if not match:
        return None
    try:
        raw = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    prefs, notes = raw.get("preferences", []), raw.get("notes", [])
    if not isinstance(prefs, list) or not isinstance(notes, list):
        return None
    out = Extraction()
    for item in prefs:
        try:
            out.preferences.append(ExtractedPreference.model_validate(item))
        except ValidationError:
            continue
    out.notes = [n for n in notes if isinstance(n, str)]
    return out


def _norm(s: str) -> str:
    return " ".join(s.lower().split())


class MemoryExtractor:
    consumer = "memory-extractor"

    def __init__(self, llm: Any, memory: MemoryService, message_log: MessageLogger) -> None:
        self._llm = llm
        self._memory = memory
        self._log = message_log

    async def handle(self, env: EventEnvelope, session: AsyncSession) -> None:
        p = env.payload
        patient_id = uuid.UUID(p["patient_id"])
        if p.get("about_others"):
            # The conversation was (partly) about a family member. Their preferences must not
            # land in the WhatsApp user's own profile; the in-turn tool handles them.
            return
        if not await self._memory.has_consent(patient_id):
            return
        until = env.occurred_at
        since = _parse_time(p.get("started_at")) or until - timedelta(hours=24)
        forgotten = await self._memory.last_forget_at(patient_id)
        if forgotten is not None and forgotten > since:
            since = forgotten  # never re-learn from messages sent before a "forget"
        lines = await self._log.transcript(p["channel_id"], p["phone"], since, until)
        patient_said = [t for d, t in lines if d == "inbound"]
        if not patient_said:
            return
        transcript = "\n".join(
            f"{'Patient' if d == 'inbound' else 'Assistant'}: {t}" for d, t in lines
        )[-12000:]
        current = await self._memory.list_preferences(patient_id)
        prompt = EXTRACT_PROMPT.format(
            keys="\n".join(f"- {c}: {', '.join(sorted(k))}" for c, k in PROFILE_KEYS.items()),
            profile="\n".join(f"- {c.label}" for c in current) or "- none",
            transcript=transcript,
        )
        # JSON mode where the provider supports it; parse_extraction still tolerates prose.
        model = self._llm.bind(response_format={"type": "json_object"})
        result = await model.ainvoke([HumanMessage(content=prompt)])
        extraction = parse_extraction(message_text(result))
        if extraction is None:
            log.warning("memory_extraction_unparseable", event_id=str(env.event_id))
            return
        said = _norm(" \n ".join(patient_said))
        for item in extraction.preferences[:MAX_ITEMS]:
            quote = _norm(item.quote)
            quote_ok = len(quote.split()) >= MIN_QUOTE_WORDS and quote in said
            try:
                if item.explicit and quote_ok:
                    await self._memory.set_explicit(
                        patient_id,
                        item.category,
                        item.key,
                        item.value,
                        item.scope,
                        actor="system:extractor",
                        thread=p.get("thread_id"),
                        reason="stated in conversation",
                        session=session,
                        keep_explicit=True,  # an extraction never replaces the patient's choice
                    )
                else:
                    await self._memory.apply_inferred(
                        patient_id,
                        item.category,
                        item.key,
                        item.value,
                        item.scope,
                        EXTRACTED_CONFIDENCE,
                        reason="extracted from conversation",
                        thread=p.get("thread_id"),
                        session=session,
                    )
            except DomainError as exc:
                log.info("extracted_item_rejected", key=item.key, reason=type(exc).__name__)
        for note in extraction.notes[:MAX_ITEMS]:
            if isinstance(note, str) and not is_clinical(note):
                await self._memory.add_note(
                    patient_id, note, confidence=NOTE_CONFIDENCE, session=session
                )


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None
