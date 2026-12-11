"""The circuit breaker's state machine and the engine's use of it (design 0005)."""

from __future__ import annotations

import threading
import time

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from requests_resilient.core import (
    BreakerState,
    CallResult,
    CircuitBreaker,
    ErrorKind,
    Outcome,
    Proceed,
    Reason,
    RetryEngine,
    Sleep,
    Stop,
)
from requests_resilient.retry import RetryConfig

OK, FAIL, IGNORED = CallResult.SUCCESS, CallResult.FAILURE, CallResult.IGNORED
SMALL = CircuitBreaker(window=60, minimum_calls=4, failure_rate=0.5, open_for=30.0, half_open_probes=2)


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def call(b: BreakerState, result: CallResult, duration: float = 0.0) -> bool:
    """One call through the breaker: whether it was allowed."""
    permit = b.acquire()
    if permit is None:
        return False
    b.record(permit, result, duration)
    return True


def opened(clock: Clock, policy: CircuitBreaker = SMALL) -> BreakerState:
    b = BreakerState(policy, clock)
    for _ in range(policy.minimum_calls):
        call(b, FAIL)
    assert b.state == "open"
    return b


class TestPolicy:
    def test_defaults(self) -> None:
        p = CircuitBreaker()
        assert (p.window, p.minimum_calls, p.failure_rate, p.slow_call_after, p.slow_call_rate, p.open_for, p.half_open_probes, p.mode) == (
            60,
            20,
            0.5,
            None,
            1.0,
            30.0,
            3,
            "enforce",
        )

    @pytest.mark.parametrize(
        "kw",
        [
            {"window": 0},
            {"minimum_calls": 0},
            {"failure_rate": 0.0},
            {"failure_rate": 1.5},
            {"slow_call_after": -1.0},
            {"slow_call_rate": float("nan")},
            {"open_for": -1.0},
            {"half_open_probes": 0},
            {"mode": "off"},
        ],
    )
    def test_invalid(self, kw: dict[str, object]) -> None:
        with pytest.raises(ValueError):
            CircuitBreaker(**kw)  # type: ignore[arg-type]

    def test_retry_config_default_is_none(self) -> None:
        assert RetryConfig().circuit_breaker is None


class TestClosed:
    def test_never_opens_below_minimum_calls(self) -> None:
        b = BreakerState(SMALL, Clock())
        for _ in range(3):
            call(b, FAIL)
        assert b.state == "closed"

    def test_opens_at_the_failure_rate(self) -> None:
        b = BreakerState(SMALL, Clock())
        for r in (OK, OK, FAIL):
            call(b, r)
        assert b.state == "closed"
        call(b, FAIL)  # 2 of 4
        assert b.state == "open"

    def test_stays_closed_below_the_rate(self) -> None:
        b = BreakerState(SMALL, Clock())
        for r in (OK, OK, OK, FAIL, OK, FAIL):
            call(b, r)
        assert b.state == "closed"  # 2 of 6

    def test_ignored_calls_count_neither_way(self) -> None:
        b = BreakerState(SMALL, Clock())
        for _ in range(50):
            call(b, IGNORED)
        call(b, FAIL)
        assert b.state == "closed"

    def test_ignored_calls_neither_dilute_the_rate_nor_reach_the_minimum(self) -> None:
        b = BreakerState(SMALL, Clock())
        for r in (FAIL, FAIL, FAIL, IGNORED, IGNORED, IGNORED):
            call(b, r)
        assert b.state == "closed"  # three calls: below the minimum of four
        call(b, FAIL)
        assert b.state == "open"  # four of four failed; the ignored ones did not dilute it

    def test_old_failures_leave_the_window(self) -> None:
        clock = Clock()
        b = BreakerState(SMALL, clock)
        for _ in range(3):
            call(b, FAIL)
        clock.now += 60
        call(b, FAIL)
        assert b.state == "closed"

    def test_slow_calls_open_it_only_when_enabled(self) -> None:
        off = BreakerState(SMALL, Clock())
        for _ in range(4):
            call(off, OK, duration=100.0)
        assert off.state == "closed"
        policy = CircuitBreaker(minimum_calls=4, slow_call_after=5.0, slow_call_rate=0.75)
        on = BreakerState(policy, Clock())
        for d in (6.0, 6.0, 1.0, 6.0):
            call(on, OK, duration=d)
        assert on.state == "open"


