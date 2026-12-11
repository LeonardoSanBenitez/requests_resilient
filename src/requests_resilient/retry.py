"""Retry configuration and backoff strategies."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import requests

from requests_resilient.core import CircuitBreaker, Event, RetryBudget, backoff_delay, parse_retry_after, retry_delay

__all__ = ["RetryConfig", "parse_retry_after", "retry_after_header"]


def _default_is_retryable(response: requests.Response) -> bool:
    """Return True if the response should trigger a retry.

    Retries on 5xx server errors and 429 Too Many Requests.
    """
    return response.status_code >= 500 or response.status_code == 429


def header_value(response: object, name: str) -> str | None:
    """The raw value of header ``name`` on ``response``, or ``None``.

    Never raises because of the response object. A real ``requests.Response`` always has
    ``.headers``, but this library is handed test doubles and duck-typed fakes, and crashing
    on one would be a worse failure than missing a hint.
    """
    headers = getattr(response, "headers", None)
    if headers is None or not hasattr(headers, "get"):
        return None
    raw = headers.get(name)
    return raw if isinstance(raw, str) else None


def retry_after_header(response: object) -> str | None:
    """The raw ``Retry-After`` value of ``response``, or ``None``."""
    return header_value(response, "Retry-After")


def ratelimit_header(response: object) -> str | None:
    """The raw ``RateLimit`` value of ``response``, or ``None``."""
    return header_value(response, "RateLimit")


@dataclass
class RetryConfig:
    """Configuration for retry behaviour.

    Attributes:
        max_retries:      Maximum number of attempts (1 means no retries).
        backoff_base:     Base wait time in seconds between retries.
        backoff_factor:   Multiplier for exponential backoff. Set to 1.0 for
                          constant delay.
        backoff_max:      Upper cap on computed wait time (seconds).
        jitter:           If True, adds a uniform random fraction of the
                          computed wait to avoid thundering herd.
        is_retryable:     Callable that receives a ``requests.Response`` and
                          returns True when the response warrants a retry.
                          Defaults to retrying on 5xx and 429.
        retry_on_exception: If True, also retry on connection/timeout errors.
        respect_retry_after: If True (default), a ``Retry-After`` header on a
                          retryable response overrides the computed backoff.
                          The server knows when it will be ready and we do not.
        retry_after_max:  Longest ``Retry-After`` delay (seconds) this client is
                          willing to wait. If a server asks for longer, the
                          response is handed back to the caller instead of
                          blocking. See :meth:`wait_before_retry`.
        deadline:         The most time, in seconds, one request may take, attempts and
                          waits together; ``None`` (default) for no limit. Each attempt's
                          timeout is what is left, capped by any ``timeout`` you pass, and no
                          wait is started that would end past it. ``requests`` has no total
                          timeout per attempt (its ``timeout`` limits connecting and each wait
                          for bytes), so a server that trickles a body slowly can keep one
                          attempt running past the deadline; no retry starts after it.
        min_attempt_seconds: The least time left that is worth an attempt. A retry that
                          would start with less is not made. The default, 0.05, is a guess.
        respect_ratelimit: If True, a retryable response whose IETF ``RateLimit``
                          field shows a spent quota (``a=0``, or ``r=0`` in older drafts) waits
                          that quota's window (``w``, or ``t``) instead of the backoff, when it
                          has no usable ``Retry-After``. The window is capped by
                          ``retry_after_max`` and the deadline, as ``Retry-After`` is. Off by
                          default until 1.0, to keep the promise that a minor release changes
                          no existing behaviour.
        throttle_backoff_base: Base wait for a throttled response (429, or a spent
                          ``RateLimit`` quota) that names no wait. ``None`` (default) uses
                          ``backoff_base``. A rate limit usually needs longer than a failure:
                          for example ``backoff_base=0.05, throttle_backoff_base=1.0``.
        retry_budget:     A :class:`RetryBudget` shared by all requests a session sends to
                          one destination, so that retries cannot multiply the load on a
                          failing server. ``None`` (default) for no budget, until 1.0.
        circuit_breaker:  A :class:`CircuitBreaker` per destination: after enough recent
                          failures it refuses requests for a while, then lets a few probes
                          through. ``None`` (default) for no breaker, until 1.0.
        hooks:            Callables given an ``AttemptEvent`` after every attempt and a
                          ``RequestEvent`` when a request ends (see ``LoggingHook``). A hook
                          that raises is reported once and never breaks the request.
    """

    max_retries: int = 3
    backoff_base: float = 1.0
    backoff_factor: float = 2.0
    backoff_max: float = 60.0
    jitter: bool = True
    is_retryable: Callable[[requests.Response], bool] = field(default_factory=lambda: _default_is_retryable)
    retry_on_exception: bool = True
    respect_retry_after: bool = True
    retry_after_max: float = 120.0
    deadline: float | None = None
    min_attempt_seconds: float = 0.05
    respect_ratelimit: bool = False
    throttle_backoff_base: float | None = None
    retry_budget: RetryBudget | None = None
    circuit_breaker: CircuitBreaker | None = None
    hooks: Sequence[Callable[[Event], None]] = ()

    def __post_init__(self) -> None:
        if self.throttle_backoff_base is not None and not self.throttle_backoff_base >= 0:
            raise ValueError(f"throttle_backoff_base must be None or zero or more, got {self.throttle_backoff_base!r}")
        # Written as "not (x > 0)" so that NaN, which compares false with everything, fails too.
        if self.deadline is not None and not self.deadline > 0:
            raise ValueError(f"deadline must be None or a positive number of seconds, got {self.deadline!r}")
        if not self.min_attempt_seconds >= 0:
            raise ValueError(f"min_attempt_seconds must be zero or more, got {self.min_attempt_seconds!r}")

    def wait_for_attempt(self, attempt: int) -> float:
        """Compute the wait time (seconds) before the given attempt number.

        ``attempt`` is 1-indexed: attempt 1 is the first retry (after the
        initial request failed).

        Returns 0.0 for attempt 0 (before the first request).
        """
        return backoff_delay(self, attempt)

    def wait_before_retry(
        self,
        attempt: int,
        response: requests.Response | None = None,
    ) -> float | None:
        """Seconds to wait before *attempt*, or ``None`` to stop retrying.

        This is :meth:`wait_for_attempt` plus the server's opinion. When the
        previous response carried a usable ``Retry-After`` and
        ``respect_retry_after`` is set, that value wins outright: it is not
        combined with the exponential backoff and no jitter is applied,
        because the server named a time and second-guessing it is how a
        client earns a hard rate-limit ban.

        Args:
            attempt: 1-indexed retry number, as in :meth:`wait_for_attempt`.
            response: The most recent response, if the previous attempt
                produced one. Pass ``None`` after a connection error — a
                stale header must not steer the next wait.

        Returns:
            The number of seconds to sleep, or ``None`` when the server asked
            for longer than ``retry_after_max``.

        Returning ``None`` rather than silently capping the sleep is a
        deliberate choice. Sleeping *less* than the server asked for
        practically guarantees another 429, and blocking a library call for
        an hour because a header said so is worse than handing the response
        back: the caller can read the header, and decide to queue the work,
        fail the job, or wait. Raise ``retry_after_max`` if blocking is what
        you want.
        """
        return retry_delay(self, attempt, retry_after_header(response))
