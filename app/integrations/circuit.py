"""Per-adapter circuit breaker (PRD 7.4, 10: one hospital's failure must not affect others).

CLOSED: calls pass; failures are timestamped and the circuit OPENs once `failure_threshold` of
them fall within `window_s`. OPEN: calls fail fast with CircuitOpen until `cooldown_s` has passed.
HALF_OPEN: exactly one probe call is let through; success closes the circuit, failure re-opens
it for another cool-down. State lives in the instance, so every hospital adapter has its own."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from enum import StrEnum

import structlog

from app.integrations.base import AdapterError

log = structlog.get_logger(__name__)


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitOpen(AdapterError):
    """The hospital's circuit is open: the call was not attempted."""


class CircuitBreaker:
    def __init__(
        self,
        *,
        name: str = "",
        failure_threshold: int = 5,
        window_s: float = 60.0,
        cooldown_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        self.name = name
        self._threshold = failure_threshold
        self._window = window_s
        self._cooldown = cooldown_s
        self._clock = clock
        self._failures: deque[float] = deque()
        self._state = CircuitState.CLOSED
        self._opened_at = 0.0
        self._probe_in_flight = False

    @property
    def state(self) -> CircuitState:
        """Current state, moving OPEN -> HALF_OPEN once the cool-down has passed."""
        if self._state is CircuitState.OPEN and self._clock() - self._opened_at >= self._cooldown:
            self._state = CircuitState.HALF_OPEN
            self._probe_in_flight = False
        return self._state

    def before_call(self) -> None:
        """Raise CircuitOpen if the call must not be attempted; otherwise reserve it."""
        state = self.state
        if state is CircuitState.OPEN:
            raise CircuitOpen(f"circuit open for {self.name or 'adapter'}")
        if state is CircuitState.HALF_OPEN:
            if self._probe_in_flight:
                raise CircuitOpen(f"circuit half-open for {self.name or 'adapter'}; probing")
            self._probe_in_flight = True

    def record_success(self) -> None:
        if self._state is not CircuitState.CLOSED:
            log.info("circuit_closed", adapter=self.name)
        self._state = CircuitState.CLOSED
        self._probe_in_flight = False
        self._failures.clear()

    def record_failure(self) -> None:
        now = self._clock()
        if self._state is CircuitState.HALF_OPEN:
            self._open(now)
            return
        if self._state is CircuitState.OPEN:  # a call that started before the circuit opened
            return
        self._failures.append(now)
        while self._failures and now - self._failures[0] > self._window:
            self._failures.popleft()
        if len(self._failures) >= self._threshold:
            self._open(now)

    def release_probe(self) -> None:
        """The probe ended without a verdict (e.g. cancelled): let another one through."""
        self._probe_in_flight = False

    def _open(self, now: float) -> None:
        self._state = CircuitState.OPEN
        self._opened_at = now
        self._probe_in_flight = False
        self._failures.clear()
        log.warning("circuit_opened", adapter=self.name, cooldown_s=self._cooldown)
