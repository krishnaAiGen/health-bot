"""Chat model factory (provider-agnostic) and a scripted fake for deterministic tests.

Model names come only from settings (LLM_MODEL / LLM_SMALL_MODEL)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import ConfigDict, PrivateAttr

from app.config import Settings

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


class LLMNotConfigured(RuntimeError):
    pass


def make_chat_model(settings: Settings, *, small: bool = False) -> BaseChatModel:
    model = settings.llm_small_model if small else settings.llm_model
    if settings.llm_provider != "openrouter":
        raise LLMNotConfigured(f"unsupported LLM_PROVIDER {settings.llm_provider!r}")
    key = settings.openrouter_api_key.get_secret_value()
    if not key or not model:
        raise LLMNotConfigured("OPENROUTER_API_KEY and LLM_MODEL / LLM_SMALL_MODEL must be set")
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(
        model=model,
        api_key=key,
        base_url=OPENROUTER_BASE_URL,
        temperature=0.2 if not small else 0,
        timeout=30,
        max_retries=2,
        extra_body={"reasoning": {"enabled": settings.llm_reasoning}},
    )


Script = AIMessage | str | Callable[[list[BaseMessage]], AIMessage | str]


class FakeChatModel(BaseChatModel):
    """Returns scripted responses in order. A script item is an AIMessage, a string (plain
    reply) or a callable that sees the prompt messages and returns either.

    Every call's messages are recorded in `calls`; `bound_tools` holds the last bind_tools."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    script: list[Any] = []
    repeat_last: bool = False
    _pos: int = PrivateAttr(default=0)
    _calls: list[list[BaseMessage]] = PrivateAttr(default_factory=list)
    _bound: list[Any] = PrivateAttr(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "fake-scripted"

    @property
    def calls(self) -> list[list[BaseMessage]]:
        return self._calls

    @property
    def bound_tools(self) -> list[Any]:
        return self._bound

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> FakeChatModel:
        self._bound = list(tools)
        return self

    def push(self, *items: Script) -> None:
        """Append responses to the script (consumed in order)."""
        self.script = [*self.script, *items]

    def _next(self, messages: list[BaseMessage]) -> AIMessage:
        if self._pos < len(self.script):
            item = self.script[self._pos]
            self._pos += 1
        elif self.repeat_last and self.script:
            item = self.script[-1]
        else:
            raise AssertionError("FakeChatModel script exhausted")
        if callable(item) and not isinstance(item, AIMessage):
            item = item(messages)
        if isinstance(item, str):
            item = AIMessage(content=item)
        assert isinstance(item, AIMessage)
        copy: AIMessage = item.model_copy()
        return copy

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        self._calls.append(list(messages))
        _assert_tool_calls_answered(messages)
        return ChatResult(generations=[ChatGeneration(message=self._next(messages))])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return self._generate(messages, stop)


def _assert_tool_calls_answered(messages: list[BaseMessage]) -> None:
    """What OpenAI-compatible providers enforce: every tool call is answered by a ToolMessage
    before the next non-tool message, and every ToolMessage answers an earlier call."""
    from langchain_core.messages import ToolMessage

    open_calls: set[str] = set()
    for m in messages:
        if isinstance(m, ToolMessage):
            assert m.tool_call_id in open_calls, f"orphan ToolMessage {m.tool_call_id}"
            open_calls.discard(m.tool_call_id)
            continue
        assert not open_calls, f"unanswered tool calls before {type(m).__name__}: {open_calls}"
        if isinstance(m, AIMessage):
            open_calls = {str(c["id"]) for c in m.tool_calls}
    # Calls left open at the end are fine only if this is the model's own turn being built;
    # the agent never sends a prompt ending in open calls.
    assert not open_calls, f"prompt ends with unanswered tool calls: {open_calls}"


def tool_call(
    name: str, args: dict[str, Any] | None = None, call_id: str | None = None
) -> dict[str, Any]:
    return {"name": name, "args": args or {}, "id": call_id or f"call_{name}", "type": "tool_call"}


def ai_calls(*calls: dict[str, Any], content: str = "") -> AIMessage:
    return AIMessage(content=content, tool_calls=list(calls))
