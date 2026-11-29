"""Dev chat REPL: `python -m app.cli chat --phone +919800000001`.

Type messages as the patient. Buttons: `/confirm`, `/change` (last confirmation), `/yes`,
`/no` (consent), `/tap <PAYLOAD>`. `/quit` exits. Reads stdin, so a script can be piped in."""

from __future__ import annotations

import argparse
import asyncio
import sys

from app.agent.local import local_runtime
from app.agent.runner import new_message_id
from app.channel.fake_client import FakeWhatsAppClient, SentMessage
from app.channel.normalize import InboundMessage
from app.config import get_settings
from app.db import dispose_engine
from app.logging import configure_logging
from app.redis import close_redis


def _print(sent: list[SentMessage]) -> None:
    for m in sent:
        print(f"bot> {m.body}")
        for payload, title in m.buttons:
            print(f"     [{title}]  ({payload})")


def _payload_for(line: str, wa: FakeWhatsAppClient, phone: str) -> str | None:
    cmd = line.split(maxsplit=1)
    if cmd[0] == "/tap" and len(cmd) == 2:
        return cmd[1].strip()
    if cmd[0] in ("/yes", "/no"):
        return "CONSENT:YES" if cmd[0] == "/yes" else "CONSENT:NO"
    if cmd[0] in ("/confirm", "/change"):
        last = wa.last_buttons(phone)
        prefix = "CONFIRM:" if cmd[0] == "/confirm" else "CHANGE:"
        for payload, _ in last.buttons if last else []:
            if payload.startswith(prefix):
                return payload
        print("     (no confirmation to answer)")
    return None


async def chat(phone: str, channel: str, mode: str) -> int:
    settings = get_settings()
    configure_logging()
    async with local_runtime(settings, mode=mode) as (runtime, wa, kind):
        print(f"Chatting as {phone} on channel {channel} (model: {kind}). /quit to exit.")
        for raw in sys.stdin if not sys.stdin.isatty() else iter(lambda: input("you> "), None):
            line = raw.strip()
            if not line:
                continue
            if not sys.stdin.isatty():
                print(f"you> {line}")
            if line == "/quit":
                break
            payload = _payload_for(line, wa, phone) if line.startswith("/") else None
            if line.startswith("/") and payload is None:
                continue
            start = len(wa.sent)
            await runtime.runner.handle(
                InboundMessage(
                    message_id=new_message_id(),
                    channel_id=channel,
                    phone=phone,
                    type="button" if payload else "text",
                    text=None if payload else line,
                    payload=payload,
                )
            )
            _print([m for m in wa.sent[start:] if m.to == phone])
    await dispose_engine()
    await close_redis()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("chat", help="talk to the agent as a patient")
    c.add_argument("--phone", default="+919800000001")
    c.add_argument("--channel", default="100000000000001")
    c.add_argument(
        "--model",
        choices=["auto", "demo", "real"],
        default="auto",
        help="auto = OpenRouter if configured, else the offline demo model",
    )
    args = parser.parse_args(argv)
    try:
        return asyncio.run(chat(args.phone, args.channel, args.model))
    except (EOFError, KeyboardInterrupt):
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
