"""Create the in-session quick-reply Content templates and print their SIDs.

    uv run python -m app.channel.twilio_setup            # creates 1-, 2- and 3-button templates
    uv run python -m app.channel.twilio_setup --language hi

Put the printed SIDs in TWILIO_CONTENT_SID_BUTTONS1/2/3. Run once per account; running it
again creates new templates (the old ones keep working). Business-initiated templates
(reminders, waitlist offers) are created and submitted for WhatsApp approval in the Twilio
console, then mapped in TWILIO_TEMPLATE_SIDS."""

from __future__ import annotations

import argparse
import asyncio

import httpx

from app.channel.twilio_client import content_payload
from app.channel.whatsapp_client import WhatsAppSendError
from app.config import Settings, get_settings


async def create_button_templates(
    settings: Settings, *, http: httpx.AsyncClient | None = None, language: str = "en"
) -> dict[int, str]:
    """POST /v1/Content for each button count; returns {buttons: ContentSid}."""
    if not settings.twilio_account_sid or not settings.twilio_auth_token.get_secret_value():
        raise SystemExit("TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN must be set")
    url = settings.twilio_content_base_url.rstrip("/") + "/v1/Content"
    auth = httpx.BasicAuth(
        settings.twilio_account_sid, settings.twilio_auth_token.get_secret_value()
    )
    client = http or httpx.AsyncClient(timeout=settings.wa_send_timeout_s)
    out: dict[int, str] = {}
    try:
        for n in (1, 2, 3):
            response = await client.post(url, json=content_payload(n, language), auth=auth)
            if response.status_code >= 300:
                raise WhatsAppSendError(response.status_code, title="content create failed")
            out[n] = str(response.json()["sid"])
    finally:
        if http is None:
            await client.aclose()
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--language", default="en")
    args = parser.parse_args()
    sids = asyncio.run(create_button_templates(get_settings(), language=args.language))
    for n, sid in sids.items():
        print(f"TWILIO_CONTENT_SID_BUTTONS{n}={sid}")


if __name__ == "__main__":
    main()