class TestOpenAndHalfOpen:
    def test_open_refuses_until_open_for_has_passed(self) -> None:
        clock = Clock()
        b = opened(clock)
        assert b.acquire() is None
        clock.now += 29.9
        assert b.acquire() is None
        assert b.reopens_in() == pytest.approx(0.1)
        clock.now += 0.1
        assert b.acquire() is not None
        assert b.state == "half_open"

    def test_half_open_allows_only_the_probes(self) -> None:
        clock = Clock()
        b = opened(clock)
        clock.now += 30
        permits = [b.acquire(), b.acquire(), b.acquire()]
        assert permits[0] is not None and permits[1] is not None and permits[2] is None

    def test_probes_succeeding_close_it_with_a_fresh_window(self) -> None:
        clock = Clock()
        b = opened(clock)
        clock.now += 30
        assert call(b, OK) and call(b, OK)
        assert b.state == "closed"
        call(b, FAIL)  # the old failures are gone: one failure in one call
        assert b.state == "closed"

    def test_one_failed_probe_reopens_it(self) -> None:
        clock = Clock()
        b = opened(clock)
        clock.now += 30
        assert call(b, OK)
        assert call(b, FAIL)
        assert b.state == "open"
        assert b.acquire() is None

    def test_a_slow_probe_reopens_it_when_slow_calls_count(self) -> None:
        clock = Clock()
        policy = CircuitBreaker(minimum_calls=2, open_for=10.0, half_open_probes=1, slow_call_after=5.0)
        b = opened(clock, policy)
        clock.now += 10
        call(b, OK, duration=9.0)
        assert b.state == "open"

    def test_an_ignored_probe_frees_its_slot(self) -> None:
        clock = Clock()
        b = opened(clock)
        clock.now += 30
        assert call(b, IGNORED) and call(b, IGNORED)
        assert b.state == "half_open"
        assert call(b, OK) and call(b, OK)
        assert b.state == "closed"

    def test_a_probe_that_never_reports_back_expires(self) -> None:
        clock = Clock()
        b = opened(clock)
        clock.now += 30
        lost = [b.acquire(), b.acquire()]
        assert all(p is not None for p in lost)
        assert b.acquire() is None
        clock.now += 30  # the leases run out
        assert b.acquire() is not None

    def test_an_expired_probe_reporting_late_counts_for_nothing(self) -> None:
        clock = Clock()
        b = opened(clock)
        clock.now += 30
        late = b.acquire()
        assert late is not None
        clock.now += 30
        b.record(late, FAIL, 0.0)
        assert b.state == "half_open"

    def test_a_call_started_while_closed_and_reported_after_opening_is_ignored(self) -> None:
        clock = Clock()
        b = BreakerState(SMALL, clock)
        straggler = b.acquire()
        assert straggler is not None
        for _ in range(4):
            call(b, FAIL)
        clock.now += 30
        probe = b.acquire()
        assert probe is not None
        b.record(straggler, FAIL, 0.0)  # from the old generation: must not reopen
        assert b.state == "half_open"

    def test_a_straggler_reporting_after_the_breaker_closed_again_is_ignored(self) -> None:
        clock = Clock()
        policy = CircuitBreaker(minimum_calls=1, open_for=30.0, half_open_probes=1)
        b = BreakerState(policy, clock)
        straggler = b.acquire()
        assert straggler is not None
        call(b, FAIL)  # opens
        clock.now += 30
        call(b, OK)  # the probe closes it, with a fresh window
        assert b.state == "closed"
        b.record(straggler, FAIL, 0.0)  # from two generations ago
        assert b.state == "closed"

    def test_transitions_are_reported_once(self) -> None:
        clock = Clock()
        b = opened(clock)
        clock.now += 30
        call(b, OK)
        call(b, OK)
        assert b.take_transitions() == ["open", "half_open", "closed"]
        assert b.take_transitions() == []

    def test_half_open_probes_are_bounded_across_threads(self) -> None:
        # The probe table's len() reads the size, then pauses before answering, so without the
        # lock other threads run between "is there a free slot?" and "take it", and more probes
        # than allowed get in.
        class YieldingDict(dict[int, float]):
            def __len__(self) -> int:
                n = super().__len__()  # read now, answer after a pause: the window a race needs
                time.sleep(0.001)
                return n

        clock = Clock()
        b = opened(clock)
        b._probes = YieldingDict()
        clock.now += 30
        granted: list[object] = []
        lock = threading.Lock()
        barrier = threading.Barrier(4)

        def worker() -> None:
            barrier.wait()
            for _ in range(5):
                p = b.acquire()
                if p is not None:
                    with lock:
                        granted.append(p)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(granted) == SMALL.half_open_probes


