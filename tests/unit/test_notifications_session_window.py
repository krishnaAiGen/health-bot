"""SessionWindowClient: free text and buttons only within 24 h of the last inbound message;
templates always go (PRD 7.3, 9.3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.channel.fake_client import FakeWhatsAppClient
from app.notifications.session_window import (
    OutsideSessionWindow,
    SessionWindowClient,
    within_window,
)

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def client(last: datetime | None) -> tuple[SessionWindowClient, FakeWhatsAppClient]:
    fake = FakeWhatsAppClient()

    async def lookup(phone: str) -> datetime | None:
        return last

    return SessionWindowClient(fake, lookup, clock=lambda: NOW), fake


async def test_text_and_buttons_allowed_inside_window() -> None:
    wa, fake = client(NOW - timedelta(hours=23, minutes=59))
    await wa.send_text("c", "+91", "hello")
    await wa.send_buttons("c", "+91", "pick", [("A", "A")])
    assert [m.kind for m in fake.sent] == ["text", "buttons"]


@pytest.mark.parametrize("last", [None, NOW - timedelta(hours=24), NOW - timedelta(hours=25)])
async def test_text_and_buttons_blocked_outside_window(last: datetime | None) -> None:
    wa, fake = client(last)
    with pytest.raises(OutsideSessionWindow) as err:
        await wa.send_text("c", "+91", "hello")
    assert err.value.last_inbound_at == last
    with pytest.raises(OutsideSessionWindow):
        await wa.send_buttons("c", "+91", "pick", [("A", "A")])
    assert fake.sent == []


async def test_templates_always_go() -> None:
    wa, fake = client(NOW - timedelta(days=30))
    await wa.send_template("c", "+91", "appointment_reminder", "hi", ["Asha"], ["X"])
    [m] = fake.sent
    assert m.kind == "template" and m.template == "appointment_reminder" and m.params == ["Asha"]


def test_within_window_boundaries() -> None:
    assert within_window(NOW - timedelta(hours=1), NOW)
    assert not within_window(NOW - timedelta(hours=24), NOW)
    assert not within_window(None, NOW)
