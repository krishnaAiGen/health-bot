"""Inbound Redis Stream queue + agent worker.

Part 1: queue/worker semantics with stub handlers (ack, retry, ThreadBusy, dead letter,
crashed-consumer claim, ordering). Part 2: end to end, Twilio webhook -> Redis stream ->
worker -> real graph (scripted FakeChatModel) -> reply through the Twilio REST client on an
httpx.MockTransport. No network, no real LLM."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.llm import FakeChatModel, ai_calls, tool_call
from app.agent.runner import ThreadBusy
from app.agent.runtime import AgentRuntime, build_deps, build_runtime
from app.agent.worker import InboundWorker, parse_partitions
from app.appointments.models import Appointment, AppointmentStatus
from app.appointments.service import encode_slot_id
from app.channel.models import MessageLog
from app.channel.normalize import InboundMessage
from app.channel.queue import RedisStreamQueue, partition_for
from app.channel.twilio_client import TwilioWhatsAppClient
from app.config import Settings, get_settings
from app.hospitals.models import Channel
from app.main import create_app
from app.patients.service import PatientService
from tests.agent.conftest import last_tool
from tests.helpers import World
from tests.wa_payloads import (
    PATIENT_A,
    TWILIO_ACCOUNT_SID,
    TWILIO_AUTH_TOKEN,
    TWILIO_SENDER,
    TWILIO_WEBHOOK_URL,
    twilio_button,
    twilio_media,
    twilio_signed,
    twilio_status,
    twilio_text,
)

# ============================================================== part 1: queue + worker


def qsettings(**kw: Any) -> Settings:
    base: dict[str, Any] = {"env": "test", "inbound_partitions": 2, "worker_batch": 10}
    return Settings(**(base | kw))


def inbound(text: str, phone: str = PATIENT_A, n: int = 0) -> InboundMessage:
    return InboundMessage(
        message_id=f"SM{n}-{text}", channel_id=TWILIO_SENDER, phone=phone, text=text
    )


@dataclass
class StubRunner:
    """Fails the next `fail[text]` times for a message, raising `error`."""

    fail: dict[str, int] = field(default_factory=dict)
    error: type[Exception] = RuntimeError
    seen: list[str] = field(default_factory=list)

    async def handle(self, msg: InboundMessage) -> None:
        self.seen.append(msg.text or "")
        left = self.fail.get(msg.text or "", 0)
        if left:
            self.fail[msg.text or ""] = left - 1
            raise self.error(msg.thread_id) if self.error is ThreadBusy else self.error("boom")


async def pending(redis: Redis, q: RedisStreamQueue, partition: int) -> int:
    info = await redis.xpending(q.stream(partition), "agent-workers")
    return int(info["pending"])


async def test_handled_message_is_acked_and_removed(redis_client: Redis) -> None:
    s = qsettings()
    q = RedisStreamQueue(redis_client, s)
    runner = StubRunner()
    worker = InboundWorker(q, runner, s, consumer="w1")
    await q.publish(inbound("hi"))
    assert await worker.run_once() == ["acked"]
    assert runner.seen == ["hi"]
    p = partition_for(PATIENT_A, 2)
    assert await pending(redis_client, q, p) == 0 and await redis_client.xlen(q.stream(p)) == 0
    assert await worker.run_once() == []


async def test_failing_message_is_retried_then_dead_lettered_after_five(
    redis_client: Redis,
) -> None:
    s = qsettings(inbound_max_deliveries=5)
    q = RedisStreamQueue(redis_client, s)
    runner = StubRunner(fail={"poison": 99})
    worker = InboundWorker(q, runner, s, consumer="w1")
    await q.publish(inbound("poison"))
    outcomes = []
    for _ in range(7):
        outcomes += await worker.run_once()
    assert outcomes == ["retry", "retry", "retry", "retry", "dead"]
    assert runner.seen == ["poison"] * 5
    dlq = await redis_client.xrange(s.inbound_dlq_stream)
    assert len(dlq) == 1
    _id, fields = dlq[0]
    assert fields["deliveries"] == "5" and fields["error"].startswith("RuntimeError")
    assert InboundMessage.model_validate_json(fields["msg"]).text == "poison"
    assert await pending(redis_client, q, partition_for(PATIENT_A, 2)) == 0


async def test_transient_failure_recovers_without_dead_letter(redis_client: Redis) -> None:
    s = qsettings()
    q = RedisStreamQueue(redis_client, s)
    runner = StubRunner(fail={"flaky": 2})
    worker = InboundWorker(q, runner, s, consumer="w1")
    await q.publish(inbound("flaky"))
    outcomes = []
    for _ in range(4):
        outcomes += await worker.run_once()
    assert outcomes == ["retry", "retry", "acked"]
    assert await redis_client.xlen(s.inbound_dlq_stream) == 0


async def test_thread_busy_is_not_acked_and_order_is_kept(redis_client: Redis) -> None:
    """A busy thread blocks the patient's later messages until it is handled."""
    s = qsettings(inbound_max_deliveries=2)
    q = RedisStreamQueue(redis_client, s)
    runner = StubRunner(fail={"first": 3}, error=ThreadBusy)
    worker = InboundWorker(q, runner, s, consumer="w1")
    await q.publish(inbound("first"))
    await q.publish(inbound("second"))
    outcomes = []
    for _ in range(5):
        outcomes += await worker.run_once()
    # busy past max_deliveries still never dead-letters; "second" only after "first"
    assert outcomes == ["busy", "busy", "busy", "acked", "acked"]
    assert runner.seen == ["first"] * 4 + ["second"]
    assert await redis_client.xlen(s.inbound_dlq_stream) == 0


