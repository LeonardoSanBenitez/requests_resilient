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

import base64
import enum
import math
import random
import threading
import time
import uuid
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
    "BudgetState",
    "RetryBudget",
    "SlidingWindow",
    "BreakerState",
    "CallResult",
    "CircuitBreaker",
    "Permit",
    "AttemptEvent",
    "RequestEvent",
    "Event",
    "RateLimitHint",
    "parse_structured_list",
    "ratelimit_hint",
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
    BACKOFF = "backoff"  # a failure: the configured backoff
    THROTTLED = "throttled"  # throttling (429, or a spent RateLimit quota): the backoff
    RETRY_AFTER = "retry_after"
    RATELIMIT = "ratelimit"  # the window of a spent RateLimit quota
    # Stop reasons
    ACCEPTED = "accepted"  # the response is not retryable: hand it back
    NON_IDEMPOTENT = "non_idempotent"  # retryable response, but the method may not be repeated
    ERROR_NOT_RETRYABLE = "error_not_retryable"  # connection error that may not be retried
    ATTEMPTS = "attempts"  # every allowed attempt has been made
    RETRY_AFTER_TOO_LONG = "retry_after_too_long"  # the server asked for more than retry_after_max
    CIRCUIT_OPEN = "circuit_open"  # the destination's circuit breaker refused the attempt (design 0005)
    BUDGET = "budget"  # the retry budget for this destination is spent (design 0004)
    DEADLINE = "deadline"  # another attempt would not fit in what is left of the deadline


@dataclass(frozen=True)
class Outcome:
    """What one attempt produced, described without any client's objects.

    Exactly one of ``status`` and ``error`` is set. ``retryable`` is the caller's
    classification of a response (``RetryConfig.is_retryable``) and is ignored for errors.
    ``retry_after`` and ``ratelimit`` are the raw ``Retry-After`` and ``RateLimit`` header
    values, if the response had them.
    """

    status: int | None = None
    error: ErrorKind | None = None
    retryable: bool = False
    retry_after: str | None = None
    ratelimit: str | None = None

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
    respect_ratelimit: bool
    throttle_backoff_base: float | None


def backoff_delay(settings: RetrySettings, attempt: int, throttled: bool = False) -> float:
    """Seconds to wait before retry number ``attempt`` (1-indexed); 0.0 for ``attempt <= 0``.

    ``min(base * factor ** (attempt - 1), max)``, then, with jitter, scaled by a uniform
    factor in [0.5, 1.0). A growth too large for a float is the cap, never an error.
    ``base`` is ``throttle_backoff_base`` for a ``throttled`` response when that is set, else
    ``backoff_base``.
    """
    if attempt <= 0:
        return 0.0
    base = settings.backoff_base
    if throttled and settings.throttle_backoff_base is not None:
        base = settings.throttle_backoff_base
    if base == 0:
        return 0.0
    try:
        raw = min(base * float(settings.backoff_factor ** (attempt - 1)), settings.backoff_max)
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


#: A parsed structured-field value: what ``parse_structured_list`` puts in items and parameters.
BareItem = int | float | str | bytes | bool

_TOKEN_EXTRA = set("!#$%&'*+-.^_`|~:/")
_KEY_FIRST = set("abcdefghijklmnopqrstuvwxyz*")
_KEY_REST = _KEY_FIRST | set("0123456789_-.")


