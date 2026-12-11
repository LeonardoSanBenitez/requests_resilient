"""The engine's deadline and idempotency-key decisions (design 0002), on a fake clock."""

from __future__ import annotations

import math

import pytest

from requests_resilient.core import (
    ErrorKind,
    Outcome,
    Proceed,
    Reason,
    RetryEngine,
    Sleep,
    Stop,
)
from requests_resilient.retry import RetryConfig

E500 = Outcome(status=500, retryable=True)
OK = Outcome(status=200)
TIMEOUT = Outcome(error=ErrorKind.TIMEOUT)


class FakeClock:
    """A monotonic clock that moves only when the test says so."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def cfg(**kw: object) -> RetryConfig:
    kw.setdefault("jitter", False)
    return RetryConfig(**kw)  # type: ignore[arg-type]


def engine(clock: FakeClock, method: str = "GET", **kw: object) -> RetryEngine:
    return RetryEngine(cfg(**kw), method, clock=clock)


class TestWithoutADeadline:
    def test_begin_and_resume_proceed_with_no_timeout(self) -> None:
        clock = FakeClock()
        e = engine(clock, max_retries=3)
        assert e.begin() == Proceed()
        assert e.begin() == Proceed(timeout=None)
        assert isinstance(e.observe(E500), Sleep)
        clock.advance(10_000)
        assert e.resume() == Proceed(timeout=None)

    def test_time_passing_changes_nothing(self) -> None:
        clock = FakeClock()
        e = engine(clock, max_retries=3, backoff_base=1.0)
        e.begin()
        clock.advance(10_000)
        assert e.observe(E500) == Sleep(1.0, Reason.BACKOFF)


class TestDeadline:
    def test_the_first_attempt_gets_the_whole_deadline(self) -> None:
        e = engine(FakeClock(), deadline=10.0)
        assert e.begin() == Proceed(timeout=10.0)

    def test_the_first_attempt_runs_even_when_the_deadline_is_below_the_floor(self) -> None:
        e = engine(FakeClock(), deadline=0.01, min_attempt_seconds=0.05)
        assert e.begin() == Proceed(timeout=pytest.approx(0.01))

    def test_attempts_still_cap_before_the_deadline_does(self) -> None:
        e = engine(FakeClock(), max_retries=0, deadline=10.0)
        assert e.begin() == Stop(Reason.ATTEMPTS)

    def test_resume_gives_what_remains(self) -> None:
        clock = FakeClock()
        e = engine(clock, max_retries=5, backoff_base=1.0, deadline=10.0)
        e.begin()
        clock.advance(2.0)  # the attempt
        assert e.observe(E500) == Sleep(1.0, Reason.BACKOFF)
        clock.advance(1.0)  # the sleep
        assert e.resume() == Proceed(timeout=pytest.approx(7.0))

    def test_a_wait_that_would_end_past_the_deadline_stops(self) -> None:
        clock = FakeClock()
        e = engine(clock, max_retries=5, backoff_base=4.0, deadline=10.0)
        e.begin()
        clock.advance(7.0)
        assert e.observe(E500) == Stop(Reason.DEADLINE)

    def test_a_wait_that_leaves_less_than_the_floor_stops(self) -> None:
        clock = FakeClock()
        e = engine(clock, max_retries=5, backoff_base=1.0, deadline=10.0, min_attempt_seconds=0.5)
        e.begin()
        clock.advance(8.6)  # 1.4 left, the wait takes 1.0, 0.4 would remain
        assert e.observe(E500) == Stop(Reason.DEADLINE)

    def test_a_wait_that_leaves_exactly_the_floor_is_allowed(self) -> None:
        clock = FakeClock()
        e = engine(clock, max_retries=5, backoff_base=1.0, deadline=10.0, min_attempt_seconds=0.5)
        e.begin()
        clock.advance(8.5)
        assert e.observe(E500) == Sleep(1.0, Reason.BACKOFF)
        clock.advance(1.0)
        assert e.resume() == Proceed(timeout=pytest.approx(0.5))

    def test_a_wait_is_never_shortened_to_fit(self) -> None:
        clock = FakeClock()
        e = engine(clock, max_retries=5, backoff_base=8.0, deadline=10.0, min_attempt_seconds=0.0)
        e.begin()
        clock.advance(3.0)  # 7 left, the backoff wants 8
        assert e.observe(E500) == Stop(Reason.DEADLINE)

    def test_a_retry_after_beyond_the_deadline_stops_with_deadline(self) -> None:
        clock = FakeClock()
        e = engine(clock, max_retries=5, deadline=10.0, retry_after_max=120.0)
        e.begin()
        assert e.observe(Outcome(status=429, retryable=True, retry_after="30")) == Stop(Reason.DEADLINE)

    def test_a_retry_after_beyond_both_caps_reports_the_older_one(self) -> None:
        e = engine(FakeClock(), max_retries=5, deadline=10.0, retry_after_max=5.0)
        e.begin()
        assert e.observe(Outcome(status=429, retryable=True, retry_after="30")) == Stop(Reason.RETRY_AFTER_TOO_LONG)

    def test_attempts_running_out_first_report_attempts(self) -> None:
        e = engine(FakeClock(), max_retries=1, deadline=10.0)
        e.begin()
        assert e.observe(E500) == Stop(Reason.ATTEMPTS)

    def test_an_attempt_that_returns_after_the_deadline_is_not_retried(self) -> None:
        clock = FakeClock()
        e = engine(clock, max_retries=5, backoff_base=0.0, deadline=10.0, min_attempt_seconds=0.0)
        e.begin()
        clock.advance(12.0)  # a trickling body outlived the per-read timeout
        assert e.observe(TIMEOUT) == Stop(Reason.DEADLINE)

    def test_zero_floor_and_zero_wait_at_the_exact_deadline_stops(self) -> None:
        clock = FakeClock()
        e = engine(clock, max_retries=5, backoff_base=0.0, deadline=10.0, min_attempt_seconds=0.0)
        e.begin()
        clock.advance(10.0)
        assert e.observe(E500) == Stop(Reason.DEADLINE)

    def test_resume_stops_when_the_sleep_overran(self) -> None:
        clock = FakeClock()
        e = engine(clock, max_retries=5, backoff_base=1.0, deadline=10.0, min_attempt_seconds=0.05)
        e.begin()
        clock.advance(5.0)
        assert e.observe(E500) == Sleep(1.0, Reason.BACKOFF)
        clock.advance(4.99)  # the process was descheduled: 0.01 left
        assert e.resume() == Stop(Reason.DEADLINE)

    def test_the_deadline_starts_when_the_engine_is_made(self) -> None:
        clock = FakeClock()
        e = engine(clock, deadline=10.0)
        clock.advance(4.0)
        assert e.begin() == Proceed(timeout=pytest.approx(6.0))

    def test_accepted_and_refused_responses_are_unaffected(self) -> None:
        clock = FakeClock()
        e = engine(clock, deadline=10.0)
        e.begin()
        clock.advance(50.0)
        assert e.observe(OK) == Stop(Reason.ACCEPTED)
        assert engine(clock, "POST", deadline=10.0).observe(E500) == Stop(Reason.NON_IDEMPOTENT)


class TestDeadlineConfig:
    @pytest.mark.parametrize("bad", [0.0, -1.0, math.nan])
    def test_deadline_must_be_positive(self, bad: float) -> None:
        with pytest.raises(ValueError, match="deadline"):
            RetryConfig(deadline=bad)

    @pytest.mark.parametrize("bad", [-0.1, math.nan])
    def test_floor_must_be_non_negative(self, bad: float) -> None:
        with pytest.raises(ValueError, match="min_attempt_seconds"):
            RetryConfig(min_attempt_seconds=bad)

    def test_defaults_keep_todays_behaviour(self) -> None:
        c = RetryConfig()
        assert c.deadline is None
        assert c.min_attempt_seconds == 0.05


class TestIdempotencyKey:
    @pytest.mark.parametrize("method", ["POST", "PATCH", "post"])
    def test_a_key_makes_an_unsafe_method_repeatable(self, method: str) -> None:
        e = RetryEngine(cfg(), method, has_idempotency_key=True)
        assert isinstance(e.observe(E500), Sleep)
        e = RetryEngine(cfg(), method, has_idempotency_key=True)
        assert isinstance(e.observe(Outcome(error=ErrorKind.CONNECTION)), Sleep)

    def test_without_a_key_it_is_not(self) -> None:
        assert RetryEngine(cfg(), "POST", has_idempotency_key=False).observe(E500) == Stop(Reason.NON_IDEMPOTENT)

    def test_the_legacy_opt_in_still_forces_it(self) -> None:
        assert isinstance(RetryEngine(cfg(), "POST", retry_non_idempotent=True).observe(E500), Sleep)

    def test_a_key_covers_methods_outside_the_opt_in(self) -> None:
        assert isinstance(RetryEngine(cfg(), "LOCK", has_idempotency_key=True).observe(E500), Sleep)
