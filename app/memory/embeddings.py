"""Embedding models: OpenRouter (OpenAI-compatible) or an offline hashing embedder."""

from __future__ import annotations

import hashlib
import math
import re
from typing import Any, Protocol

from app.agent.llm import OPENROUTER_BASE_URL
from app.config import Settings
from app.db import EMBEDDING_DIM


class Embeddings(Protocol):
    async def aembed_query(self, text: str) -> list[float]: ...

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]: ...


class HashEmbeddings:
    """Deterministic bag-of-words hashing into EMBEDDING_DIM dims (L2-normalised).

    Offline demo and tests only: similar wording gives similar vectors, but there is no
    semantics, so the 0.75 cosine threshold only matches close paraphrases."""

    def __init__(self, dim: int = EMBEDDING_DIM) -> None:
        self.dim = dim

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * self.dim
        for tok in re.findall(r"[a-z0-9ऀ-ॿ]+", text.lower()):
            h = hashlib.blake2b(tok.encode(), digest_size=8).digest()
            idx = int.from_bytes(h[:4], "big") % self.dim
            v[idx] += 1.0 if h[4] % 2 == 0 else -1.0
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    async def aembed_query(self, text: str) -> list[float]:
        return self._vec(text)

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]


def make_embeddings(settings: Settings, *, offline: bool = False) -> Any:
    key = settings.openrouter_api_key.get_secret_value()
    if offline or not key or not settings.embedding_model:
        return HashEmbeddings()
    from langchain_openai import OpenAIEmbeddings

    return OpenAIEmbeddings(
        model=settings.embedding_model,
        openai_api_key=key,
        openai_api_base=OPENROUTER_BASE_URL,
        dimensions=settings.embedding_dim,
        check_embedding_ctx_length=False,
    )
