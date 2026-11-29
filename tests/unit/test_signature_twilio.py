"""X-Twilio-Signature: base64(HMAC-SHA1(auth_token, url + sorted name+value pairs))."""

from __future__ import annotations

import base64
import hashlib
import hmac

from app.channel.twilio_signature import twilio_signature, verify_twilio_signature

TOKEN = "12345"
URL = "https://mycompany.com/myapp.php?foo=1&bar=2"
PARAMS = {
    "Digits": "1234",
    "To": "+18005551212",
    "From": "+14158675310",
    "Caller": "+14158675310",
    "CallSid": "CA1234567890ABCDE",
}


def known_vector() -> str:
    """Computed independently of the implementation: names sorted, each name+value appended."""
    data = (
        URL
        + "CallSid"
        + "CA1234567890ABCDE"
        + "Caller"
        + "+14158675310"
        + "Digits"
        + "1234"
        + "From"
        + "+14158675310"
        + "To"
        + "+18005551212"
    )
    return base64.b64encode(hmac.new(TOKEN.encode(), data.encode(), hashlib.sha1).digest()).decode()


def test_signature_matches_known_vector_regardless_of_param_order() -> None:
    expected = known_vector()
    assert twilio_signature(URL, PARAMS.items(), TOKEN) == expected
    assert twilio_signature(URL, reversed(list(PARAMS.items())), TOKEN) == expected
    assert verify_twilio_signature(URL, PARAMS.items(), expected, TOKEN)


def test_any_change_invalidates_the_signature() -> None:
    sig = known_vector()
    tampered = {**PARAMS, "Digits": "1235"}
    assert not verify_twilio_signature(URL, tampered.items(), sig, TOKEN)
    assert not verify_twilio_signature(URL, {**PARAMS, "X": ""}.items(), sig, TOKEN)
    assert not verify_twilio_signature(URL + "&baz=3", PARAMS.items(), sig, TOKEN)
    assert not verify_twilio_signature(URL, PARAMS.items(), sig, "other-token")
    assert not verify_twilio_signature(URL, PARAMS.items(), sig[:-2] + "x=", TOKEN)
    assert not verify_twilio_signature(URL, PARAMS.items(), "é" + sig[1:], TOKEN)


def test_missing_header_token_or_url_fails_closed() -> None:
    sig = known_vector()
    assert not verify_twilio_signature(URL, PARAMS.items(), None, TOKEN)
    assert not verify_twilio_signature(URL, PARAMS.items(), "", TOKEN)
    assert not verify_twilio_signature(URL, PARAMS.items(), sig, "")
    assert not verify_twilio_signature(
        "", PARAMS.items(), twilio_signature("", PARAMS.items(), TOKEN), TOKEN
    )


def test_unicode_values_are_signed_as_utf8() -> None:
    params = [("Body", "नमस्ते डॉक्टर"), ("From", "whatsapp:+919800000001")]
    data = URL + "Body" + "नमस्ते डॉक्टर" + "From" + "whatsapp:+919800000001"
    expected = base64.b64encode(
        hmac.new(TOKEN.encode(), data.encode("utf-8"), hashlib.sha1).digest()
    ).decode()
    assert twilio_signature(URL, params, TOKEN) == expected
