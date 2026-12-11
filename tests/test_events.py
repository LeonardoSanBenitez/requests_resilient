"""Events and hooks (design 0007): a slow request explains itself."""

from __future__ import annotations

import dataclasses
import importlib.util
import logging
import pathlib
import sys
from types import ModuleType
from typing import Any
from unittest import mock

import pytest
import requests

from requests_resilient import (
    AttemptEvent,
    CircuitBreaker,
    CircuitOpenError,
    LoggingHook,
    RequestEvent,
    ResilientSession,
    RetryConfig,
)
from requests_resilient.core import ErrorKind, Event, Outcome, Reason, RetryEngine, Sleep, Stop

ROOT = pathlib.Path(__file__).resolve().parent.parent


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_the_nine_second_question_is_answered_by_the_events_alone() -> None:
    clock = Clock()
    events: list[Event] = []
    cfg = RetryConfig(max_retries=4, backoff_base=1.0, backoff_factor=2.0, jitter=False)
    e = RetryEngine(cfg, "GET", clock=clock, on_event=events.append, destination=("https", "api.example", 443))
    e.begin()
    clock.now += 0.5  # the first attempt
    d = e.observe(Outcome(status=503, retryable=True, retry_after="2"))
    assert d == Sleep(2.0, Reason.RETRY_AFTER)
    clock.now += 2.0
    e.resume()
    clock.now += 1.0  # the second attempt, which fails
    d = e.observe(Outcome(error=ErrorKind.CONNECTION))
    assert d == Sleep(2.0, Reason.BACKOFF)
    clock.now += 2.0
    e.resume()
    clock.now += 0.3
    assert e.observe(Outcome(status=200)) == Stop(Reason.ACCEPTED)

    attempts = [ev for ev in events if isinstance(ev, AttemptEvent)]
    (request,) = [ev for ev in events if isinstance(ev, RequestEvent)]
    assert [(a.attempt, a.status_code, a.error, a.decision, a.wait) for a in attempts] == [
        (1, 503, None, Reason.RETRY_AFTER, 2.0),
        (2, None, ErrorKind.CONNECTION, Reason.BACKOFF, 2.0),
        (3, 200, None, Reason.ACCEPTED, None),
    ]
    assert [a.duration for a in attempts] == pytest.approx([0.5, 1.0, 0.3])
    explained = sum(a.duration for a in attempts) + sum(a.wait or 0.0 for a in attempts)
    assert request.duration == pytest.approx(5.8) == pytest.approx(explained)
    assert (request.attempts, request.resend_count, request.reason, request.status_code) == (3, 2, Reason.ACCEPTED, 200)
    assert {ev.request_id for ev in events} == {request.request_id} and len(request.request_id) == 32
    assert (request.scheme, request.server_address, request.server_port) == ("https", "api.example", 443)
    assert events[-1] is request


def test_a_request_refused_before_any_attempt_emits_only_a_request_event() -> None:
    events: list[Event] = []
    cfg = RetryConfig(max_retries=1, circuit_breaker=CircuitBreaker(minimum_calls=1, open_for=60.0), hooks=(events.append,))
    s = ResilientSession(retry_config=cfg)
    failing = requests.Response()
    failing.status_code = 503
    with mock.patch.object(requests.Session, "request", return_value=failing):
        s.get("https://api.example/")
        events.clear()
        with pytest.raises(CircuitOpenError):
            s.get("https://api.example/")
    assert len(events) == 1
    (event,) = events
    assert isinstance(event, RequestEvent)
    assert (event.attempts, event.reason, event.status_code, event.error) == (0, Reason.CIRCUIT_OPEN, None, None)


def test_a_hook_that_raises_never_breaks_the_request_and_is_reported_once(caplog: pytest.LogCaptureFixture) -> None:
    def broken(event: Event) -> None:
        raise RuntimeError("sink down")

    seen: list[Event] = []
    s = ResilientSession(retry_config=RetryConfig(hooks=(broken, seen.append)))
    ok = requests.Response()
    ok.status_code = 200
    with mock.patch.object(requests.Session, "request", return_value=ok), caplog.at_level(logging.WARNING, logger="requests_resilient.hooks"):
        assert s.get("https://api.example/").status_code == 200
        assert s.get("https://api.example/").status_code == 200
    assert len(seen) == 4  # the hook after the broken one still got every event
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "broken" in warnings[0].getMessage()


