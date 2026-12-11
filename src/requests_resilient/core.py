"""The retry decision engine, with no I/O.

This module decides; it never sleeps, never opens a socket, and imports nothing outside the
standard library, so the same engine can drive any HTTP client, synchronous or asynchronous.
An adapter (``ResilientSession`` is the first) runs a small loop: ask the engine, do the I/O
it cannot do, report what happened, repeat::

    engine = RetryEngine(config, method)
    decision = engine.begin()
    while not isinstance(decision, Stop):
        if isinstance(decision, Sleep):
            sleep(decision.seconds)
            decision = engine.resume()  # re-reads the clock: the sleep may have overrun
            continue
        outcome = ...  # one attempt, limited by decision.timeout, described as an Outcome
        decision = engine.observe(outcome)
    # decision.reason says why it stopped; the adapter returns or raises accordingly

The interface is provisional until 1.0.
"""

from __future__ import annotations

import enum
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Protocol

__all__ = [
    "ErrorKind",
    "Outcome",
    "Proceed",
    "Sleep",
    "Stop",
    "Decision",
    "Reason",
    "RetrySettings",
    "RetryEngine",
    "IDEMPOTENT_METHODS",
    "backoff_delay",
    "parse_retry_after",
    "retry_delay",
]

#: HTTP methods that are safe to repeat without side effects.
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
#: Methods that become retryable when the caller opts in.
OPT_IN_METHODS = frozenset({"POST", "PATCH"})


class ErrorKind(enum.Enum):
    """A failed attempt that produced no response."""

    CONNECTION = "connection"
    TIMEOUT = "timeout"


class Reason(enum.Enum):
    """Why the engine asked for a wait, or why it stopped."""

    # Sleep reasons
    BACKOFF = "backoff"
    RETRY_AFTER = "retry_after"
    # Stop reasons
    ACCEPTED = "accepted"  # the response is not retryable: hand it back
    NON_IDEMPOTENT = "non_idempotent"  # retryable response, but the method may not be repeated
    ERROR_NOT_RETRYABLE = "error_not_retryable"  # connection error that may not be retried
    ATTEMPTS = "attempts"  # every allowed attempt has been made
    RETRY_AFTER_TOO_LONG = "retry_after_too_long"  # the server asked for more than retry_after_max
    DEADLINE = "deadline"  # another attempt would not fit in what is left of the deadline


@dataclass(frozen=True)
class Outcome:
    """What one attempt produced, described without any client's objects.

    Exactly one of ``status`` and ``error`` is set. ``retryable`` is the caller's
    classification of a response (``RetryConfig.is_retryable``) and is ignored for errors.
    ``retry_after`` is the raw ``Retry-After`` header value, if the response had one.
    """

    status: int | None = None
    error: ErrorKind | None = None
    retryable: bool = False
    retry_after: str | None = None

    def __post_init__(self) -> None:
        if (self.status is None) == (self.error is None):
            raise ValueError("an Outcome has exactly one of status and error")


@dataclass(frozen=True)
class Proceed:
    """Make the next attempt now.

    ``timeout`` is the time left before the deadline, in seconds, which the adapter uses as the
    attempt's timeout; ``None`` when there is no deadline.
    """

    timeout: float | None = None


@dataclass(frozen=True)
class Sleep:
    """Wait ``seconds``, then make the next attempt."""

    seconds: float
    reason: Reason


@dataclass(frozen=True)
class Stop:
    """Make no further attempt."""

    reason: Reason


Decision = Proceed | Sleep | Stop


class RetrySettings(Protocol):
    """The numbers the engine reads. ``RetryConfig`` satisfies it."""

    max_retries: int
    backoff_base: float
    backoff_factor: float
    backoff_max: float
    jitter: bool
    retry_on_exception: bool
    respect_retry_after: bool
    retry_after_max: float
    deadline: float | None
    min_attempt_seconds: float


def backoff_delay(settings: RetrySettings, attempt: int) -> float:
    """Seconds to wait before retry number ``attempt`` (1-indexed); 0.0 for ``attempt <= 0``.

    ``min(base * factor ** (attempt - 1), max)``, then, with jitter, scaled by a uniform
    factor in [0.5, 1.0). A growth too large for a float is the cap, never an error.
    """
    if attempt <= 0:
        return 0.0
    if settings.backoff_base == 0:
        return 0.0
    try:
        raw = min(settings.backoff_base * float(settings.backoff_factor ** (attempt - 1)), settings.backoff_max)
    except OverflowError:
        raw = settings.backoff_max
    if settings.jitter:
        raw = raw * (0.5 + random.random() * 0.5)
    return raw


def retry_delay(settings: RetrySettings, attempt: int, retry_after: object = None) -> float | None:
    """Seconds to wait before retry ``attempt``, or ``None`` when the server asked for longer
    than ``retry_after_max``.

    A usable ``retry_after`` header value wins outright over the backoff when
    ``respect_retry_after`` is set; see ``RetryConfig.wait_before_retry`` for the reasoning.
    """
    if settings.respect_retry_after:
        hinted = parse_retry_after(retry_after)
        if hinted is not None:
            if hinted > settings.retry_after_max:
                return None
            return hinted
    return backoff_delay(settings, attempt)