async def test_other_patients_are_not_blocked_by_a_failing_one(redis_client: Redis) -> None:
    s = qsettings(inbound_partitions=8)
    q = RedisStreamQueue(redis_client, s)
    other = next(
        f"+9198000000{i:02d}"
        for i in range(10, 99)
        if partition_for(f"+9198000000{i:02d}", 8) != partition_for(PATIENT_A, 8)
    )
    runner = StubRunner(fail={"stuck": 99})
    worker = InboundWorker(q, runner, s, consumer="w1")
    await q.publish(inbound("stuck"))
    await q.publish(inbound("fine", phone=other))
    outcomes = await worker.run_once()
    assert sorted(outcomes) == ["acked", "retry"]
    assert "fine" in runner.seen


async def test_crashed_consumer_entries_are_claimed_by_another(redis_client: Redis) -> None:
    s = qsettings(inbound_claim_idle_ms=0)
    q = RedisStreamQueue(redis_client, s)
    await q.publish(inbound("orphan"))
    p = partition_for(PATIENT_A, 2)
    taken = await q.consume("dead-worker", p, count=10, block_ms=0)  # then "crashes"
    assert [d.message.text for d in taken] == ["orphan"]
    runner = StubRunner()
    survivor = InboundWorker(q, runner, s, consumer="w2")
    assert await survivor.run_once() == ["acked"]
    assert runner.seen == ["orphan"]
    assert await pending(redis_client, q, p) == 0


async def test_undecodable_entry_goes_to_dlq(redis_client: Redis) -> None:
    s = qsettings()
    q = RedisStreamQueue(redis_client, s)
    await redis_client.xadd(q.stream(0), {"msg": "{not json"})
    assert await InboundWorker(q, StubRunner(), s, consumer="w1", partitions=[0]).run_once() == []
    (_id, fields), *_ = await redis_client.xrange(s.inbound_dlq_stream)
    assert fields["error"] == "undecodable"
    assert await pending(redis_client, q, 0) == 0


def test_partitioning_is_stable_and_spreads() -> None:
    assert partition_for(PATIENT_A, 12) == partition_for(PATIENT_A, 12)
    spread = {partition_for(f"+91980000{i:04d}", 12) for i in range(200)}
    assert len(spread) == 12
    assert parse_partitions(None, 4) == [0, 1, 2, 3]
    assert parse_partitions("2, 0", 4) == [0, 2]
    with pytest.raises(ValueError):
        parse_partitions("4", 4)


# ============================================================== part 2: end to end


@dataclass
class TwilioMock:
    forms: list[dict[str, str]] = field(default_factory=list)

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith(f"/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json")
        self.forms.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        return httpx.Response(201, json={"sid": f"SMout{len(self.forms)}", "status": "queued"})

    def drain(self) -> list[dict[str, str]]:
        out, self.forms = self.forms, []
        return out


@dataclass
class Pipeline:
    client: httpx.AsyncClient
    worker: InboundWorker
    runtime: AgentRuntime
    llm: FakeChatModel
    twilio: TwilioMock
    world: World
    sessions: async_sessionmaker[AsyncSession]

    async def post(self, form: dict[str, str]) -> None:
        body, headers = twilio_signed(form)
        r = await self.client.post("/webhooks/whatsapp", content=body, headers=headers)
        assert r.status_code == 200, r.text

    async def deliver(self, form: dict[str, str]) -> list[dict[str, str]]:
        """Webhook -> stream -> worker -> agent; returns what went out through Twilio."""
        self.twilio.drain()
        await self.post(form)
        await self.worker.run_once()
        return self.twilio.drain()

    async def paused(self) -> bool:
        return await self.runtime.runner.is_paused(f"{TWILIO_SENDER}:{PATIENT_A}")


