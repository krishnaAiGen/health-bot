"""WhatsApp template names to register in Meta (PRD 7.3). Shared by notifications (phase 5),
the waitlist (phase 6) and the channel (phase 7)."""

from __future__ import annotations

APPOINTMENT_CONFIRMED = "appointment_confirmed"
APPOINTMENT_REMINDER = "appointment_reminder"
APPOINTMENT_CANCELLED = "appointment_cancelled"
WAITLIST_OFFER = "waitlist_offer"
WAITLIST_OFFER_EXPIRED = "waitlist_offer_expired"
FOLLOW_UP_DUE = "follow_up_due"
CONSENT_REQUEST = "consent_request"

ALL_TEMPLATES = (
    APPOINTMENT_CONFIRMED,
    APPOINTMENT_REMINDER,
    APPOINTMENT_CANCELLED,
    WAITLIST_OFFER,
    WAITLIST_OFFER_EXPIRED,
    FOLLOW_UP_DUE,
    CONSENT_REQUEST,
)
