"""Generate docs/decision-table.md: given this response, what ResilientSession does, and why.

Every row is computed, not written: the script sends one request through a real
``ResilientSession`` whose transport answers from a script and whose clock and sleep are fake,
then records what the caller got back and every wait in between.

    python scripts/decision_table.py           # rewrite docs/decision-table.md
    python scripts/decision_table.py --check   # exit 1 if the file is out of date

``tests/test_decision_table.py`` runs the check, so the table cannot drift from the code.
"""

from __future__ import annotations

import argparse
import pathlib
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest import mock

import requests

from requests_resilient import DeadlineExceededError, MaxRetriesExceededError, ResilientSession, RetryConfig

ROOT = pathlib.Path(__file__).resolve().parent.parent
TABLE = ROOT / "docs" / "decision-table.md"


@dataclass
class Step:
    """One attempt: a status with headers, or an exception; ``takes`` seconds of clock."""

    status: int | None = None
    headers: dict[str, str] = field(default_factory=dict)
    error: type[Exception] | None = None
    takes: float = 0.0

    def describe(self) -> str:
        if self.error is not None:
            return "connection error" if self.error is requests.ConnectionError else "timeout"
        text = str(self.status)
        for name, value in self.headers.items():
            text += f", `{name}: {value}`"
        return text


@dataclass
class Case:
    situation: str
    steps: list[Step]
    method: str = "GET"
    config: dict[str, Any] = field(default_factory=dict)
    session: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    why: str = ""


def s(status: int, takes: float = 0.0, **headers: str) -> Step:
    return Step(status=status, headers={k.replace("_", "-"): v for k, v in headers.items()}, takes=takes)


CONN = Step(error=requests.ConnectionError)


def conn(takes: float) -> Step:
    return Step(error=requests.ConnectionError, takes=takes)


KEY = {"Idempotency-Key": "order-42"}

CASES: list[Case] = [
    Case("A success", [s(200)], why="Not retryable: returned at once."),
    Case("A client error", [s(404)], why="4xx other than 429 is the caller's to handle."),
    Case("A server error, then success", [s(500), s(200)], why="5xx is a failure: exponential backoff."),
    Case("Server errors on every attempt", [s(503), s(503), s(503)], why="Attempts run out: the last response is returned, not an exception."),
    Case("Rate limited, no hint", [s(429), s(200)], why="429 is throttling; without a hint it waits the backoff."),
    Case(
        "Rate limited, no hint",
        [s(429), s(200)],
        config={"backoff_base": 0.05, "throttle_backoff_base": 1.0},
        why="`throttle_backoff_base` gives throttling its own base.",
    ),
    Case("Rate limited with `Retry-After`", [s(429, Retry_After="7"), s(200)], why="The server named a wait: exactly that, no jitter."),
    Case("Unavailable with `Retry-After`", [s(503, Retry_After="7"), s(200)], why="`Retry-After` is honoured on any retryable status."),
    Case(
        "`Retry-After` longer than `retry_after_max`",
        [s(429, Retry_After="600"), s(200)],
        why="Above `retry_after_max` (120 s) the response is handed back rather than blocking.",
    ),
    Case("`Retry-After` that does not parse", [s(429, Retry_After="soon"), s(200)], why="A malformed header falls back to the backoff."),
    Case(
        "Spent `RateLimit` quota",
        [s(429, RateLimit='"default";a=0;w=30'), s(200)],
        why="`respect_ratelimit` is off by default until 1.0: the backoff.",
    ),
    Case(
        "Spent `RateLimit` quota",
        [s(429, RateLimit='"default";a=0;w=30'), s(200)],
        config={"respect_ratelimit": True},
        why="The quota's window, like a `Retry-After`.",
    ),
    Case(
        "Both `Retry-After` and a spent `RateLimit`",
        [s(429, Retry_After="4", RateLimit='"default";a=0;w=30'), s(200)],
        config={"respect_ratelimit": True},
        why="`Retry-After` takes precedence, as the draft requires.",
    ),
    Case("A connection error, then success", [CONN, s(200)], why="Connection errors and timeouts are failures: backoff."),
    Case("Connection errors on every attempt", [CONN, CONN, CONN], why="Nothing to return: `MaxRetriesExceededError`, with the last exception."),
    Case(
        "A connection error",
        [CONN, s(200)],
        config={"retry_on_exception": False},
        why="Not retried.",
    ),
    Case("POST, server error", [s(503), s(200)], method="POST", why="POST may have run on the server: not repeated."),
    Case("POST, connection error", [CONN, s(200)], method="POST", why="The request may have reached the server: not repeated."),
    Case(
        "POST with an `Idempotency-Key`, server error",
        [s(503), s(200)],
        method="POST",
        headers=KEY,
        why="The server runs a key once, so the POST may be repeated, with the same key.",
    ),
    Case(
        "POST, server error",
        [s(503), s(200)],
        method="POST",
        session={"idempotency_key": "auto"},
        why="A UUID4 key is added and kept across attempts.",
    ),
    Case(
        "POST, server error",
        [s(503), s(200)],
        method="POST",
        session={"retry_on_post": True},
        why="Repeated without a key: the unsafe legacy option.",
    ),
    Case(
        "Slow failures against a deadline",
        [s(503, takes=4.0), s(503, takes=4.0), s(200)],
        config={"deadline": 10.0, "max_retries": 5},
        why="The next wait would end past the deadline: the last response is returned.",
    ),
    Case(
        "`Retry-After` beyond the deadline",
        [s(503, Retry_After="30"), s(200)],
        config={"deadline": 10.0},
        why="No wait starts that would end past the deadline.",
    ),
    Case(
        "Slow connection errors against a deadline",
        [conn(4.0), conn(4.0), s(200)],
        config={"deadline": 10.0, "max_retries": 5},
        why="Nothing to return: `DeadlineExceededError`, a `MaxRetriesExceededError`.",
    ),
]


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class Record:
    """What happened during one request: the steps the server was asked for, and the waits."""

    sent: list[Step] = field(default_factory=list)
    waits: list[float] = field(default_factory=list)