class _Reader:
    """A cursor over one structured-field value (RFC 9651, section 4.2)."""

    def __init__(self, text: str) -> None:
        if not text.isascii():
            raise ValueError("structured fields are ASCII")
        self.text = text
        self.pos = 0

    def peek(self) -> str:
        return self.text[self.pos] if self.pos < len(self.text) else ""

    def take(self) -> str:
        ch = self.peek()
        self.pos += 1
        return ch

    def skip(self, chars: str) -> None:
        while self.peek() and self.peek() in chars:
            self.pos += 1

    def at_end(self) -> bool:
        return self.pos >= len(self.text)

    def bare_item(self) -> BareItem:
        ch = self.peek()
        if ch == "-" or ch.isdigit():
            return self.number()
        if ch == '"':
            return self.string()
        if ch == ":":
            return self.byte_sequence()
        if ch == "?":
            self.take()
            flag = self.take()
            if flag not in ("0", "1"):
                raise ValueError("a boolean is ?0 or ?1")
            return flag == "1"
        if ch == "@":
            self.take()
            date = self.number()
            if not isinstance(date, int):
                raise ValueError("a date is an integer")
            return date
        if ch == "*" or ch.isalpha():
            return self.token()
        raise ValueError(f"no bare item at {self.pos}")

    def number(self) -> int | float:
        start = self.pos
        if self.peek() == "-":
            self.take()
        if not self.peek().isdigit():
            raise ValueError("a number needs a digit")
        digits = ""
        decimal = False
        while self.peek().isdigit() or (self.peek() == "." and not decimal):
            ch = self.take()
            if ch == ".":
                if len(digits) > 12:
                    raise ValueError("too many integer digits in a decimal")
                decimal = True
            digits += ch
            if len(digits) > (16 if decimal else 15):
                raise ValueError("number too long")
        text = self.text[start : self.pos]
        if decimal:
            if digits.endswith(".") or len(digits.split(".")[1]) > 3:
                raise ValueError("a decimal has one to three fractional digits")
            return float(text)
        return int(text)

    def string(self) -> str:
        self.take()  # the opening quote
        out = []
        while True:
            ch = self.take()
            if ch == "":
                raise ValueError("unterminated string")
            if ch == "\\":
                escaped = self.take()
                if escaped not in ('"', "\\"):
                    raise ValueError('only \\" and \\\\ may be escaped')
                out.append(escaped)
            elif ch == '"':
                return "".join(out)
            elif not (" " <= ch <= "~"):
                raise ValueError("strings hold printable ASCII only")
            else:
                out.append(ch)

    def token(self) -> str:
        start = self.pos
        self.take()
        while self.peek() and (self.peek().isalnum() or self.peek() in _TOKEN_EXTRA):
            self.take()
        return self.text[start : self.pos]

    def byte_sequence(self) -> bytes:
        self.take()
        end = self.text.find(":", self.pos)
        if end == -1:
            raise ValueError("unterminated byte sequence")
        encoded = self.text[self.pos : end]
        self.pos = end + 1
        return base64.b64decode(encoded, validate=True)  # binascii.Error is a ValueError

    def key(self) -> str:
        if self.peek() not in _KEY_FIRST or not self.peek():
            raise ValueError(f"no key at {self.pos}")
        start = self.pos
        while self.peek() and self.peek() in _KEY_REST:
            self.take()
        return self.text[start : self.pos]

    def parameters(self) -> dict[str, BareItem]:
        params: dict[str, BareItem] = {}
        while self.peek() == ";":
            self.take()
            self.skip(" ")
            name = self.key()
            value: BareItem = True
            if self.peek() == "=":
                self.take()
                value = self.bare_item()
            params[name] = value
        return params

    def member(self) -> tuple[BareItem | list[BareItem], dict[str, BareItem]]:
        if self.peek() == "(":
            self.take()
            inner: list[BareItem] = []
            while True:
                self.skip(" ")
                if self.peek() == ")":
                    self.take()
                    return inner, self.parameters()
                if self.at_end():
                    raise ValueError("unterminated inner list")
                inner.append(self.bare_item())
                self.parameters()  # an inner item's own parameters are not kept
                if self.peek() not in (" ", ")"):
                    raise ValueError("inner list items are separated by spaces")
        return self.bare_item(), self.parameters()


def parse_structured_list(text: str) -> list[tuple[BareItem | list[BareItem], dict[str, BareItem]]]:
    """Parse a structured-field List (RFC 9651): ``[(item, parameters), ...]``.

    An inner list is returned as a Python list of its items. Raises ``ValueError`` on anything
    the grammar does not allow; an empty value is an empty list.
    """
    reader = _Reader(text)
    reader.skip(" ")
    members: list[tuple[BareItem | list[BareItem], dict[str, BareItem]]] = []
    while not reader.at_end():
        members.append(reader.member())
        reader.skip(" \t")
        if reader.at_end():
            break
        if reader.take() != ",":
            raise ValueError(f"expected ',' at {reader.pos - 1}")
        reader.skip(" \t")
        if reader.at_end():
            raise ValueError("trailing comma")
    return members


@dataclass(frozen=True)
class RateLimitHint:
    """What a ``RateLimit`` field says about retrying.

    ``spent``: some quota policy has no quota left, so the response is throttling. ``wait``: the
    longest effective window among the spent policies, in seconds, or ``None`` if none named one.
    """

    spent: bool = False
    wait: float | None = None


