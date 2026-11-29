"""Domain errors that carry a message safe to show the patient (and the LLM)."""

from __future__ import annotations

from typing import Any


class DomainError(Exception):
    """Base for business-rule failures. `user_message` never contains internals."""

    user_message = "Sorry, something went wrong."

    def __init__(
        self,
        user_message: str | None = None,
        *,
        detail: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        if user_message is not None:
            self.user_message = user_message
        self.detail = detail or self.user_message
        self.data = data  # extra safe-to-show context, e.g. alternative slots
        super().__init__(self.detail)


class NotFound(DomainError):
    user_message = "I couldn't find that."


class PermissionDenied(DomainError):
    user_message = "That isn't one of your appointments."


class InvalidState(DomainError):
    user_message = "That can't be changed any more."


class SlotUnavailable(DomainError):
    user_message = "That slot was just taken."


class HospitalUnavailable(DomainError):
    user_message = "The hospital system is not responding right now. Please try again shortly."


class ConsentRequired(DomainError):
    user_message = "The patient has not agreed to let me remember preferences."


class ValidationFailed(DomainError):
    user_message = "Those details don't look right."


class BookingPending(DomainError):
    user_message = (
        "The hospital system is slow to confirm. Your slot is reserved and I'll message you "
        "as soon as the booking is confirmed."
    )
