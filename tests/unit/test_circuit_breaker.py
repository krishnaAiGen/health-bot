"""Circuit breaker and ResilientAdapter (PRD 7.4: open after 5 failures / 60 s; PRD 10)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.integrations.base import AdapterError, AdapterRejected, SlotTakenAtHospital
from app.integrations.circuit import CircuitBreaker, CircuitOpen, CircuitState
from app.integrations.registry import ResilientAdapter


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def breaker(clock: Clock, **kw: Any) -> CircuitBreaker:
    return CircuitBreaker(name="t", clock=clock, **kw)


def test_opens_after_five_failures_within_window() -> None:
    c = Clock()
    b = breaker(c)
    for _ in range(4):
        b.before_call()
        b.record_failure()
        c.t += 10
    assert b.state is CircuitState.CLOSED
    b.before_call()
    b.record_failure()
    assert b.state is CircuitState.OPEN
    with pytest.raises(CircuitOpen):
        b.before_call()


def test_failures_outside_window_do_not_open() -> None:
    c = Clock()
    b = breaker(c)
    for _ in range(10):
        b.record_failure()
        c.t += 16  # five failures span 64 s > 60 s
    assert b.state is CircuitState.CLOSED


def test_success_resets_failure_count() -> None:
    c = Clock()
    b = breaker(c)
    for _ in range(4):
        b.record_failure()
    b.record_success()
    for _ in range(4):
        b.record_failure()
    assert b.state is CircuitState.CLOSED


def test_half_open_single_probe_then_close() -> None:
    c = Clock()
    b = breaker(c, cooldown_s=30)
    for _ in range(5):
        b.record_failure()
    c.t += 29
    with pytest.raises(CircuitOpen):
        b.before_call()
    c.t += 1
    assert b.state is CircuitState.HALF_OPEN
    b.before_call()  # the probe
    with pytest.raises(CircuitOpen):
        b.before_call()  # concurrent callers fail fast while probing
    b.record_success()
    assert b.state is CircuitState.CLOSED
    b.before_call()


def test_failed_probe_reopens_for_another_cooldown() -> None:
    c = Clock()
    b = breaker(c, cooldown_s=30)
    for _ in range(5):
        b.record_failure()
    c.t += 30
    b.before_call()
    b.record_failure()
    assert b.state is CircuitState.OPEN
    c.t += 29
    with pytest.raises(CircuitOpen):
        b.before_call()
    c.t += 1
    b.before_call()
    b.record_success()
    assert b.state is CircuitState.CLOSED


def test_circuit_open_is_an_adapter_error() -> None:
    """The appointment service maps AdapterError to HospitalUnavailable."""
    assert issubclass(CircuitOpen, AdapterError)


def test_threshold_must_be_positive() -> None:
    with pytest.raises(ValueError):
        CircuitBreaker(failure_threshold=0)


# --------------------------------------------------------------------------- ResilientAdapter


class Inner:
    def __init__(self, exc: BaseException | None = None) -> None:
        self.exc, self.calls = exc, 0

    async def cancel(self, external_ref: str, idem_key: str) -> None:
        self.calls += 1
        if self.exc is not None:
            raise self.exc


def resilient(inner: Inner, b: CircuitBreaker, **kw: Any) -> ResilientAdapter:
    return ResilientAdapter(inner, backoff_s=0, breaker=b, **kw)  # type: ignore[arg-type]


async def test_each_failed_attempt_counts_and_open_circuit_stops_retries() -> None:
    c = Clock()
    b = breaker(c)
    inner = Inner(ConnectionError("down"))
    a = resilient(inner, b)
    with pytest.raises(AdapterError):
        await a.cancel("r", "k")
    assert inner.calls == 3 and b.state is CircuitState.CLOSED
    with pytest.raises(CircuitOpen):  # 4th and 5th failures open it; 3rd attempt not made
        await a.cancel("r", "k")
    assert inner.calls == 5 and b.state is CircuitState.OPEN
    with pytest.raises(CircuitOpen):
        await a.cancel("r", "k")
    assert inner.calls == 5  # fails fast without touching the hospital


async def test_slot_taken_is_not_a_failure_and_not_retried() -> None:
    c = Clock()
    b = breaker(c)
    inner = Inner(SlotTakenAtHospital("x"))
    a = resilient(inner, b)
    for _ in range(10):
        with pytest.raises(SlotTakenAtHospital):
            await a.cancel("r", "k")
    assert inner.calls == 10 and b.state is CircuitState.CLOSED


async def test_rejected_is_not_retried_but_counts() -> None:
    c = Clock()
    b = breaker(c)
    inner = Inner(AdapterRejected("400"))
    a = resilient(inner, b)
    with pytest.raises(AdapterRejected):
        await a.cancel("r", "k")
    assert inner.calls == 1


async def test_programming_errors_propagate_unwrapped() -> None:
    inner = Inner(KeyError("bug"))
    with pytest.raises(KeyError):
        await resilient(inner, breaker(Clock())).cancel("r", "k")
    assert inner.calls == 1


async def test_timeout_counts_as_failure() -> None:
    class Slow:
        async def cancel(self, external_ref: str, idem_key: str) -> None:
            await asyncio.sleep(1)

    b = breaker(Clock(), failure_threshold=1)
    a = ResilientAdapter(Slow(), timeout_s=0.01, retries=0, breaker=b)  # type: ignore[arg-type]
    with pytest.raises(AdapterError):
        await a.cancel("r", "k")
    assert b.state is CircuitState.OPEN


async def test_half_open_probe_success_closes_through_adapter() -> None:
    c = Clock()
    b = breaker(c, cooldown_s=5)
    inner = Inner(ConnectionError("down"))
    a = resilient(inner, b, retries=0)
    for _ in range(5):
        with pytest.raises(AdapterError):
            await a.cancel("r", "k")
    assert b.state is CircuitState.OPEN
    inner.exc = None
    c.t += 5
    await a.cancel("r", "k")
    assert b.state is CircuitState.CLOSED


async def test_two_adapters_have_independent_breakers() -> None:
    """PRD 10: one hospital's open circuit must not affect another's."""
    down, up = Inner(ConnectionError("down")), Inner()
    a = ResilientAdapter(down, backoff_s=0, retries=0)  # type: ignore[arg-type]
    b = ResilientAdapter(up, backoff_s=0, retries=0)  # type: ignore[arg-type]
    for _ in range(5):
        with pytest.raises(AdapterError):
            await a.cancel("r", "k")
    assert a.breaker.state is CircuitState.OPEN
    await b.cancel("r", "k")
    assert b.breaker.state is CircuitState.CLOSED and up.calls == 1


async def test_find_booking_passthrough_and_absent() -> None:
    class Finder(Inner):
        async def find_booking(self, idem_key: str) -> str | None:
            return f"REF-{idem_key}"

    assert await ResilientAdapter(Finder()).find_booking("k") == "REF-k"  # type: ignore[arg-type]
    assert await ResilientAdapter(Inner()).find_booking("k") is None  # type: ignore[arg-type]