def _quota_number(params: dict[str, BareItem], *names: str) -> int | None:
    """The first of ``names`` present in ``params``, as a non-negative integer, or ``None``.

    Raises ``ValueError`` when present but not a non-negative integer: the field is malformed.
    """
    for name in names:
        if name in params:
            value = params[name]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
            return value
    return None


def ratelimit_hint(value: object) -> RateLimitHint:
    """Read a ``RateLimit`` response field (draft-ietf-httpapi-ratelimit-headers).

    Draft 12 names the available quota ``a`` and the effective window ``w``; drafts 08 to 11
    named them ``r`` and ``t``. Both are read, the newer name first. A field that is absent or
    malformed gives ``RateLimitHint()`` (no hint), as the draft requires; this never raises.
    """
    if not isinstance(value, str):
        return RateLimitHint()
    try:
        members = parse_structured_list(value)
        spent = False
        windows: list[int] = []
        for item, params in members:
            if isinstance(item, list):
                continue
            quota = _quota_number(params, "a", "r")
            window = _quota_number(params, "w", "t")
            if quota == 0:
                spent = True
                if window is not None:
                    windows.append(window)
    except ValueError:
        return RateLimitHint()
    return RateLimitHint(spent=spent, wait=float(max(windows)) if windows else None)


class SlidingWindow:
    """Counters over the last ``seconds`` seconds, in one-second buckets (design 0004).

    Adding and reading are O(1): each bucket is subtracted from the running totals when it
    leaves the window, so nothing is stored per event. The current bucket is the second of
    ``clock()``; a clock that goes backwards keeps counting in the current bucket. Not
    thread-safe on its own: ``BudgetState`` holds the lock.
    """

    def __init__(self, seconds: int, fields: tuple[str, ...], clock: Callable[[], float]) -> None:
        if seconds < 1:
            raise ValueError(f"a window is at least one second, got {seconds!r}")
        self.seconds = seconds
        self._clock = clock
        self._index = {name: i for i, name in enumerate(fields)}
        self._buckets = [[0] * len(fields) for _ in range(seconds)]
        self._totals = [0] * len(fields)
        self._head = math.floor(clock())  # the second the newest bucket belongs to

    def _advance(self) -> None:
        now = math.floor(self._clock())
        if now <= self._head:
            return
        steps = min(now - self._head, self.seconds)
        for second in range(now - steps + 1, now + 1):
            bucket = self._buckets[second % self.seconds]
            for i, value in enumerate(bucket):
                self._totals[i] -= value
                bucket[i] = 0
        self._head = now

    def add(self, field: str, n: int = 1) -> None:
        i = self._index[field]
        self._advance()
        self._buckets[self._head % self.seconds][i] += n
        self._totals[i] += n

    def total(self, field: str) -> int:
        i = self._index[field]
        self._advance()
        return self._totals[i]


@dataclass(frozen=True)
class RetryBudget:
    """How many retries a client may add, shared across requests to one destination (design 0004).

    Retries may add up to ``ratio`` of the requests made in the last ``window`` seconds, plus
    ``reserve_per_second`` retries per second, so that a client making few requests can always
    retry. The defaults are Finagle's. ``mode="shadow"`` decides but never refuses, and the
    session logs what an enforced budget would have refused.
    """

    ratio: float = 0.2
    reserve_per_second: float = 10.0
    window: int = 10
    mode: str = "enforce"

    def __post_init__(self) -> None:
        if not self.ratio >= 0:
            raise ValueError(f"ratio must be zero or more, got {self.ratio!r}")
        if not self.reserve_per_second >= 0:
            raise ValueError(f"reserve_per_second must be zero or more, got {self.reserve_per_second!r}")
        if not (isinstance(self.window, int) and self.window >= 1):
            raise ValueError(f"window must be a whole number of seconds, at least 1, got {self.window!r}")
        if self.mode not in ("enforce", "shadow"):
            raise ValueError(f"mode must be 'enforce' or 'shadow', got {self.mode!r}")


