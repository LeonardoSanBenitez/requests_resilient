"""One policy, three clients: the decision table holds for requests, httpx and async httpx.

Every case of ``scripts/decision_table.py`` is sent through ``ResilientSession`` (as the table
itself is), through ``ResilientTransport`` and through ``AsyncResilientTransport``, with the same
scripted server and the same fake clock. The three must agree on what the server was asked,
how long the client waited, and what the caller got. Errors compare by kind: ``requests`` raises
this library's ``MaxRetriesExceededError`` family, while the httpx transports raise httpx's own
exceptions again (design 0006), except ``CircuitOpenError``.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from types import ModuleType
from typing import Any
from unittest import mock

import anyio
import httpx
import pytest

from requests_resilient import MaxRetriesExceededError, RetryConfig
from requests_resilient.httpx import AsyncResilientTransport, ResilientTransport

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_table() -> ModuleType:
    spec = importlib.util.spec_from_file_location("decision_table", ROOT / "scripts" / "decision_table.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["decision_table"] = module
    spec.loader.exec_module(module)
    return module


TABLE = load_table()
URL = "https://api.example.com/"


def kind(outcome: str) -> str:
    """'the 503' stays as it is; any exception is just an error."""
    return outcome if outcome.startswith("the ") else "an error"


@contextmanager
def httpx_world(case: Any) -> Iterator[tuple[Any, Any]]:
    """A MockTransport answering from the case's steps, a fake clock, and sleeps that move it."""
    clock = TABLE.FakeTime()
    record = TABLE.Record()
    queue = list(case.steps)

    def handler(request: httpx.Request) -> httpx.Response:
        step = queue.pop(0)
        record.sent.append(step)
        clock.now += step.takes
        if step.error is not None:
            raise httpx.ConnectError("scripted")
        return httpx.Response(step.status or 0, headers=step.headers)

    def sleep(seconds: float) -> None:
        record.waits.append(seconds)
        clock.sleep(seconds)

    async def async_sleep(seconds: float) -> None:
        sleep(seconds)

    with mock.patch("time.sleep", sleep), mock.patch("time.monotonic", clock.monotonic), mock.patch("anyio.sleep", async_sleep):
        yield httpx.MockTransport(handler), record


def via_httpx(case: Any) -> tuple[str, Any]:
    with httpx_world(case) as (inner, record):
        config = RetryConfig(**{"jitter": False, **case.config})
        transport = ResilientTransport(inner, retry_config=config, **case.session)
        try:
            with httpx.Client(transport=transport) as c:
                response = c.request(case.method, URL, headers=dict(case.headers))
            return f"the {response.status_code}", record
        except (httpx.TransportError, MaxRetriesExceededError):
            return "an error", record


def via_async_httpx(case: Any) -> tuple[str, Any]:
    with httpx_world(case) as (inner, record):
        config = RetryConfig(**{"jitter": False, **case.config})
        transport = AsyncResilientTransport(inner, retry_config=config, **case.session)

        async def main() -> str:
            try:
                async with httpx.AsyncClient(transport=transport) as c:
                    response = await c.request(case.method, URL, headers=dict(case.headers))
                return f"the {response.status_code}"
            except (httpx.TransportError, MaxRetriesExceededError):
                return "an error"

        return anyio.run(main), record


@pytest.mark.parametrize("case", TABLE.CASES, ids=[c.situation for c in TABLE.CASES])
def test_three_adapters_agree(case: Any) -> None:
    expected_outcome, expected = TABLE.run(case)
    for name, adapter in (("httpx", via_httpx), ("async httpx", via_async_httpx)):
        outcome, record = adapter(case)
        assert [s.describe() for s in record.sent] == [s.describe() for s in expected.sent], name
        assert record.waits == expected.waits, name
        assert kind(outcome) == kind(expected_outcome), name


def test_the_table_has_cases_of_every_kind() -> None:
    # The agreement above means little if every case ended the same way.
    outcomes = {kind(TABLE.run(case)[0]) for case in TABLE.CASES}
    assert "an error" in outcomes and len(outcomes) >= 3
