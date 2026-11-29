"""Log of every inbound and outbound WhatsApp message."""

from __future__ import annotations

from sqlalchemy import Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, CreatedAt, UUIDPrimaryKey


class MessageLog(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "message_log"

    wa_message_id: Mapped[str | None] = mapped_column(Text, unique=True)
    channel_id: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(Text)
    direction: Mapped[str | None] = mapped_column(Text)  # inbound | outbound
    type: Mapped[str | None] = mapped_column(Text)
    body: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    status: Mapped[str | None] = mapped_column(Text)