@contextmanager
def scripted(steps: list[Step], clock: FakeTime) -> Iterator[Record]:
    queue = list(steps)
    record = Record()
    waits = record.waits

    def send(self: object, method: str, url: str, **kwargs: Any) -> requests.Response:
        step = queue.pop(0)
        record.sent.append(step)
        clock.now += step.takes
        if step.error is not None:
            raise step.error("scripted")
        response = requests.Response()
        response.status_code = step.status or 0
        response.headers.update(step.headers)
        return response

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        clock.sleep(seconds)

    with (
        mock.patch.object(requests.Session, "request", send),
        mock.patch("time.sleep", sleep),
        mock.patch("time.monotonic", clock.monotonic),
    ):
        yield record


def run(case: Case) -> tuple[str, Record]:
    """What the caller gets, and what happened on the way."""
    clock = FakeTime()
    config = RetryConfig(**{"jitter": False, **case.config})
    session = ResilientSession(retry_config=config, **case.session)
    with scripted(case.steps, clock) as record:
        try:
            response = session.request(case.method, "https://api.example.com/", headers=dict(case.headers))
            outcome = f"the {response.status_code}"
        except DeadlineExceededError:
            outcome = "`DeadlineExceededError`"
        except MaxRetriesExceededError:
            outcome = "`MaxRetriesExceededError`"
    return outcome, record


def render() -> str:
    lines = [
        "# What happens, given this response",
        "",
        "Generated by `scripts/decision_table.py` from the code itself; do not edit by hand.",
        "Each row sends one request through `ResilientSession` with `RetryConfig(jitter=False)`",
        "and the defaults otherwise (3 attempts, backoff 1 s doubling), changes in the Settings",
        "column. Responses are listed in the order the server sends them; with jitter on, each",
        "backoff wait is scaled by a random factor in [0.5, 1).",
        "",
        "| Situation | Settings | Method | Server answers | Waits | Caller gets | Why |",
        "|---|---|---|---|---|---|---|",
    ]
    for case in CASES:
        outcome, record = run(case)
        settings = ", ".join(f"`{k}={v!r}`" for k, v in {**case.config, **case.session}.items()) or "defaults"
        if case.headers:
            settings += "; request has " + ", ".join(f"`{k}: {v}`" for k, v in case.headers.items())
        sent = "; ".join(step.describe() for step in record.sent)
        waits = ", ".join(f"{w:g} s" for w in record.waits) or "none"
        lines.append(f"| {case.situation} | {settings} | {case.method} | {sent} | {waits} | {outcome} | {case.why} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="exit 1 if the table is out of date")
    args = parser.parse_args()
    text = render()
    if args.check:
        current = TABLE.read_text(encoding="utf-8") if TABLE.exists() else ""
        if current != text:
            print(f"{TABLE.relative_to(ROOT).as_posix()} is out of date: run python scripts/decision_table.py", file=sys.stderr)
            return 1
        print("up to date")
        return 0
    TABLE.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {TABLE.relative_to(ROOT).as_posix()} ({len(CASES)} rows)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