class TestShadow:
    def test_shadow_never_refuses_but_runs_the_machine(self) -> None:
        clock = Clock()
        b = BreakerState(CircuitBreaker(minimum_calls=2, open_for=10.0, half_open_probes=1, mode="shadow"), clock)
        call(b, FAIL)
        call(b, FAIL)
        assert b.state == "open"
        assert all(call(b, FAIL) for _ in range(5))  # allowed, and not counted: still open, not reset
        assert b.state == "open"
        assert b.take_shadow_refusals() == 5
        clock.now += 10
        call(b, OK)
        assert b.state == "closed"


class TestEngine:
    def cfg(self) -> RetryConfig:
        return RetryConfig(jitter=False, backoff_base=1.0, max_retries=3)

    def test_an_open_breaker_refuses_the_first_attempt(self) -> None:
        b = opened(Clock())
        assert RetryEngine(self.cfg(), "GET", breaker=b).begin() == Stop(Reason.CIRCUIT_OPEN)

    def test_an_open_breaker_refuses_a_retry_at_resume(self) -> None:
        clock = Clock()
        policy = CircuitBreaker(minimum_calls=1, open_for=30.0)
        b = BreakerState(policy, clock)
        e = RetryEngine(self.cfg(), "GET", breaker=b, clock=clock)
        assert e.begin() == Proceed()
        assert e.observe(Outcome(status=503, retryable=True)) == Sleep(1.0, Reason.BACKOFF)  # this failure opened it
        clock.now += 1
        assert e.resume() == Stop(Reason.CIRCUIT_OPEN)

    @pytest.mark.parametrize(
        ("outcome", "expected"),
        [
            (Outcome(status=200), "closed"),
            (Outcome(status=404), "closed"),
            (Outcome(status=500, retryable=True), "open"),
            (Outcome(error=ErrorKind.CONNECTION), "open"),
            (Outcome(error=ErrorKind.TIMEOUT), "open"),
            (Outcome(status=429, retryable=True), "closed"),
            (Outcome(status=503, retryable=True, ratelimit='"d";a=0'), "closed"),
        ],
    )
    def test_how_outcomes_count(self, outcome: Outcome, expected: str) -> None:
        b = BreakerState(CircuitBreaker(minimum_calls=1), Clock())
        e = RetryEngine(RetryConfig(max_retries=1), "GET", breaker=b)
        e.begin()
        e.observe(outcome)
        assert b.state == expected

    def test_the_engine_measures_duration_for_slow_calls(self) -> None:
        clock = Clock()
        b = BreakerState(CircuitBreaker(minimum_calls=1, slow_call_after=5.0), clock)
        e = RetryEngine(RetryConfig(max_retries=1), "GET", breaker=b, clock=clock)
        e.begin()
        clock.now += 6
        e.observe(Outcome(status=200))
        assert b.state == "open"

    def test_a_refused_request_is_not_counted_by_the_budget(self) -> None:
        from requests_resilient.core import BudgetState, RetryBudget

        budget = BudgetState(RetryBudget(ratio=1.0, reserve_per_second=0.0), Clock())
        e = RetryEngine(self.cfg(), "GET", breaker=opened(Clock()), budget=budget)
        assert e.begin() == Stop(Reason.CIRCUIT_OPEN)
        assert budget.try_spend() is False  # no request was recorded, so no retry was earned


# A property: whatever happens, the breaker never grants more concurrent probes than allowed,
# never opens with fewer than minimum_calls calls in a closed window, and never refuses while closed.
st_event = st.one_of(
    st.tuples(st.just("call"), st.sampled_from([OK, FAIL, IGNORED])),
    st.tuples(st.just("acquire"), st.just(OK)),
    st.tuples(st.just("tick"), st.sampled_from([0.5, 5.0, 30.0, 61.0])),
)


@given(st.lists(st_event, max_size=60))
@settings(derandomize=True, max_examples=400, deadline=None, database=None)
def test_breaker_invariants(events: list[tuple[str, object]]) -> None:
    clock = Clock()
    b = BreakerState(SMALL, clock)
    for kind, arg in events:
        before = b.state
        if kind == "tick":
            assert isinstance(arg, float)
            clock.now += arg
            continue
        permit = b.acquire()
        assert b.probes_in_flight() <= SMALL.half_open_probes
        if before == "closed":
            assert permit is not None
        if permit is None:
            continue
        if kind == "acquire":  # a call that never reports back
            continue
        assert isinstance(arg, CallResult)
        b.record(permit, arg, 0.0)
        if before == "closed" and b.state == "open":
            assert b.calls_in_window() >= SMALL.minimum_calls