class BudgetState:
    """The counters of one ``RetryBudget`` for one destination. Thread-safe."""

    def __init__(self, policy: RetryBudget, clock: Callable[[], float] | None = None) -> None:
        self.policy = policy
        self._clock = clock if clock is not None else time.monotonic
        self._window = SlidingWindow(policy.window, ("requests", "retries"), self._clock)
        self._lock = threading.Lock()
        self._shadow_refusals = 0
        self._last_activity = self._clock()

    def record_request(self) -> None:
        with self._lock:
            self._window.add("requests")
            self._last_activity = self._clock()

    def try_spend(self) -> bool:
        """Record a retry if the budget allows one, in one locked step; whether it was allowed.

        In shadow mode always ``True``: a refusal is counted, and no retry is recorded for it,
        so the counters keep showing what an enforced budget would hold.
        """
        with self._lock:
            self._last_activity = self._clock()
            p = self.policy
            allowed = p.reserve_per_second * p.window + p.ratio * self._window.total("requests")
            if self._window.total("retries") + 1 <= allowed:  # at most `allowed` after spending
                self._window.add("retries")
                return True
            if p.mode == "shadow":
                self._shadow_refusals += 1
                return True
            return False

    def take_shadow_refusals(self) -> int:
        """Refusals not enforced since the last call (for the session's log)."""
        with self._lock:
            n, self._shadow_refusals = self._shadow_refusals, 0
            return n

    def idle(self) -> bool:
        """No activity for a whole window: nothing in the counters is worth keeping."""
        with self._lock:
            return self._clock() - self._last_activity >= self.policy.window


class CallResult(enum.Enum):
    """What one attempt says about its destination's health (design 0005)."""

    SUCCESS = "success"  # any response that is not a failure or throttling, 4xx included
    FAILURE = "failure"  # a connection error, a timeout, or a 5xx that is not throttling
    IGNORED = "ignored"  # throttling: the host is answering, and asking this client to slow down


@dataclass(frozen=True)
class CircuitBreaker:
    """When to stop sending to a destination that keeps failing, and how to try it again.

    Closed: calls flow; once the last ``window`` seconds hold at least ``minimum_calls`` calls
    and ``failure_rate`` of them failed (or, with ``slow_call_after`` set, ``slow_call_rate`` of
    them took that long), the breaker opens. Open: calls are refused for ``open_for`` seconds.
    Half-open: up to ``half_open_probes`` calls at once; any failed probe reopens it, and that
    many successes close it. ``mode="shadow"`` runs the machine and refuses nothing.
    """

    window: int = 60
    minimum_calls: int = 20
    failure_rate: float = 0.5
    slow_call_after: float | None = None
    slow_call_rate: float = 1.0
    open_for: float = 30.0
    half_open_probes: int = 3
    mode: str = "enforce"

    def __post_init__(self) -> None:
        if not (isinstance(self.window, int) and self.window >= 1):
            raise ValueError(f"window must be a whole number of seconds, at least 1, got {self.window!r}")
        if not (isinstance(self.minimum_calls, int) and self.minimum_calls >= 1):
            raise ValueError(f"minimum_calls must be at least 1, got {self.minimum_calls!r}")
        if not 0 < self.failure_rate <= 1:
            raise ValueError(f"failure_rate must be in (0, 1], got {self.failure_rate!r}")
        if self.slow_call_after is not None and not self.slow_call_after >= 0:
            raise ValueError(f"slow_call_after must be None or zero or more, got {self.slow_call_after!r}")
        if not 0 < self.slow_call_rate <= 1:
            raise ValueError(f"slow_call_rate must be in (0, 1], got {self.slow_call_rate!r}")
        if not self.open_for >= 0:
            raise ValueError(f"open_for must be zero or more, got {self.open_for!r}")
        if not (isinstance(self.half_open_probes, int) and self.half_open_probes >= 1):
            raise ValueError(f"half_open_probes must be at least 1, got {self.half_open_probes!r}")
        if self.mode not in ("enforce", "shadow"):
            raise ValueError(f"mode must be 'enforce' or 'shadow', got {self.mode!r}")


@dataclass(frozen=True)
class Permit:
    """Leave to make one call, to be handed back to ``BreakerState.record``.

    ``generation`` ties it to the state it was granted in, so a call started before a transition
    and reported after it counts for nothing. ``probe`` identifies a half-open probe's lease.
    A call shadow mode lets through where it would have refused gets neither a probe nor a
    closed state to count in, so ``record`` ignores it in every state.
    """

    generation: int
    probe: int | None = None


