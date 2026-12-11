"""ResilientSession with a retry budget (design 0004), including the outage simulation."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from typing import Any
from unittest import mock

import pytest
import requests

from requests_resilient import MaxRetriesExceededError, ResilientSession, RetryBudget, RetryBudgetExhaustedError, RetryConfig


class World:
    """A fake clock and a fake network: ``answer(url)`` decides each attempt's result."""

    def __init__(self, answer: Callable[[str], int | Exception]) -> None:
        self.now = 1000.0
        self.answer = answer
        self.attempts: list[str] = []

    def request(self, session: object, method: str, url: str, **kwargs: Any) -> requests.Response:
        self.attempts.append(url)
        result = self.answer(url)
        if isinstance(result, Exception):
            raise result
        r = requests.Response()
        r.status_code = result
        return r

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def world() -> Iterator[World]:
    w = World(lambda url: 503)
    with (
        mock.patch.object(requests.Session, "request", lambda s, m, u, **k: w.request(s, m, u, **k)),
        mock.patch("time.sleep", w.sleep),
        mock.patch("time.monotonic", lambda: w.now),
    ):
        yield w


def config(budget: RetryBudget | None, **kw: Any) -> RetryConfig:
    kw.setdefault("max_retries", 4)
    kw.setdefault("backoff_base", 0.0)
    kw.setdefault("jitter", False)
    return RetryConfig(retry_budget=budget, **kw)


TIGHT = RetryBudget(ratio=0.0, reserve_per_second=0.2, window=10)  # two retries per window


class TestSessionBudget:
    def test_requests_share_one_budget_per_destination(self, world: World) -> None:
        s = ResilientSession(retry_config=config(TIGHT))
        s.get("https://a.example/x")  # 1 attempt + 2 retries, then the budget refuses
        assert len(world.attempts) == 3
        s.get("https://a.example/y")  # nothing left for this destination
        assert len(world.attempts) == 4
        s.get("https://b.example/")  # another destination has its own
        assert len(world.attempts) == 7

    def test_scheme_and_port_are_part_of_the_destination(self, world: World) -> None:
        s = ResilientSession(retry_config=config(TIGHT))
        for url in ("https://a.example/", "http://a.example/", "https://a.example:8443/", "HTTPS://A.EXAMPLE:443/"):
            s.get(url)
        assert len(world.attempts) == 3 + 3 + 3 + 1  # the last one is the first destination again

    def test_a_refusal_returns_the_last_response(self, world: World) -> None:
        s = ResilientSession(retry_config=config(TIGHT))
        assert s.get("https://a.example/").status_code == 503

    def test_a_refusal_with_only_errors_raises_budget_exhausted(self, world: World) -> None:
        world.answer = lambda url: requests.ConnectionError("down")
        s = ResilientSession(retry_config=config(TIGHT))
        with pytest.raises(RetryBudgetExhaustedError) as info:
            s.get("https://a.example/")
        assert isinstance(info.value, MaxRetriesExceededError)
        assert isinstance(info.value.last_exception, requests.ConnectionError)
        assert len(world.attempts) == 3

    def test_the_budget_refills_as_the_window_moves(self, world: World) -> None:
        s = ResilientSession(retry_config=config(TIGHT))
        s.get("https://a.example/")
        world.now += 10
        s.get("https://a.example/")
        assert len(world.attempts) == 6

    def test_idle_destinations_are_dropped(self, world: World) -> None:
        s = ResilientSession(retry_config=config(TIGHT))
        for i in range(50):
            s.get(f"https://host{i}.example/")
        world.now += 11
        s.get("https://last.example/")
        assert len(s._budgets) == 1

    def test_a_changed_policy_starts_fresh_counters(self, world: World) -> None:
        s = ResilientSession(retry_config=config(TIGHT))
        s.get("https://a.example/")
        s.retry_config = config(RetryBudget(ratio=0.0, reserve_per_second=0.1, window=10))
        s.get("https://a.example/")
        assert len(world.attempts) == 3 + 2

    def test_without_a_budget_nothing_is_kept(self, world: World) -> None:
        s = ResilientSession(retry_config=config(None))
        s.get("https://a.example/")
        assert len(world.attempts) == 4
        assert s._budgets == {}

    def test_shadow_mode_retries_and_warns_once_per_window(self, world: World, caplog: pytest.LogCaptureFixture) -> None:
        s = ResilientSession(retry_config=config(RetryBudget(ratio=0.0, reserve_per_second=0.2, window=10, mode="shadow")))
        with caplog.at_level(logging.WARNING, logger="requests_resilient.session"):
            for _ in range(3):
                s.get("https://a.example/")
            world.now += 10
            s.get("https://a.example/")
        assert len(world.attempts) == 16  # nothing refused
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 2
        assert "a.example" in warnings[0].getMessage() and "shadow" in warnings[0].getMessage()


class TestOutageSimulation:
    """The failure mode the budget exists for, demonstrated rather than asserted."""

    def run(self, world: World, budget: RetryBudget | None, rate: float, requests_: int = 300) -> float:
        s = ResilientSession(retry_config=config(budget))
        for _ in range(requests_):
            try:
                s.get("https://api.example/")
            except MaxRetriesExceededError:
                pass
            world.now += 1.0 / rate
        return len(world.attempts) / requests_

    def test_without_a_budget_a_total_outage_multiplies_load_by_max_retries(self, world: World) -> None:
        assert self.run(world, None, rate=50) == 4.0

    def test_with_a_budget_the_multiplier_stays_near_one_plus_ratio(self, world: World) -> None:
        amplification = self.run(world, RetryBudget(ratio=0.2, reserve_per_second=0.0, window=10), rate=50)
        assert 1.0 < amplification <= 1.2 + 1e-9

    def test_with_the_default_budget_the_reserve_adds_its_share(self, world: World) -> None:
        # 50 requests a second for 30 seconds, three disjoint 10 s windows. In each, retries are
        # at most the reserve (10/s * 10 s) plus 20% of that window's 500 requests.
        budget = RetryBudget()
        amplification = self.run(world, budget, rate=50, requests_=1500)
        bound = 1 + (3 * budget.reserve_per_second * budget.window + budget.ratio * 1500) / 1500
        assert bound == pytest.approx(1.4)
        assert 1.2 < amplification <= bound + 1e-9

    def test_a_healthy_server_sees_no_difference(self, world: World) -> None:
        world.answer = lambda url: 200
        assert self.run(world, RetryBudget(), rate=50) == 1.0

    def test_a_flaky_server_still_gets_its_retries(self, world: World) -> None:
        calls = iter(range(10**6))
        world.answer = lambda url: 503 if next(calls) % 10 == 0 else 200  # one attempt in ten fails
        with_budget = self.run(world, RetryBudget(), rate=50)
        world.attempts.clear()
        calls = iter(range(10**6))
        world.answer = lambda url: 503 if next(calls) % 10 == 0 else 200
        without = self.run(world, None, rate=50)
        assert with_budget == without
