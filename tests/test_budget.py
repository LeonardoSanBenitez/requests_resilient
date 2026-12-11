"""The sliding window, the retry budget, and the engine's use of it (design 0004)."""

from __future__ import annotations

import threading
import time

import pytest

from requests_resilient.core import (
    BudgetState,
    Outcome,
    Proceed,
    Reason,
    RetryBudget,
    RetryEngine,
    Sleep,
    SlidingWindow,
    Stop,
)
from requests_resilient.retry import RetryConfig

E503 = Outcome(status=503, retryable=True)


class Clock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class TestSlidingWindow:
    def test_counts_within_the_window(self) -> None:
        clock = Clock()
        w = SlidingWindow(10, ("a", "b"), clock)
        w.add("a")
        w.add("a", 3)
        clock.now += 5
        w.add("b")
        assert (w.total("a"), w.total("b")) == (4, 1)

    def test_a_bucket_expires_once_the_window_has_passed_it(self) -> None:
        clock = Clock(100.0)
        w = SlidingWindow(10, ("a",), clock)
        w.add("a")  # bucket of second 100
        clock.now = 109.9
        assert w.total("a") == 1
        clock.now = 110.0
        assert w.total("a") == 0

    def test_eviction_is_per_bucket(self) -> None:
        clock = Clock(100.0)
        w = SlidingWindow(3, ("a",), clock)
        for _ in range(3):
            w.add("a")
            clock.now += 1
        assert w.total("a") == 2  # now 103: the bucket of 100 is gone, 101 and 102 remain
        clock.now += 1
        assert w.total("a") == 1

    def test_a_jump_past_the_whole_window_clears_it(self) -> None:
        clock = Clock()
        w = SlidingWindow(10, ("a",), clock)
        for _ in range(10):  # every bucket holds something
            w.add("a", 5)
            clock.now += 1
        clock.now += 10_000
        assert w.total("a") == 0
        w.add("a")
        assert w.total("a") == 1

    def test_a_clock_going_backwards_counts_in_the_current_bucket(self) -> None:
        clock = Clock(100.0)
        w = SlidingWindow(10, ("a",), clock)
        w.add("a")
        clock.now = 95.0
        w.add("a")
        assert w.total("a") == 2

    def test_unknown_field_and_bad_size_are_errors(self) -> None:
        with pytest.raises(ValueError):
            SlidingWindow(0, ("a",), Clock())
        with pytest.raises(KeyError):
            SlidingWindow(5, ("a",), Clock()).add("b")


class TestPolicy:
    def test_defaults_are_finagles(self) -> None:
        b = RetryBudget()
        assert (b.ratio, b.reserve_per_second, b.window, b.mode) == (0.2, 10.0, 10, "enforce")

    @pytest.mark.parametrize(
        "kw",
        [{"ratio": -0.1}, {"ratio": float("nan")}, {"reserve_per_second": -1.0}, {"window": 0}, {"mode": "loud"}],
    )
    def test_invalid_values(self, kw: dict[str, object]) -> None:
        with pytest.raises(ValueError):
            RetryBudget(**kw)  # type: ignore[arg-type]

    def test_retry_config_holds_a_policy_and_defaults_to_none(self) -> None:
        assert RetryConfig().retry_budget is None
        assert RetryConfig(retry_budget=RetryBudget()).retry_budget == RetryBudget()