class BreakerState:
    """The state of one ``CircuitBreaker`` for one destination. Thread-safe."""

    def __init__(self, policy: CircuitBreaker, clock: Callable[[], float] | None = None) -> None:
        self.policy = policy
        self._clock = clock if clock is not None else time.monotonic
        self._lock = threading.Lock()
        self._state = "closed"
        self._generation = 0
        self._window = self._new_window()
        self._opened_at = 0.0
        self._probes: dict[int, float] = {}  # lease id -> when granted
        self._next_probe = 0
        self._successes = 0
        self._transitions: list[str] = []
        self._shadow_refusals = 0
        self._last_activity = self._clock()

    def _new_window(self) -> SlidingWindow:
        return SlidingWindow(self.policy.window, ("calls", "failures", "slow"), self._clock)

    def _move(self, state: str, now: float) -> None:
        self._state = state
        self._generation += 1
        self._transitions.append(state)
        self._probes.clear()
        self._successes = 0
        if state == "open":
            self._opened_at = now
        elif state == "closed":
            self._window = self._new_window()

    def _refresh(self, now: float) -> None:
        if self._state == "open" and now >= self._opened_at + self.policy.open_for:
            self._move("half_open", now)
        if self._state == "half_open":
            for lease, granted in list(self._probes.items()):
                if now >= granted + self.policy.open_for:
                    del self._probes[lease]

    @property
    def state(self) -> str:
        """``"closed"``, ``"open"`` or ``"half_open"``, as of now."""
        with self._lock:
            self._refresh(self._clock())
            return self._state

    def acquire(self) -> Permit | None:
        """Leave for one call, or ``None`` when the breaker refuses it."""
        with self._lock:
            now = self._clock()
            self._last_activity = now
            self._refresh(now)
            if self._state == "closed":
                return Permit(self._generation)
            if self._state == "half_open" and len(self._probes) < self.policy.half_open_probes:
                lease = self._next_probe
                self._next_probe += 1
                self._probes[lease] = now
                return Permit(self._generation, probe=lease)
            if self.policy.mode == "shadow":
                self._shadow_refusals += 1
                return Permit(self._generation)
            return None

    def record(self, permit: Permit, result: CallResult, duration: float) -> None:
        """Report how a permitted call went; ``duration`` in seconds, for slow calls."""
        with self._lock:
            now = self._clock()
            self._refresh(now)
            if permit.generation != self._generation:
                return
            p = self.policy
            slow = p.slow_call_after is not None and duration >= p.slow_call_after
            if self._state == "closed":
                if result is CallResult.IGNORED:
                    return
                self._window.add("calls")
                if result is CallResult.FAILURE:
                    self._window.add("failures")
                if slow:
                    self._window.add("slow")
                calls = self._window.total("calls")
                if calls >= p.minimum_calls and (
                    self._window.total("failures") >= p.failure_rate * calls or (p.slow_call_after is not None and self._window.total("slow") >= p.slow_call_rate * calls)
                ):
                    self._move("open", now)
            elif self._state == "half_open":
                if permit.probe is None or permit.probe not in self._probes:
                    return  # an expired lease: counts for nothing
                del self._probes[permit.probe]
                if result is CallResult.IGNORED:
                    return
                if result is CallResult.FAILURE or slow:
                    self._move("open", now)
                    return
                self._successes += 1
                if self._successes >= p.half_open_probes:
                    self._move("closed", now)

    def reopens_in(self) -> float:
        """Seconds until an open breaker lets a probe through; 0.0 when it is not open."""
        with self._lock:
            now = self._clock()
            self._refresh(now)
            return max(0.0, self._opened_at + self.policy.open_for - now) if self._state == "open" else 0.0

    def probes_in_flight(self) -> int:
        with self._lock:
            self._refresh(self._clock())
            return len(self._probes)

    def calls_in_window(self) -> int:
        with self._lock:
            return self._window.total("calls")

    def take_transitions(self) -> list[str]:
        """States entered since the last call, oldest first (for the session's log)."""
        with self._lock:
            self._refresh(self._clock())
            moved, self._transitions = self._transitions, []
            return moved

    def take_shadow_refusals(self) -> int:
        with self._lock:
            n, self._shadow_refusals = self._shadow_refusals, 0
            return n

    def idle(self) -> bool:
        """Closed and untouched for a whole window: nothing worth keeping."""
        with self._lock:
            now = self._clock()
            self._refresh(now)
            return self._state == "closed" and now - self._last_activity >= self.policy.window


