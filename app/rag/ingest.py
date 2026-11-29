"""FAQ document ingest (PRD 7.5): PDF / Markdown / HTML -> text -> overlapping chunks ->
embeddings -> `doc_chunks` rows for one hospital.

Re-uploading a document with the same title replaces its chunks in one transaction."""

from __future__ import annotations

import io
import re
import uuid
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Literal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db import new_id
from app.errors import ValidationFailed
from app.rag.models import DocChunk

DocFormat = Literal["pdf", "md", "html", "txt"]

CHARS_PER_TOKEN = 4  # rough estimate for English/Hinglish prose; good enough for chunk sizing
MAX_TITLE_LEN = 200

_EXT_FORMATS: dict[str, DocFormat] = {
    "pdf": "pdf",
    "md": "md",
    "markdown": "md",
    "html": "html",
    "htm": "html",
    "txt": "txt",
}
_MIME_FORMATS: dict[str, DocFormat] = {
    "application/pdf": "pdf",
    "text/markdown": "md",
    "text/x-markdown": "md",
    "text/html": "html",
    "application/xhtml+xml": "html",
    "text/plain": "txt",
}


def detect_format(filename: str | None, content_type: str | None) -> DocFormat:
    ext = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    if ext in _EXT_FORMATS:
        return _EXT_FORMATS[ext]
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if mime in _MIME_FORMATS:
        return _MIME_FORMATS[mime]
    raise ValidationFailed("Unsupported document type; upload a PDF, Markdown or HTML file.")


# --------------------------------------------------------------------------- text extraction


class _HTMLText(HTMLParser):
    """Visible text only: drops script/style/head content, keeps block boundaries as lines."""

    SKIP = frozenset({"script", "style", "head", "noscript", "template", "svg"})
    BLOCK = frozenset(
        {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "table"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP:
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _HTMLText()
    parser.feed(html)
    parser.close()
    return _tidy("".join(parser.parts))


def markdown_to_text(md: str) -> str:
    """Light cleanup: keep the words, drop markup that only adds noise to embeddings."""
    text = re.sub(r"```.*?```", lambda m: m.group(0).strip("`"), md, flags=re.S)
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)  # images -> alt text
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)  # links -> label
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.M)  # headings
    text = re.sub(r"^\s*>\s?", "", text, flags=re.M)  # quotes
    text = re.sub(r"(\*\*|__|`)", "", text)
    return _tidy(text)


def pdf_to_text(data: bytes) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [page.extract_text() or "" for page in reader.pages]
    except (PdfReadError, ValueError, KeyError, TypeError) as exc:
        raise ValidationFailed("That PDF could not be read.") from exc
    return _tidy("\n\n".join(pages))


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_text(data: bytes, fmt: DocFormat) -> str:
    if fmt == "pdf":
        return pdf_to_text(data)
    try:
        decoded = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationFailed("Text documents must be UTF-8.") from exc
    if fmt == "html":
        return html_to_text(decoded)
    if fmt == "md":
        return markdown_to_text(decoded)
    return _tidy(decoded)


# --------------------------------------------------------------------------- chunking


def estimate_tokens(text: str) -> int:
    return max(1, -(-len(text) // CHARS_PER_TOKEN)) if text else 0


def chunk_text(text: str, *, max_tokens: int = 800, overlap_tokens: int = 100) -> list[str]:
    """Word windows of about `max_tokens` estimated tokens, each starting `overlap_tokens`
    before the previous one ended. Words are never split; a single over-long "word" (a URL,
    a table row with no spaces) becomes its own chunk."""
    if overlap_tokens >= max_tokens:
        raise ValueError("overlap must be smaller than the chunk size")
    words = text.split()
    if not words:
        return []
    cost = [estimate_tokens(w) + 1 for w in words]  # +1 for the separating space
    chunks: list[str] = []
    start = 0
    while start < len(words):
        end, used = start, 0
        while end < len(words) and (used + cost[end] <= max_tokens or end == start):
            used += cost[end]
            end += 1
        chunks.append(" ".join(words[start:end]))
        if end >= len(words):
            break
        # Step back from `end` until about `overlap_tokens` are repeated, but always advance.
        back, overlap = end, 0
        while back > start + 1 and overlap + cost[back - 1] <= overlap_tokens:
            back -= 1
            overlap += cost[back]
        start = back
    return chunks


# --------------------------------------------------------------------------- storage


@dataclass(frozen=True)
class IngestResult:
    hospital_id: uuid.UUID
    source_title: str
    chunks: int
    replaced: int


def clean_title(title: str) -> str:
    t = re.sub(r"\s+", " ", title or "").strip()
    if not t:
        raise ValidationFailed("A document title is required.")
    return t[:MAX_TITLE_LEN]


class DocumentIngestor:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        embeddings: Any,
        *,
        chunk_tokens: int = 800,
        overlap_tokens: int = 100,
    ) -> None:
        self._sessions = sessions
        self._embeddings = embeddings
        self._chunk_tokens = chunk_tokens
        self._overlap_tokens = overlap_tokens

    async def ingest_bytes(
        self,
        hospital_id: uuid.UUID,
        title: str,
        data: bytes,
        *,
        filename: str | None = None,
        content_type: str | None = None,
    ) -> IngestResult:
        fmt = detect_format(filename, content_type)
        return await self.ingest_text(hospital_id, title, extract_text(data, fmt))

    async def ingest_text(self, hospital_id: uuid.UUID, title: str, text: str) -> IngestResult:
        title = clean_title(title)
        chunks = chunk_text(
            text, max_tokens=self._chunk_tokens, overlap_tokens=self._overlap_tokens
        )
        if not chunks:
            raise ValidationFailed("The document has no readable text.")
        # Embed before opening the transaction: the provider call is the slow part.
        # The title is embedded with each chunk so "visiting hours" finds the doc so named.
        vectors = await self._embeddings.aembed_documents([f"{title}\n{c}" for c in chunks])
        async with self._sessions() as s, s.begin():
            # Serialise concurrent uploads of the same (hospital, title) so two replacements
            # cannot interleave and leave both versions' chunks behind.
            lock_key = func.hashtextextended(f"rag:{hospital_id}:{title}", 0)
            await s.execute(select(func.pg_advisory_xact_lock(lock_key)))
            replaced = await s.execute(
                delete(DocChunk).where(
                    DocChunk.hospital_id == hospital_id, DocChunk.source_title == title
                )
            )
            s.add_all(
                DocChunk(
                    id=new_id(),
                    hospital_id=hospital_id,
                    source_title=title,
                    content=chunk,
                    embedding=vec,
                )
                for chunk, vec in zip(chunks, vectors, strict=True)
            )
        return IngestResult(hospital_id, title, len(chunks), int(replaced.rowcount or 0))  # type: ignore[attr-defined]

    async def delete_document(self, hospital_id: uuid.UUID, title: str) -> int:
        async with self._sessions() as s, s.begin():
            result = await s.execute(
                delete(DocChunk).where(
                    DocChunk.hospital_id == hospital_id, DocChunk.source_title == clean_title(title)
                )
            )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]
