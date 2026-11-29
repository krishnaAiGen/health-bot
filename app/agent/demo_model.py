"""Offline stand-in for the LLM so `python -m app.cli chat` works without OPENROUTER_API_KEY.

It understands a handful of phrasings and drives the same tools the real model would. It is a
demo and smoke-test aid only; production always uses the configured model (app/agent/llm.py)."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.db import new_id
from app.hospitals.service import SPECIALTY_SYNONYMS
from app.patients.service import RELATION_ALIASES

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
TZ = ZoneInfo("Asia/Kolkata")


def _call(name: str, args: dict[str, Any], tag: str = "") -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {"name": name, "args": args, "id": f"call_{tag}{new_id().hex[:8]}", "type": "tool_call"}
        ],
    )


def _date_in(text: str, today: date) -> date:
    t = text.lower()
    if "day after tomorrow" in t:
        return today + timedelta(days=2)
    if "tomorrow" in t or "kal" in t.split():
        return today + timedelta(days=1)
    for i, name in enumerate(WEEKDAYS):
        if name in t or name[:3] in t.split():
            return today + timedelta(days=(i - today.weekday()) % 7 or 7)
    return today + timedelta(days=1)


def _time_of_day(text: str) -> str | None:
    for word in ("morning", "afternoon", "evening"):
        if word in text.lower():
            return word
    return None


def _specialty(text: str) -> str | None:
    t = text.lower()
    for word, spec in sorted(SPECIALTY_SYNONYMS.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(word)}\b", t):
            return spec
    return None


def _relation(text: str) -> str | None:
    for word in re.findall(r"[a-z]+", text.lower()):
        if word in RELATION_ALIASES:
            return str(word)
    return None


class DemoChatModel(BaseChatModel):
    @property
    def _llm_type(self) -> str:
        return "demo-rules"

    def bind_tools(self, tools: Any, **kwargs: Any) -> DemoChatModel:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        if (
            messages
            and isinstance(messages[0], HumanMessage)
            and "running summary" in str(messages[0].content)
        ):
            reply: AIMessage = AIMessage(content="Earlier: the patient discussed appointments.")
        else:
            reply = self._decide(messages[1:])
        return ChatResult(generations=[ChatGeneration(message=reply)])

    # ------------------------------------------------------------------ policy

    def _decide(self, convo: list[BaseMessage]) -> AIMessage:
        today = datetime.now(TZ).date()
        humans = [m for m in convo if isinstance(m, HumanMessage)]
        last_human = str(humans[-1].content) if humans else ""
        last = convo[-1] if convo else None
        if isinstance(last, ToolMessage):
            return self._after_tool(convo, last, last_human, today)
        return self._on_text(convo, last_human, today)

    def _calls_by_id(self, convo: list[BaseMessage]) -> dict[str, dict[str, Any]]:
        return {
            str(c["id"]): dict(c) for m in convo if isinstance(m, AIMessage) for c in m.tool_calls
        }

    def _last_result(
        self, convo: list[BaseMessage], name: str
    ) -> tuple[dict[str, Any], str] | None:
        calls = self._calls_by_id(convo)
        for m in reversed(convo):
            if isinstance(m, ToolMessage) and calls.get(m.tool_call_id, {}).get("name") == name:
                try:
                    return json.loads(str(m.content)), m.tool_call_id
                except json.JSONDecodeError:
                    return None  # an older result the window shortened
        return None

    def _on_text(self, convo: list[BaseMessage], text: str, today: date) -> AIMessage:
        t = text.lower().strip()
        if re.fullmatch(r"[1-9]", t):
            n = int(t) - 1
            slots = self._last_result(convo, "get_available_slots")
            appts = self._last_result(convo, "list_my_appointments")
            if (
                appts
                and (not slots or self._newer(convo, appts[1], slots[1]))
                and "cancel" in appts[1]
            ):
                items = appts[0].get("appointments", [])
                if n < len(items):
                    return _call(
                        "cancel_appointment", {"appointment_id": items[n]["appointment_id"]}
                    )
            if slots and n < len(slots[0].get("slots", [])):
                chosen = slots[0]["slots"][n]["slot_id"]
                m = re.match(r"call_resched_([0-9a-f-]{36})_", slots[1])
                if m:
                    return _call(
                        "reschedule_appointment",
                        {"appointment_id": m.group(1), "new_slot_id": chosen},
                    )
                return _call("book_appointment", {"slot_id": chosen})
            return AIMessage(content="Sorry, which option did you mean?")
        if any(w in t for w in ("human", "agent", "real person", "talk to someone")):
            return _call("handoff_to_human", {"reason": "patient asked for a person"})
        if t.startswith("forget") or "delete my data" in t:
            scope = "everything" if ("everything" in t or "data" in t) else "all_preferences"
            return _call("forget_my_data", {"scope": scope})
        if "what do you remember" in t or "my preferences" in t:
            return _call("get_my_preferences", {})
        if "always" in t and "dr" in t:
            name = re.search(r"dr\.?\s+([a-z]+)", t)
            return _call("search_doctors", {"name": name.group(1) if name else ""}, "pref_")
        if "cancel" in t:
            return _call("list_my_appointments", {}, "cancel_")
        if any(w in t for w in ("reschedul", "move my", "change my appointment", "postpone")):
            return _call("list_my_appointments", {}, "reschedlist_")
        if "appointments" in t or "upcoming" in t:
            return _call("list_my_appointments", {})
        rel = _relation(t)
        if rel and any(w in t for w in ("for my", "for mom", "for dad")):
            return _call("select_family_member", {"relation_or_name": rel})
        prev_ai = next((m for m in reversed(convo[:-1]) if isinstance(m, AIMessage)), None)
        if prev_ai is not None and "full name" in str(prev_ai.content):
            rel = next(
                (
                    _relation(str(h.content))
                    for h in reversed(convo)
                    if isinstance(h, HumanMessage) and _relation(str(h.content))
                ),
                "family",
            )
            return _call(
                "select_family_member",
                {"relation_or_name": rel or "family", "name": text.strip().title()},
            )
        if "myself" in t or "for me" in t:
            return _call("select_family_member", {"relation_or_name": "myself"})
        spec = _specialty(t)
        if spec or any(w in t for w in ("book", "appointment", "doctor", "slot")):
            return _call("search_doctors", {"specialty": spec} if spec else {}, "book_")
        return AIMessage(
            content="Hi! I can book, cancel or reschedule appointments, or bring in a "
            "person from the hospital. What would you like?"
        )

    def _newer(self, convo: list[BaseMessage], a: str, b: str) -> bool:
        ids = [m.tool_call_id for m in convo if isinstance(m, ToolMessage)]
        return ids.index(a) > ids.index(b)

    def _after_tool(
        self, convo: list[BaseMessage], msg: ToolMessage, text: str, today: date
    ) -> AIMessage:
        call = self._calls_by_id(convo).get(msg.tool_call_id, {})
        name, data = call.get("name"), json.loads(str(msg.content))
        if "error" in data:
            alts = data.get("alternatives") or []
            lines = [data["error"]] + [
                f"{i}. {s['when']} with {s['doctor']}" for i, s in enumerate(alts, 1)
            ]
            if alts:
                lines.append("Reply with a number to book one of these.")
            return AIMessage(content="\n".join(lines))
        if name == "search_doctors":
            docs = data.get("doctors", [])
            if not docs:
                return AIMessage(content="I couldn't find a matching doctor. Which specialty?")
            if msg.tool_call_id.startswith("call_pref_"):
                d = docs[0]
                return _call(
                    "update_preference",
                    {
                        "category": "doctor",
                        "key": "preferred_doctor",
                        "value": {"doctor_id": d["doctor_id"], "name": d["name"]},
                        "scope": {"specialty": d["specialty"]},
                    },
                )
            return _call(
                "get_available_slots",
                {
                    "doctor_id": docs[0]["doctor_id"],
                    "date_from": _date_in(text, today).isoformat(),
                    "time_of_day": _time_of_day(text),
                },
            )
        if name == "get_available_slots":
            slots = data.get("slots", [])
            if not slots:
                return AIMessage(content="No free slots then. Try another day?")
            lines = (
                ["Here are the best options:"]
                + [
                    f"{i}. {s['when']} with {s['doctor']} ({s['branch']})"
                    for i, s in enumerate(slots, 1)
                ]
                + ["Reply with a number to choose."]
            )
            return AIMessage(content="\n".join(lines))
        if name == "list_my_appointments":
            items = data.get("appointments", [])
            if not items:
                return AIMessage(content="You have no upcoming appointments.")
            if msg.tool_call_id.startswith("call_cancel_") and len(items) == 1:
                return _call("cancel_appointment", {"appointment_id": items[0]["appointment_id"]})
            if msg.tool_call_id.startswith("call_reschedlist_"):
                a = items[0]
                return _call(
                    "get_available_slots",
                    {
                        "doctor_id": a["doctor_id"],
                        "date_from": _date_in(text, today).isoformat(),
                        "time_of_day": _time_of_day(text),
                    },
                    f"resched_{a['appointment_id']}_",
                )
            lines = [
                f"{i}. {a['when']} with {a['doctor']} for {a['person']}"
                for i, a in enumerate(items, 1)
            ]
            if msg.tool_call_id.startswith("call_cancel_"):
                lines = ["Which one should I cancel?", *lines]
            return AIMessage(content="\n".join(lines))
        if name == "select_family_member":
            if data.get("status") == "not_found":
                return AIMessage(content="What is their full name?")
            return AIMessage(content=f"OK, booking for {data.get('acting_for')}. Which specialty?")
        status = data.get("status")
        if status == "booked":
            return AIMessage(
                content=f"Booked: {data['doctor']}, {data['when']} for {data['person']}."
            )
        if status == "cancelled":
            return AIMessage(content=f"Cancelled your appointment on {data['when']}.")
        if status == "rescheduled":
            return AIMessage(content=f"Moved to {data['when']} with {data['doctor']}.")
        if status == "not_confirmed":
            return AIMessage(content="OK, I haven't changed anything. What would you like instead?")
        if status == "ticket_created":
            return AIMessage(content="I've asked a colleague to help; they'll reply here soon.")
        if name == "get_my_preferences":
            prefs = data.get("preferences", [])
            if not prefs:
                return AIMessage(content="I don't have any saved preferences for you.")
            return AIMessage(content="I remember:\n" + "\n".join(f"- {p['label']}" for p in prefs))
        if name == "update_preference":
            if data.get("status") == "not_saved":
                return AIMessage(
                    content="I haven't saved that, since you chose not to have "
                    "preferences remembered."
                )
            return AIMessage(content=f"Got it, I'll remember: {data.get('remembered')}.")
        if name == "forget_my_data":
            return AIMessage(content="Done, I've forgotten that.")
        return AIMessage(content="Done.")
