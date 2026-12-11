"""ResilientSession with a circuit breaker (design 0005), including an outage and recovery."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from typing import Any
from unittest import mock

import pytest
import requests

from requests_resilient import CircuitBreaker, CircuitOpenError, MaxRetriesExceededError, ResilientSession, RetryConfig


class World:
    def __init__(self) -> None:
        self.now = 1000.0
        self.answer: Callable[[str], int | Exception] = lambda url: 200
        self.attempts: list[str] = []

    def request(self, method: str, url: str) -> requests.Response:
        self.attempts.append(url)
        result = self.answer(url)
        if isinstance(result, Exception):
            raise result
        r = requests.Response()
        r.status_code = result
        return r


@pytest.fixture
def world() -> Iterator[World]:
    w = World()

    def sleep(seconds: float) -> None:
        w.now += seconds

    with (
        mock.patch.object(requests.Session, "request", lambda s, m, u, **k: w.request(m, u)),
        mock.patch("time.sleep", sleep),
        mock.patch("time.monotonic", lambda: w.now),
    ):
        yield w


SMALL = CircuitBreaker(minimum_calls=4, failure_rate=0.5, open_for=30.0, half_open_probes=2)


def session(breaker: CircuitBreaker | None = SMALL, **kw: Any) -> ResilientSession:
    kw.setdefault("max_retries", 1)
    return ResilientSession(retry_config=RetryConfig(circuit_breaker=breaker, jitter=False, backoff_base=0.0, **kw))


def trip(s: ResilientSession, world: World, url: str = "https://a.example/") -> None:
    world.answer = lambda u: 503
    for _ in range(4):
        s.get(url)


class TestSessionBreaker:
    def test_an_open_breaker_refuses_without_touching_the_network(self, world: World) -> None:
        s = session()
        trip(s, world)
        sent = len(world.attempts)
        with pytest.raises(CircuitOpenError) as info:
            s.get("https://a.example/")
        assert len(world.attempts) == sent
        assert isinstance(info.value, MaxRetriesExceededError)
        assert info.value.last_exception is None
        assert str(info.value) == "Circuit open for https://a.example:443; next probe in 30.0s (GET https://a.example/)"

    def test_destinations_are_independent(self, world: World) -> None:
        s = session()
        trip(s, world)
        world.answer = lambda u: 200
        assert s.get("https://b.example/").status_code == 200

    def test_recovery_after_open_for(self, world: World) -> None:
        s = session()
        trip(s, world)
        world.answer = lambda u: 200
        world.now += 30
        assert s.get("https://a.example/").status_code == 200
        assert s.get("https://a.example/").status_code == 200
        assert s.get("https://a.example/").status_code == 200  # closed again: no limit

    def test_a_retry_refused_mid_request_returns_the_last_response(self, world: World) -> None:
        s = session(CircuitBreaker(minimum_calls=1, open_for=30.0), max_retries=3)
        world.answer = lambda u: 503
        assert s.get("https://a.example/").status_code == 503
        assert len(world.attempts) == 1  # the 503 opened it; the retry was refused

    def test_throttling_does_not_trip_it(self, world: World) -> None:
        s = session()
        world.answer = lambda u: 429
        for _ in range(20):
            s.get("https://a.example/")
        world.answer = lambda u: 200
        assert s.get("https://a.example/").status_code == 200

    def test_transitions_are_logged(self, world: World, caplog: pytest.LogCaptureFixture) -> None:
        s = session()
        with caplog.at_level(logging.WARNING, logger="requests_resilient.session"):
            trip(s, world)
            world.answer = lambda u: 200
            world.now += 30
            s.get("https://a.example/")
            s.get("https://a.example/")
        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert messages == [
            "Circuit breaker for https://a.example:443 opened",
            "Circuit breaker for https://a.example:443 half-opened",
            "Circuit breaker for https://a.example:443 closed",
        ]

    def test_shadow_mode_refuses_nothing_and_says_so(self, world: World, caplog: pytest.LogCaptureFixture) -> None:
        s = session(CircuitBreaker(minimum_calls=4, open_for=30.0, mode="shadow"))
        with caplog.at_level(logging.WARNING, logger="requests_resilient.session"):
            trip(s, world)
            assert s.get("https://a.example/").status_code == 503
        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert messages[0] == "Circuit breaker for https://a.example:443 opened (shadow mode: nothing is refused)"

    def test_without_a_breaker_nothing_is_kept(self, world: World) -> None:
        s = session(None)
        trip(s, world)
        assert s._breakers == {}


def test_outage_and_recovery(world: World) -> None:
    """A host down for 60 s, then back: with a breaker, only probes reach it during the outage."""

    def run(breaker: CircuitBreaker | None) -> tuple[int, float | None]:
        world.attempts.clear()
        world.now = 1000.0
        world.answer = lambda u: 503 if world.now < 1060 else 200
        s = session(breaker)
        during = 0
        recovered_at = None
        for i in range(1200):  # 10 requests a second for 120 s
            world.now = 1000.0 + i / 10  # from the index, so float drift cannot move the outage edge
            try:
                r = s.get("https://api.example/")
                ok = r.status_code == 200
            except MaxRetriesExceededError:
                ok = False
            if world.now < 1060:
                during = len(world.attempts)
            if ok and recovered_at is None:
                recovered_at = world.now
        return during, recovered_at

    without, back_without = run(None)
    with_breaker, back_with = run(CircuitBreaker(minimum_calls=20, open_for=30.0, half_open_probes=3))
    assert without == 600
    assert with_breaker <= 20 + 3 + 3  # the calls that tripped it, then one probe round per open period
    assert back_without == 1060.0
    assert back_with is not None and back_with <= 1060.0 + 30.0 + 0.2