def parse_retry_after(value: object, now: datetime | None = None) -> float | None:
    """Parse a ``Retry-After`` header value into a delay in seconds.

    RFC 9110 allows two forms, and real servers send both:

    * ``delay-seconds`` — a non-negative integer, e.g. ``Retry-After: 120``
    * ``HTTP-date``     — e.g. ``Retry-After: Wed, 21 Oct 2026 07:28:00 GMT``

    Args:
        value: The raw header value. Anything that is not a string (missing
            header, or a mock in a test) yields ``None`` rather than raising.
        now: Reference time for the date form; defaults to the current UTC
            time. Injectable so the behaviour is testable without freezing
            the clock.

    Returns:
        The delay in seconds, never negative; ``0.0`` for a date already in
        the past. ``None`` if the value is absent or unparseable, which means
        "no usable hint, fall back to the configured backoff".

    A malformed header is deliberately not an error: a server sending
    ``Retry-After: soon`` should degrade to normal backoff, not break the
    caller's request.
    """
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None

    # delay-seconds. RFC says integer; some servers send a float, so accept both
    # and let the caller benefit rather than punishing them for a lax server.
    try:
        seconds = float(raw)
    except ValueError:
        pass
    else:
        if seconds != seconds or seconds in (float("inf"), float("-inf")):  # NaN / inf
            return None
        return max(0.0, seconds)

    # HTTP-date
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if when is None:  # older Pythons returned None instead of raising
        return None
    if when.tzinfo is None:  # obsolete formats may omit the zone; RFC says GMT
        when = when.replace(tzinfo=timezone.utc)

    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    return max(0.0, (when - reference).total_seconds())


class RetryEngine:
    """Decides, attempt by attempt, whether one request is retried and after how long.

    One engine serves one logical request. It reads ``settings`` at each decision, holds the
    attempt count and the ``Retry-After`` hint between attempts, and never performs I/O. It reads
    the clock, but never sleeps.

    The deadline (``settings.deadline``) starts when the engine is made and is fixed from then
    on. It never shortens a wait: when a wait would leave less than
    ``settings.min_attempt_seconds`` for the next attempt, the engine stops instead.

    Args:
        settings: retry parameters (a ``RetryConfig``, or anything with the same fields).
        method: the HTTP method, any case.
        retry_non_idempotent: also retry POST and PATCH (``ResilientSession(retry_on_post=True)``),
            whether or not the server could tell a repeat apart. Unsafe; kept for compatibility.
        has_idempotency_key: the request carries an idempotency key, so the server can recognise
            a repeat and the request may be retried whatever its method.
        clock: seconds from any fixed point, never going backwards; ``time.monotonic`` (looked up
            when the engine is made) by default. Injectable for tests.
    """

    def __init__(
        self,
        settings: RetrySettings,
        method: str,
        retry_non_idempotent: bool = False,
        *,
        has_idempotency_key: bool = False,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.settings = settings
        self.method = method.upper()
        self.repeatable = self.method in IDEMPOTENT_METHODS or has_idempotency_key or (retry_non_idempotent and self.method in OPT_IN_METHODS)
        self.attempts = 0
        self._clock = clock if clock is not None else time.monotonic
        self._deadline_at: float | None = None
        if settings.deadline is not None:
            self._deadline_at = self._clock() + settings.deadline
        # The Retry-After of the most recent attempt. Cleared by a connection error: a stale
        # header from an earlier response must not steer the wait after a failure.
        self._hint: str | None = None

    def remaining(self) -> float | None:
        """Seconds left before the deadline (negative once past it), or ``None`` without one."""
        if self._deadline_at is None:
            return None
        return self._deadline_at - self._clock()

    def begin(self) -> Proceed | Stop:
        """The first decision: attempt now, or not at all when no attempt is allowed.

        The first attempt always gets whatever is left of the deadline, however little: there
        is nothing yet to hand back instead.
        """
        if self.settings.max_retries <= 0:
            return Stop(Reason.ATTEMPTS)
        return Proceed(timeout=self.remaining())

    def resume(self) -> Proceed | Stop:
        """The decision after a ``Sleep`` has been served: attempt now, with what is left.

        Stops with ``DEADLINE`` when the sleep overran so far that less than the floor remains.
        """
        left = self.remaining()
        if left is not None and not self._fits(left):
            return Stop(Reason.DEADLINE)
        return Proceed(timeout=left)

    def _fits(self, left: float) -> bool:
        """Whether an attempt that starts with ``left`` seconds remaining is worth making."""
        return left > 0 and left >= self.settings.min_attempt_seconds

    def observe(self, outcome: Outcome) -> Sleep | Stop:
        """Record one attempt's outcome and decide what happens next."""
        self.attempts += 1
        if outcome.error is not None:
            self._hint = None
            if not (self.repeatable and self.settings.retry_on_exception):
                return Stop(Reason.ERROR_NOT_RETRYABLE)
        else:
            self._hint = outcome.retry_after
            if not outcome.retryable:
                return Stop(Reason.ACCEPTED)
            if not self.repeatable:
                return Stop(Reason.NON_IDEMPOTENT)
        if self.attempts >= self.settings.max_retries:
            return Stop(Reason.ATTEMPTS)
        hinted = self.settings.respect_retry_after and parse_retry_after(self._hint) is not None
        wait = retry_delay(self.settings, self.attempts, self._hint)
        if wait is None:
            return Stop(Reason.RETRY_AFTER_TOO_LONG)
        left = self.remaining()
        if left is not None and not self._fits(left - wait):
            return Stop(Reason.DEADLINE)
        return Sleep(wait, Reason.RETRY_AFTER if hinted else Reason.BACKOFF)
