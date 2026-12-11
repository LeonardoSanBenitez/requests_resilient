"""The engine tells throttling from failure, and hears a spent RateLimit quota (design 0003)."""

from __future__ import annotations

import pytest

from requests_resilient.core import ErrorKind, Outcome, Reason, RetryEngine, Sleep, Stop
from requests_resilient.retry import RetryConfig

SPENT = '"default";a=0;w=30'


def cfg(**kw: object) -> RetryConfig:
    kw.setdefault("jitter", False)
    kw.setdefault("backoff_base", 1.0)
    kw.setdefault("backoff_factor", 2.0)
    kw.setdefault("respect_ratelimit", True)  # off by default until 1.0; these tests are about it
    return RetryConfig(**kw)  # type: ignore[arg-type]


def first(config: RetryConfig, outcome: Outcome) -> Sleep | Stop:
    return RetryEngine(config, "GET").observe(outcome)


class TestThrottledOrFailed:
    def test_a_429_waits_on_the_backoff_as_throttled(self) -> None:
        assert first(cfg(), Outcome(status=429, retryable=True)) == Sleep(1.0, Reason.THROTTLED)

    def test_a_503_waits_on_the_backoff_as_a_failure(self) -> None:
        assert first(cfg(), Outcome(status=503, retryable=True)) == Sleep(1.0, Reason.BACKOFF)

    def test_a_503_with_a_spent_quota_but_no_window_is_throttled(self) -> None:
        assert first(cfg(), Outcome(status=503, retryable=True, ratelimit='"d";a=0')) == Sleep(1.0, Reason.THROTTLED)

    def test_a_503_with_quota_left_is_a_failure(self) -> None:
        assert first(cfg(), Outcome(status=503, retryable=True, ratelimit='"d";a=4;w=30')) == Sleep(1.0, Reason.BACKOFF)

    def test_throttling_has_its_own_base_when_set(self) -> None:
        c = cfg(backoff_base=0.05, throttle_backoff_base=2.0)
        e = RetryEngine(c, "GET")
        assert e.observe(Outcome(status=429, retryable=True)) == Sleep(2.0, Reason.THROTTLED)
        assert e.observe(Outcome(status=503, retryable=True)) == Sleep(0.1, Reason.BACKOFF)
        assert e.observe(Outcome(status=429, retryable=True)) == Stop(Reason.ATTEMPTS)

    def test_the_throttle_base_grows_like_the_backoff(self) -> None:
        e = RetryEngine(cfg(max_retries=4, backoff_base=0.05, throttle_backoff_base=2.0), "GET")
        waits = [e.observe(Outcome(status=429, retryable=True)) for _ in range(3)]
        assert waits == [Sleep(2.0, Reason.THROTTLED), Sleep(4.0, Reason.THROTTLED), Sleep(8.0, Reason.THROTTLED)]

    def test_without_a_throttle_base_the_waits_are_todays(self) -> None:
        e = RetryEngine(cfg(max_retries=4), "GET")
        waits = [e.observe(Outcome(status=s, retryable=True)) for s in (429, 503, 429)]
        assert [w.seconds for w in waits if isinstance(w, Sleep)] == [1.0, 2.0, 4.0]

    def test_a_connection_error_after_a_429_is_a_failure(self) -> None:
        e = RetryEngine(cfg(max_retries=4), "GET")
        e.observe(Outcome(status=429, retryable=True, ratelimit=SPENT, retry_after="3"))
        assert e.observe(Outcome(error=ErrorKind.CONNECTION)) == Sleep(2.0, Reason.BACKOFF)


class TestRateLimitHint:
    def test_a_spent_window_replaces_the_backoff(self) -> None:
        assert first(cfg(), Outcome(status=429, retryable=True, ratelimit=SPENT)) == Sleep(30.0, Reason.RATELIMIT)

    def test_the_hint_gets_no_jitter(self) -> None:
        assert first(cfg(jitter=True), Outcome(status=429, retryable=True, ratelimit=SPENT)) == Sleep(30.0, Reason.RATELIMIT)

    def test_retry_after_takes_precedence(self) -> None:
        o = Outcome(status=429, retryable=True, ratelimit=SPENT, retry_after="5")
        assert first(cfg(), o) == Sleep(5.0, Reason.RETRY_AFTER)

    def test_an_unusable_retry_after_lets_the_hint_through(self) -> None:
        o = Outcome(status=429, retryable=True, ratelimit=SPENT, retry_after="soon")
        assert first(cfg(), o) == Sleep(30.0, Reason.RATELIMIT)

    def test_ignored_retry_after_lets_the_hint_through(self) -> None:
        o = Outcome(status=429, retryable=True, ratelimit=SPENT, retry_after="5")
        assert first(cfg(respect_retry_after=False), o) == Sleep(30.0, Reason.RATELIMIT)

    def test_the_hint_is_capped_by_retry_after_max(self) -> None:
        o = Outcome(status=429, retryable=True, ratelimit='"day";a=0;w=86400')
        assert first(cfg(retry_after_max=120.0), o) == Stop(Reason.RETRY_AFTER_TOO_LONG)

    def test_the_hint_is_capped_by_the_deadline(self) -> None:
        now = [0.0]
        e = RetryEngine(cfg(deadline=10.0), "GET", clock=lambda: now[0])
        assert e.observe(Outcome(status=429, retryable=True, ratelimit=SPENT)) == Stop(Reason.DEADLINE)

    def test_respect_ratelimit_off_ignores_the_window_but_still_counts_throttling(self) -> None:
        o = Outcome(status=503, retryable=True, ratelimit=SPENT)
        assert first(cfg(respect_ratelimit=False), o) == Sleep(1.0, Reason.THROTTLED)

    def test_a_malformed_field_is_ignored(self) -> None:
        o = Outcome(status=503, retryable=True, ratelimit="limit=10, remaining=0, reset=10")
        assert first(cfg(), o) == Sleep(1.0, Reason.BACKOFF)

    def test_a_hint_on_an_accepted_response_does_nothing(self) -> None:
        assert first(cfg(), Outcome(status=200, ratelimit=SPENT)) == Stop(Reason.ACCEPTED)

    def test_a_zero_window_retries_at_once(self) -> None:
        assert first(cfg(), Outcome(status=429, retryable=True, ratelimit='"d";a=0;w=0')) == Sleep(0.0, Reason.RATELIMIT)


class TestConfig:
    @pytest.mark.parametrize("bad", [-1.0, float("nan")])
    def test_throttle_base_must_be_non_negative(self, bad: float) -> None:
        with pytest.raises(ValueError, match="throttle_backoff_base"):
            RetryConfig(throttle_backoff_base=bad)

    def test_defaults(self) -> None:
        c = RetryConfig()
        assert c.respect_ratelimit is False
        assert c.throttle_backoff_base is None
