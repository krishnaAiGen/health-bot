"""answer_faq (READ): hospital FAQ answers from that hospital's uploaded documents only."""

from __future__ import annotations

from typing import Any

import structlog
from pydantic import BaseModel, Field

from app.errors import NotFound
from app.rag.answer import answer_from_chunks
from app.rag.service import make_retriever
from app.tools.base import AgentTool, ToolContext, ToolKind, ToolOutput, as_json

log = structlog.get_logger(__name__)

NO_INFO = "I don't have that information."
NO_INFO_TELL = (
    "I don't have that information. Would you like me to connect you with someone from the "
    "hospital team?"
)
HOSPITAL_NEEDED_TELL = (
    "Ask which hospital the question is about (use list_hospitals to show the options); "
    "FAQ answers come from that hospital's own documents."
)


def not_found(reason: str) -> ToolOutput:
    return ToolOutput(
        as_json(
            {
                "found": False,
                "answer": NO_INFO,
                "offer_handoff": True,
                "tell_patient": NO_INFO_TELL,
                "note": f"{reason}. Do not guess; offer handoff_to_human if they want a person.",
            }
        )
    )


class AnswerFaq(AgentTool):
    name = "answer_faq"
    kind = ToolKind.READ
    description = (
        "Answer a general question about this hospital (OPD / visiting timings, departments, "
        "facilities, insurance, parking, address, policies) from the hospital's own documents. "
        "Pass the patient's question in their words. Not for doctors or slots (use "
        "search_doctors / get_available_slots) and never for medical advice. Relay the answer "
        "and its sources; if found is false, say you don't have that information and offer a "
        "person from the hospital team."
    )

    class Args(BaseModel):
        question: str = Field(..., min_length=2, max_length=500)

    async def run(self, ctx: ToolContext, args: Any) -> ToolOutput:
        if ctx.hospital_id is None:
            # Network number and no hospital chosen yet: never answer from a mix of hospitals.
            return ToolOutput(
                as_json({"status": "hospital_needed", "tell_patient": HOSPITAL_NEEDED_TELL})
            )
        try:
            hospital = (await ctx.deps.directory.get_hospital(ctx.hospital_id)).name
        except NotFound:
            hospital = "this hospital"
        retriever = make_retriever(ctx.deps.settings, ctx.deps.sessions)
        chunks = await retriever.search(ctx.hospital_id, args.question)
        if not chunks:
            return not_found("No matching information in this hospital's documents")
        try:
            result = await answer_from_chunks(ctx.deps.small_llm, hospital, args.question, chunks)
        except AssertionError:
            raise  # test fakes signal script errors this way
        except Exception:
            log.exception("faq_answer_failed", hospital_id=str(ctx.hospital_id))
            return not_found("The FAQ answer could not be generated")
        if not result.found:
            return not_found("The documents do not answer this question")
        return ToolOutput(
            as_json(
                {
                    "found": True,
                    "answer": result.answer,
                    "sources": result.sources,
                    "tell_patient": "Give this answer and mention the source title(s).",
                }
            )
        )


TOOLS = (AnswerFaq,)