class TestBudgetState:
    def test_the_reserve_alone_allows_reserve_times_window(self) -> None:
        s = BudgetState(RetryBudget(ratio=0.0, reserve_per_second=0.5, window=10), Clock())
        assert [s.try_spend() for _ in range(6)] == [True] * 5 + [False]

    def test_each_request_adds_ratio(self) -> None:
        s = BudgetState(RetryBudget(ratio=0.5, reserve_per_second=0.0, window=10), Clock())
        assert s.try_spend() is False
        for _ in range(4):
            s.record_request()
        assert [s.try_spend() for _ in range(3)] == [True, True, False]

    def test_a_fractional_allowance_is_not_rounded_up(self) -> None:
        s = BudgetState(RetryBudget(ratio=0.5, reserve_per_second=0.0, window=10), Clock())
        for _ in range(3):
            s.record_request()
        assert [s.try_spend() for _ in range(2)] == [True, False]  # 1.5 allowed: one retry

    def test_spent_retries_expire_with_the_window(self) -> None:
        clock = Clock()
        s = BudgetState(RetryBudget(ratio=0.0, reserve_per_second=0.1, window=10), clock)
        assert s.try_spend() is True
        assert s.try_spend() is False
        clock.now += 10
        assert s.try_spend() is True

    def test_shadow_never_refuses_counts_what_it_would_have_refused_and_records_no_refused_retry(self) -> None:
        s = BudgetState(RetryBudget(ratio=0.0, reserve_per_second=0.1, window=10, mode="shadow"), Clock())
        assert [s.try_spend() for _ in range(4)] == [True] * 4
        assert s.take_shadow_refusals() == 3
        assert s.take_shadow_refusals() == 0

    def test_shadow_counts_mirror_an_enforced_budget_after_more_requests(self) -> None:
        policy = {"ratio": 0.5, "reserve_per_second": 0.1, "window": 10}
        shadow = BudgetState(RetryBudget(**policy, mode="shadow"), Clock())
        enforced = BudgetState(RetryBudget(**policy), Clock())
        for s in (shadow, enforced):
            s.try_spend()  # the reserve's one retry
            s.try_spend()  # refused (shadow: counted, not recorded)
            s.record_request()
            s.record_request()  # one more retry allowed
        assert enforced.try_spend() is True
        shadow.try_spend()
        assert shadow.take_shadow_refusals() == 1  # only the earlier refusal

    def test_idle_after_a_window_without_activity(self) -> None:
        clock = Clock()
        s = BudgetState(RetryBudget(window=10), clock)
        s.record_request()
        clock.now += 9
        assert s.idle() is False
        clock.now += 2
        assert s.idle() is True

    def test_try_spend_is_atomic_across_threads(self) -> None:
        def yielding_clock() -> float:
            time.sleep(0)  # release the GIL inside try_spend, where a race would bite
            return 100.0

        s = BudgetState(RetryBudget(ratio=0.0, reserve_per_second=0.5, window=10), yielding_clock)
        granted: list[bool] = []
        lock = threading.Lock()
        start = threading.Barrier(16)

        def worker() -> None:
            start.wait()
            for _ in range(8):
                ok = s.try_spend()
                with lock:
                    granted.append(ok)

        threads = [threading.Thread(target=worker) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sum(granted) == 5  # 0.5 per second over 10 seconds, never more


class TestEngine:
    def cfg(self) -> RetryConfig:
        return RetryConfig(jitter=False, backoff_base=1.0, max_retries=5)

    def test_begin_records_a_request(self) -> None:
        s = BudgetState(RetryBudget(ratio=1.0, reserve_per_second=0.0, window=10), Clock())
        e = RetryEngine(self.cfg(), "GET", budget=s)
        assert e.begin() == Proceed()
        assert e.observe(E503) == Sleep(1.0, Reason.BACKOFF)  # one request earned one retry
        assert e.observe(E503) == Stop(Reason.BUDGET)

    def test_a_first_attempt_is_never_refused(self) -> None:
        s = BudgetState(RetryBudget(ratio=0.0, reserve_per_second=0.0, window=10), Clock())
        assert RetryEngine(self.cfg(), "GET", budget=s).begin() == Proceed()

    def test_the_budget_is_asked_last(self) -> None:
        s = BudgetState(RetryBudget(ratio=0.0, reserve_per_second=0.1, window=10), Clock())
        e = RetryEngine(RetryConfig(max_retries=1), "GET", budget=s)
        e.begin()
        assert e.observe(E503) == Stop(Reason.ATTEMPTS)
        assert e.observe(Outcome(status=200)) == Stop(Reason.ACCEPTED)
        assert s.try_spend() is True  # nothing was spent by the stops above

    def test_shadow_mode_never_stops(self) -> None:
        s = BudgetState(RetryBudget(ratio=0.0, reserve_per_second=0.0, window=10, mode="shadow"), Clock())
        e = RetryEngine(self.cfg(), "GET", budget=s)
        e.begin()
        assert isinstance(e.observe(E503), Sleep)
        assert s.take_shadow_refusals() == 1

    def test_without_a_budget_nothing_changes(self) -> None:
        e = RetryEngine(self.cfg(), "GET")
        e.begin()
        assert [e.observe(E503) for _ in range(2)] == [Sleep(1.0, Reason.BACKOFF), Sleep(2.0, Reason.BACKOFF)]