@dataclass(frozen=True)
class AttemptEvent:
    """One attempt and what the engine decided after it (design 0007).

    ``decision`` is the reason of the wait (``BACKOFF``, ``RETRY_AFTER``, ...) when ``wait`` is
    set, and the reason for stopping otherwise. Exactly one of ``status_code`` and ``error`` is set.
    """

    request_id: str
    attempt: int
    method: str
    scheme: str
    server_address: str
    server_port: int | None
    duration: float
    status_code: int | None
    error: ErrorKind | None
    decision: Reason
    wait: float | None


@dataclass(frozen=True)
class RequestEvent:
    """One logical request, when the engine stops it (design 0007).

    ``attempts`` is 0 when it was refused before any attempt (an open circuit). ``duration``
    covers attempts and waits. ``status_code`` / ``error`` describe the last attempt, if any.
    """

    request_id: str
    method: str
    scheme: str
    server_address: str
    server_port: int | None
    attempts: int
    duration: float
    reason: Reason
    status_code: int | None
    error: ErrorKind | None

    @property
    def resend_count(self) -> int:
        """Attempts after the first: OpenTelemetry's ``http.request.resend_count``."""
        return max(0, self.attempts - 1)


Event = AttemptEvent | RequestEvent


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
        budget: the retry budget of this request's destination; asked last, before a wait.
        breaker: the circuit breaker of this request's destination; asked before every attempt.
        on_event: called with an ``AttemptEvent`` after each attempt and a ``RequestEvent`` when
            the engine stops (design 0007); ``destination`` is ``(scheme, host, port)`` for them.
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
        budget: BudgetState | None = None,
        breaker: BreakerState | None = None,
        on_event: Callable[[Event], None] | None = None,
        destination: tuple[str, str, int | None] = ("", "", None),
    ) -> None:
        self.settings = settings
        self.method = method.upper()
        self.repeatable = self.method in IDEMPOTENT_METHODS or has_idempotency_key or (retry_non_idempotent and self.method in OPT_IN_METHODS)
        self.attempts = 0
        self._clock = clock if clock is not None else time.monotonic
        self._budget = budget
        self._breaker = breaker
        self._permit: Permit | None = None  # the breaker's leave for the attempt in flight
        self._attempt_started = 0.0
        self._on_event = on_event
        self._destination = destination
        self._started = self._clock()
        self._request_id = uuid.uuid4().hex if on_event is not None else ""
        self._last: Outcome | None = None
        self._deadline_at: float | None = None
        if settings.deadline is not None:
            self._deadline_at = self._clock() + settings.deadline
        # The Retry-After of the most recent attempt. Cleared by a connection error: a stale
        # header from an earlier response must not steer the wait after a failure.
        self._hint: str | None = None
        # What the most recent response's RateLimit field said; cleared like the hint.
        self._ratelimit = RateLimitHint()
        self._throttled = False

    def remaining(self) -> float | None:
        """Seconds left before the deadline (negative once past it), or ``None`` without one."""
        if self._deadline_at is None:
            return None
        return self._deadline_at - self._clock()

    def _begin(self) -> Proceed | Stop:
        """The first decision: attempt now, or not at all when no attempt is allowed.

        The first attempt always gets whatever is left of the deadline, however little: there
        is nothing yet to hand back instead.
        """
        if self.settings.max_retries <= 0:
            return Stop(Reason.ATTEMPTS)
        if not self._permit_attempt():
            return Stop(Reason.CIRCUIT_OPEN)
        if self._budget is not None:
            self._budget.record_request()
        return Proceed(timeout=self.remaining())

    def _resume(self) -> Proceed | Stop:
        """The decision after a ``Sleep`` has been served: attempt now, with what is left.

        Stops with ``DEADLINE`` when the sleep overran so far that less than the floor remains.
        """
        left = self.remaining()
        if left is not None and not self._fits(left):
            return Stop(Reason.DEADLINE)
        if not self._permit_attempt():
            return Stop(Reason.CIRCUIT_OPEN)
        return Proceed(timeout=self.remaining())

    def begin(self) -> Proceed | Stop:
        """The first decision: attempt now, or not at all (see ``_begin``)."""
        decision = self._begin()
        if isinstance(decision, Stop):
            self._emit_request(decision.reason)
        return decision

    def resume(self) -> Proceed | Stop:
        """The decision after a ``Sleep`` was served (see ``_resume``)."""
        decision = self._resume()
        if isinstance(decision, Stop):
            self._emit_request(decision.reason)
        return decision

    def observe(self, outcome: Outcome) -> Sleep | Stop:
        """Record one attempt's outcome and decide what happens next (see ``_observe``)."""
        duration = self._clock() - self._attempt_started
        decision = self._observe(outcome)
        self._last = outcome
        if self._on_event is not None:
            scheme, host, port = self._destination
            self._on_event(
                AttemptEvent(
                    request_id=self._request_id,
                    attempt=self.attempts,
                    method=self.method,
                    scheme=scheme,
                    server_address=host,
                    server_port=port,
                    duration=duration,
                    status_code=outcome.status,
                    error=outcome.error,
                    decision=decision.reason,
                    wait=decision.seconds if isinstance(decision, Sleep) else None,
                )
            )
        if isinstance(decision, Stop):
            self._emit_request(decision.reason)
        return decision

    def _emit_request(self, reason: Reason) -> None:
        if self._on_event is None:
            return
        scheme, host, port = self._destination
        last = self._last
        self._on_event(
            RequestEvent(
                request_id=self._request_id,
                method=self.method,
                scheme=scheme,
                server_address=host,
                server_port=port,
                attempts=self.attempts,
                duration=self._clock() - self._started,
                reason=reason,
                status_code=last.status if last is not None else None,
                error=last.error if last is not None else None,
            )
        )

    def _permit_attempt(self) -> bool:
        """Ask the breaker for leave to make an attempt now; start timing it."""
        self._attempt_started = self._clock()
        if self._breaker is None:
            return True
        self._permit = self._breaker.acquire()
        return self._permit is not None

    def _report(self, outcome: Outcome) -> None:
        """Tell the breaker how the attempt went (design 0005: throttling counts neither way)."""
        if self._breaker is None or self._permit is None:
            return
        if outcome.error is not None:
            result = CallResult.FAILURE
        elif outcome.status == 429 or ratelimit_hint(outcome.ratelimit).spent:
            result = CallResult.IGNORED
        elif outcome.status is not None and outcome.status >= 500:
            result = CallResult.FAILURE
        else:
            result = CallResult.SUCCESS
        self._breaker.record(self._permit, result, self._clock() - self._attempt_started)
        self._permit = None

    def _fits(self, left: float) -> bool:
        """Whether an attempt that starts with ``left`` seconds remaining is worth making."""
        return left > 0 and left >= self.settings.min_attempt_seconds

    def _observe(self, outcome: Outcome) -> Sleep | Stop:
        """Record one attempt's outcome and decide what happens next."""
        self.attempts += 1
        self._report(outcome)
        if outcome.error is not None:
            self._hint = None
            self._ratelimit = RateLimitHint()
            self._throttled = False
            if not (self.repeatable and self.settings.retry_on_exception):
                return Stop(Reason.ERROR_NOT_RETRYABLE)
        else:
            self._hint = outcome.retry_after
            self._ratelimit = ratelimit_hint(outcome.ratelimit)
            self._throttled = outcome.status == 429 or self._ratelimit.spent
            if not outcome.retryable:
                return Stop(Reason.ACCEPTED)
            if not self.repeatable:
                return Stop(Reason.NON_IDEMPOTENT)
        if self.attempts >= self.settings.max_retries:
            return Stop(Reason.ATTEMPTS)
        wait, reason = self._server_wait()
        if wait is None:
            wait = backoff_delay(self.settings, self.attempts, throttled=self._throttled)
            reason = Reason.THROTTLED if self._throttled else Reason.BACKOFF
        elif wait > self.settings.retry_after_max:
            return Stop(Reason.RETRY_AFTER_TOO_LONG)
        left = self.remaining()
        if left is not None and not self._fits(left - wait):
            return Stop(Reason.DEADLINE)
        if self._budget is not None and not self._budget.try_spend():
            return Stop(Reason.BUDGET)
        return Sleep(wait, reason)

    def _server_wait(self) -> tuple[float | None, Reason]:
        """The wait the server named, and how: ``Retry-After`` first, then a spent
        ``RateLimit`` window (the draft gives ``Retry-After`` precedence); ``None`` if neither.
        """
        if self.settings.respect_retry_after:
            hinted = parse_retry_after(self._hint)
            if hinted is not None:
                return hinted, Reason.RETRY_AFTER
        if self.settings.respect_ratelimit and self._ratelimit.wait is not None:
            return self._ratelimit.wait, Reason.RATELIMIT
        return None, Reason.BACKOFF