@pytest.fixture
async def pipe(
    app_runtime: None,
    sessions: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Pipeline]:
    for k, v in {
        "WA_PROVIDER": "twilio",
        "TWILIO_ACCOUNT_SID": TWILIO_ACCOUNT_SID,
        "TWILIO_AUTH_TOKEN": TWILIO_AUTH_TOKEN,
        "TWILIO_WEBHOOK_URL": TWILIO_WEBHOOK_URL,
        "TWILIO_CONTENT_SID_BUTTONS2": "HXbuttons2",
        "TWILIO_API_BASE_URL": "https://api.twilio.test",
    }.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    settings = get_settings()
    async with sessions() as s:  # the Twilio sender number is this hospital's channel
        s.add(Channel(id=TWILIO_SENDER, hospital_id=world.hospital_id, display_number="sandbox"))
        await s.commit()

    patients = PatientService(sessions)

    async def last_inbound(phone: str) -> Any:
        p = await patients.get_by_phone(phone)
        return p.last_inbound_at if p else None

    async def no_sleep(_: float) -> None:
        return None

    twilio = TwilioMock()
    wa = TwilioWhatsAppClient(
        settings,
        http=httpx.AsyncClient(transport=httpx.MockTransport(twilio.handler)),
        last_inbound=last_inbound,
        sleep=no_sleep,
    )
    llm, small = FakeChatModel(), FakeChatModel()
    deps = build_deps(settings, sessions, redis_client, wa=wa, llm=llm, small_llm=small)
    runtime = build_runtime(deps, InMemorySaver())
    worker = InboundWorker(
        RedisStreamQueue(redis_client, settings), runtime.runner, settings, consumer="test"
    )
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield Pipeline(client, worker, runtime, llm, twilio, world, sessions)
    await wa.aclose()


async def consent(pipe: Pipeline) -> None:
    await pipe.runtime.deps.patients.set_consent(pipe.world.asha, True)


async def test_webhook_to_worker_to_agent_reply_via_twilio(pipe: Pipeline) -> None:
    await consent(pipe)
    pipe.llm.push("Hello Asha! How can I help?")
    sent = await pipe.deliver(twilio_text("hi", sid="SMin1"))
    assert sent == [
        {
            "From": f"whatsapp:{TWILIO_SENDER}",
            "To": f"whatsapp:{PATIENT_A}",
            "Body": "Hello Asha! How can I help?",
            "StatusCallback": TWILIO_WEBHOOK_URL,
        }
    ]
    async with pipe.sessions() as s:
        rows = list(await s.scalars(select(MessageLog).order_by(MessageLog.created_at)))
    assert [(r.direction, r.wa_message_id) for r in rows] == [
        ("inbound", "SMin1"),
        ("outbound", "SMout1"),
    ]
    # the delivery callback for our reply lands on that row
    await pipe.post(twilio_status("SMout1", "delivered"))
    async with pipe.sessions() as s:
        out = await s.scalar(select(MessageLog).where(MessageLog.wa_message_id == "SMout1"))
    assert out is not None and out.status == "delivered"


async def test_new_patient_gets_consent_quick_reply_buttons(pipe: Pipeline) -> None:
    pipe.llm.push("Hello!")
    sent = await pipe.deliver(twilio_text("hi"))
    assert [("ContentSid" in f, "Body" in f) for f in sent] == [(True, False), (False, True)]
    variables = json.loads(sent[0]["ContentVariables"])
    assert sent[0]["ContentSid"] == "HXbuttons2"
    assert (variables["2"], variables["4"]) == ("CONSENT:YES", "CONSENT:NO")


async def test_duplicate_delivery_is_processed_once(pipe: Pipeline) -> None:
    await consent(pipe)
    pipe.llm.push("Hello once")
    form = twilio_text("hi", sid="SMdup")
    await pipe.post(form)
    await pipe.post(form)  # Twilio retry of the same MessageSid
    assert await pipe.worker.run_once() == ["acked"]
    assert await pipe.worker.run_once() == []
    assert len(pipe.llm.calls) == 1
    assert [f["Body"] for f in pipe.twilio.drain()] == ["Hello once"]
    async with pipe.sessions() as s:
        n = await s.scalar(
            select(func.count()).select_from(MessageLog).where(MessageLog.direction == "inbound")
        )
    assert n == 1


async def test_confirm_button_resumes_paused_confirmation_through_worker(
    pipe: Pipeline,
) -> None:
    await consent(pipe)
    slot = encode_slot_id(pipe.world.sharma, pipe.world.at(0, 17))
    pipe.llm.push(ai_calls(tool_call("book_appointment", {"slot_id": slot})))
    sent = await pipe.deliver(twilio_text("book the 5pm slot"))
    assert len(sent) == 1 and sent[0]["ContentSid"] == "HXbuttons2"
    variables = json.loads(sent[0]["ContentVariables"])
    assert "Dr. Anil Sharma" in variables["1"]
    confirm = variables["2"]
    assert confirm.startswith("CONFIRM:") and len(confirm) <= 128
    assert variables["4"].startswith("CHANGE:")
    assert await pipe.paused()

    pipe.llm.push(lambda msgs: f"Booked: {last_tool(msgs)['when']}")
    sent = await pipe.deliver(twilio_button(confirm, text=variables["3"]))
    assert not await pipe.paused()
    assert sent[-1]["Body"].startswith("Booked: ")
    async with pipe.sessions() as s:
        appt = await s.scalar(select(Appointment))
    assert appt is not None and appt.status == AppointmentStatus.CONFIRMED
    assert appt.patient_id == pipe.world.asha


async def test_media_gets_text_only_reply_without_llm(pipe: Pipeline) -> None:
    await consent(pipe)
    sent = await pipe.deliver(twilio_media("image/jpeg"))
    assert len(sent) == 1 and "only read text" in sent[0]["Body"]
    assert pipe.llm.calls == []