def test_without_hooks_no_event_is_built() -> None:
    def explode(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("an event was built with no hooks installed")

    with mock.patch("requests_resilient.core.AttemptEvent", explode), mock.patch("requests_resilient.core.RequestEvent", explode):
        e = RetryEngine(RetryConfig(max_retries=2, backoff_base=0.0), "GET")
        e.begin()
        assert isinstance(e.observe(Outcome(status=503, retryable=True)), Sleep)
        e.resume()
        assert e.observe(Outcome(status=200)) == Stop(Reason.ACCEPTED)
        # and through a session, where the hooks reach the engine via fan_out
        failing, ok = requests.Response(), requests.Response()
        failing.status_code, ok.status_code = 503, 200
        s = ResilientSession(retry_config=RetryConfig(backoff_base=0.0))
        with mock.patch.object(requests.Session, "request", side_effect=[failing, ok]):
            assert s.get("https://api.example/").status_code == 200


def test_logging_hook_lines() -> None:
    attempt = AttemptEvent(
        request_id="0123456789abcdef" * 2,
        attempt=1,
        method="GET",
        scheme="https",
        server_address="api.example",
        server_port=443,
        duration=0.1234,
        status_code=503,
        error=None,
        decision=Reason.RETRY_AFTER,
        wait=2.0,
    )
    request = RequestEvent(
        request_id="0123456789abcdef" * 2,
        method="GET",
        scheme="https",
        server_address="api.example",
        server_port=443,
        attempts=2,
        duration=2.5,
        reason=Reason.ATTEMPTS,
        status_code=None,
        error=ErrorKind.TIMEOUT,
    )
    assert LoggingHook.format(attempt) == ("attempt request=01234567 n=1 GET https://api.example:443 status=503 duration=0.123s decision=retry_after wait=2.000s")
    assert LoggingHook.format(request) == ("request request=01234567 GET https://api.example:443 attempts=2 duration=2.500s reason=attempts error=timeout")


def test_logging_hook_writes_at_its_level(caplog: pytest.LogCaptureFixture) -> None:
    hook = LoggingHook(level=logging.INFO)
    s = ResilientSession(retry_config=RetryConfig(hooks=(hook,)))
    ok = requests.Response()
    ok.status_code = 200
    with mock.patch.object(requests.Session, "request", return_value=ok), caplog.at_level(logging.INFO, logger="requests_resilient.events"):
        s.get("https://api.example/")
    lines = [r.getMessage() for r in caplog.records if r.name == "requests_resilient.events"]
    assert len(lines) == 2 and lines[0].startswith("attempt ") and lines[1].startswith("request ")


# Every row of the decision table, through the three clients: the same events.
def load(name: str, path: pathlib.Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


AGREE = load("adapters_agree", ROOT / "tests" / "test_adapters_agree.py")
TABLE = AGREE.TABLE


def shape(events: list[Event]) -> list[tuple[object, ...]]:
    out: list[tuple[object, ...]] = []
    for ev in events:
        if isinstance(ev, AttemptEvent):
            out.append(("attempt", ev.attempt, ev.status_code, ev.error is not None, ev.decision, ev.wait))
        else:
            out.append(("request", ev.attempts, ev.reason, ev.status_code, ev.error is not None))
        out.append(("where", ev.method, ev.scheme, ev.server_address, ev.server_port))
    return out


@pytest.mark.parametrize("case", TABLE.CASES, ids=[c.situation for c in TABLE.CASES])
def test_every_table_row_emits_the_same_events_through_three_clients(case: Any) -> None:
    results = []
    for runner in (TABLE.run, AGREE.via_httpx, AGREE.via_async_httpx):
        events: list[Event] = []
        with_hooks = dataclasses.replace(case, config={**case.config, "hooks": (events.append,)})
        runner(with_hooks)
        results.append(shape(events))
    requests_events = results[0]
    assert sum(1 for e in requests_events if e[0] == "request") == 1
    assert sum(1 for e in requests_events if e[0] == "attempt") == len([s for s in TABLE.run(case)[1].sent])
    assert ("where", case.method, "https", "api.example.com", 443) in requests_events
    assert results[1] == requests_events
    assert results[2] == requests_events
