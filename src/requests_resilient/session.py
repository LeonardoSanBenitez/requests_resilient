"""ResilientSession: a requests.Session subclass with automatic retry logic."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import urlsplit

import requests

from requests_resilient.core import (
    IDEMPOTENT_METHODS,
    BreakerState,
    BudgetState,
    Decision,
    ErrorKind,
    Outcome,
    Reason,
    RetryEngine,
    Sleep,
    Stop,
)
from requests_resilient.errors import (
    CircuitOpenError,
    DeadlineExceededError,
    MaxRetriesExceededError,
    RetryBudgetExhaustedError,
)
from requests_resilient.hooks import fan_out
from requests_resilient.retry import RetryConfig, ratelimit_header, retry_after_header

logger = logging.getLogger(__name__)

#: The header the IETF draft and Stripe use for idempotency keys.
DEFAULT_IDEMPOTENCY_HEADER = "Idempotency-Key"

_Absent = object()

_DEFAULT_PORTS = {"http": 80, "https": 443}


def destination(url: str) -> tuple[str, str, int | None]:
    """``(scheme, host, port)`` of ``url``, lower-cased, with the scheme's default port filled in.

    The unit a retry budget is kept for: one failing host must not spend another's retries.
    """
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    try:
        port = parts.port
    except ValueError:  # a malformed port: requests will reject the URL itself
        port = None
    return scheme, (parts.hostname or "").lower(), port if port is not None else _DEFAULT_PORTS.get(scheme)


def _header(headers: object, name: str) -> object:
    """The value of header ``name`` in ``headers``, compared without case, or ``_Absent``."""
    if not isinstance(headers, Mapping):
        return _Absent
    wanted = name.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == wanted:
            return value
    return _Absent


def _release(response: requests.Response) -> None:
    """Give ``response``'s connection back to the pool before retrying, keeping it usable.

    With ``stream=True`` a response holds its connection until its body is read or it is
    closed; the retry would then need another connection (or wait for ever on a blocking
    pool of one). Reading the body releases the connection and keeps the response whole, in
    case it is the one handed back when every later attempt fails. The body of a retryable
    response is normally a short error page. If reading fails, the response is closed.
    """
    try:
        _ = response.content  # reading the body is what releases the connection
    except Exception:
        response.close()


def _is_key(value: object) -> bool:
    return isinstance(value, (str, bytes)) and len(value.strip()) > 0


def _cap_timeout(timeout: Any, left: float | None) -> Any:
    """The ``timeout`` to pass to ``requests`` for an attempt with ``left`` seconds remaining.

    Without a deadline (``left`` is ``None``) the caller's value is returned unchanged. With one,
    each part of a number or a ``(connect, read)`` pair becomes ``min(part, left)``, and a part
    that is ``None`` (no limit) becomes ``left``. Anything else (a ``urllib3`` ``Timeout`` object)
    is passed through unchanged: the deadline still stops retries, but cannot shorten it.
    """
    if left is None:
        return timeout
    if timeout is None:
        return left
    if isinstance(timeout, tuple) and len(timeout) == 2:
        connect, read = timeout
        return (
            left if connect is None else min(connect, left),
            left if read is None else min(read, left),
        )
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
        return min(timeout, left)
    return timeout


def redact_url(url: str) -> str:
    """Return ``url`` with any user-info (``user:password@``) replaced by ``***@``.

    Used for every URL this library writes into a log record or an exception
    message, so credentials embedded in a URL never leave the request itself.
    Anything that does not parse as ``scheme://authority`` is returned unchanged.
    """
    scheme, sep, rest = url.partition("://")
    if not sep:
        return url
    authority_end = len(rest)
    for ch in "/?#":
        pos = rest.find(ch)
        if pos != -1:
            authority_end = min(authority_end, pos)
    authority, tail = rest[:authority_end], rest[authority_end:]
    if "@" not in authority:
        return url
    host = authority.rpartition("@")[2]
    return f"{scheme}://***@{host}{tail}"


class ResilientSession(requests.Session):
    """A ``requests.Session`` that transparently retries failed requests.

    Drop-in replacement for ``requests.Session``. All keyword arguments
    accepted by ``requests.Session.request`` are forwarded unchanged.

    Parameters:
        retry_config:   Controls retry count, backoff, the deadline and retry conditions.
        retry_on_post:  Retry POST and PATCH even without an idempotency key. Unsafe: a request
                        that reached the server but whose response was lost runs twice. Prefer
                        idempotency keys.
        idempotency_key: ``None`` (default) or ``"auto"``. A request is retried whatever its
                        method when it carries an idempotency key (header
                        ``idempotency_header``), because a server that honours keys runs a
                        given key once. With ``"auto"``, a request whose method is not
                        idempotent already (POST, PATCH, ...) and that has no key gets a new
                        UUID4 key, the same on every attempt. Use ``"auto"`` only against
                        servers that implement idempotency keys: elsewhere the header is
                        ignored and a retried POST can run twice.
        idempotency_header: The header that carries the key, matched without regard to case.

    Example::

        session = ResilientSession()
        resp = session.get("https://api.example.com/data")

        # Custom config
        cfg = RetryConfig(max_retries=5, backoff_base=0.5, deadline=10.0)
        session = ResilientSession(retry_config=cfg)

        # A POST that may be retried, because the server deduplicates by key
        session.post(url, json=charge, headers={"Idempotency-Key": order_id})
    """

    def __init__(
        self,
        retry_config: RetryConfig | None = None,
        retry_on_post: bool = False,
        idempotency_key: Literal["auto"] | None = None,
        idempotency_header: str = DEFAULT_IDEMPOTENCY_HEADER,
        **kwargs: Any,
    ) -> None:
        if idempotency_key is not None and idempotency_key != "auto":
            raise ValueError(f"idempotency_key must be None or 'auto', got {idempotency_key!r}")
        super().__init__(**kwargs)
        self.retry_config: RetryConfig = retry_config or RetryConfig()
        self.retry_on_post: bool = retry_on_post
        self.idempotency_key: Literal["auto"] | None = idempotency_key
        self.idempotency_header: str = idempotency_header
        # Retry budgets, one per destination, created from retry_config.retry_budget.
        self._budgets: dict[tuple[str, str, int | None], BudgetState] = {}
        self._budgets_lock = threading.Lock()
        self._budgets_swept = time.monotonic()
        self._shadow_warned: dict[tuple[str, str, int | None], float] = {}
        # Circuit breakers, one per destination, created from retry_config.circuit_breaker.
        self._breakers: dict[tuple[str, str, int | None], BreakerState] = {}
        self._breakers_swept = time.monotonic()

    def _breaker_for(self, url: str) -> BreakerState | None:
        """The breaker of ``url``'s destination, made from the current policy; ``None`` without one.

        Breakers closed and idle for a whole window are dropped, at most once a window.
        """
        policy = self.retry_config.circuit_breaker
        if policy is None:
            return None
        key = destination(url)
        with self._budgets_lock:
            now = time.monotonic()
            if now - self._breakers_swept >= policy.window:
                for stale in [k for k, b in self._breakers.items() if b.idle()]:
                    del self._breakers[stale]
                self._breakers_swept = now
            breaker = self._breakers.get(key)
            if breaker is None or breaker.policy != policy:
                breaker = BreakerState(policy)
                self._breakers[key] = breaker
            return breaker

    def _log_transitions(self, url: str, breaker: BreakerState) -> None:
        """Log each state a destination's breaker entered, at WARNING: an operator wants to know."""
        moves = breaker.take_transitions()
        if not moves:
            return
        scheme, host, port = destination(url)
        suffix = " (shadow mode: nothing is refused)" if breaker.policy.mode == "shadow" else ""
        words = {"open": "opened", "half_open": "half-opened", "closed": "closed"}
        for state in moves:
            logger.warning("Circuit breaker for %s://%s:%s %s%s", scheme, host, port, words[state], suffix)

    def _budget_for(self, url: str) -> BudgetState | None:
        """The budget state of ``url``'s destination, made from the current policy; ``None`` without one.

        States idle for a whole window are dropped, at most once a window, so a client touching
        many hosts keeps only the recent ones.
        """
        policy = self.retry_config.retry_budget
        if policy is None:
            return None
        key = destination(url)
        with self._budgets_lock:
            now = time.monotonic()
            if now - self._budgets_swept >= policy.window:
                for stale in [k for k, s in self._budgets.items() if s.idle()]:
                    del self._budgets[stale]
                    self._shadow_warned.pop(stale, None)
                self._budgets_swept = now
            state = self._budgets.get(key)
            if state is None or state.policy != policy:
                state = BudgetState(policy)
                self._budgets[key] = state
            return state

    def _warn_shadow(self, url: str, state: BudgetState) -> None:
        """Log, at most once a window per destination, the retries a shadow budget did not refuse."""
        refused = state.take_shadow_refusals()
        if not refused:
            return
        key = destination(url)
        now = time.monotonic()
        with self._budgets_lock:
            last = self._shadow_warned.get(key)
            if last is not None and now - last < state.policy.window:
                return
            self._shadow_warned[key] = now
        scheme, host, port = key
        logger.warning(
            "Retry budget (shadow mode) for %s://%s:%s would have refused %d retr%s; nothing was refused",
            scheme,
            host,
            port,
            refused,
            "y" if refused == 1 else "ies",
        )

    def _with_idempotency_key(self, method: str, kwargs: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """``kwargs`` for every attempt of this request, and whether the request carries a key.

        The request's own header decides first (``None`` there removes the session's, as in
        ``requests``); then the session's. With ``"auto"`` a key is added when there is none.
        The caller's dictionaries are never changed.
        """
        name = self.idempotency_header
        own = _header(kwargs.get("headers"), name)
        value = own if own is not _Absent else _header(self.headers, name)
        if _is_key(value):
            return kwargs, True
        if self.idempotency_key == "auto" and own is _Absent and method not in IDEMPOTENT_METHODS:
            headers = dict(kwargs.get("headers") or {})
            headers[name] = str(uuid.uuid4())
            return {**kwargs, "headers": headers}, True
        return kwargs, False

    def request(  # type: ignore[override]
        self,
        method: str,
        url: str | bytes,
        **kwargs: Any,
    ) -> requests.Response:
        """Send a request with automatic retry on transient failures.

        Raises:
            CircuitOpenError: When the destination's circuit breaker refused the request
                before any attempt produced a response.
            DeadlineExceededError: When ``retry_config.deadline`` ran out and no attempt
                produced a response.
            RetryBudgetExhaustedError: When the destination's retry budget refused a retry
                and no attempt produced a response.
            MaxRetriesExceededError: The base of the three above; raised itself when all
                attempts are exhausted and none produced a response, or a connection error
                may not be retried.
        """
        url_str: str = url.decode() if isinstance(url, bytes) else url
        breaker = self._breaker_for(url_str)
        try:
            return self._attempts(method, url, breaker, **kwargs)
        finally:
            if breaker is not None:
                self._log_transitions(url_str, breaker)

    def _attempts(self, method: str, url: str | bytes, breaker: BreakerState | None, **kwargs: Any) -> requests.Response:
        """The retry loop of ``request``."""
        cfg = self.retry_config
        upper = method.upper()
        url_str: str = url.decode() if isinstance(url, bytes) else url
        safe_url = redact_url(url_str)  # the only form of the URL that may be logged
        kwargs, has_key = self._with_idempotency_key(upper, kwargs)
        budget = self._budget_for(url_str)
        engine = RetryEngine(
            cfg,
            upper,
            retry_non_idempotent=self.retry_on_post,
            has_idempotency_key=has_key,
            budget=budget,
            breaker=breaker,
            on_event=fan_out(cfg.hooks),
            destination=destination(url_str),
        )
        # Without a deadline the call reaching requests is exactly the caller's, timeout included.
        callers_timeout = kwargs.get("timeout")
        others = {k: v for k, v in kwargs.items() if k != "timeout"}

        last_exc: BaseException | None = None
        # The last response received, kept even if a later attempt raised: when attempts run
        # out, a real response is more useful to the caller than an exception.
        response: requests.Response | None = None

        decision: Decision = engine.begin()
        while not isinstance(decision, Stop):
            if isinstance(decision, Sleep):
                logger.debug(
                    "Retry %d/%d for %s %s — waiting %.2fs",
                    engine.attempts,
                    cfg.max_retries - 1,
                    upper,
                    safe_url,
                    decision.seconds,
                )
                if budget is not None and budget.policy.mode == "shadow":
                    self._warn_shadow(url_str, budget)
                time.sleep(decision.seconds)
                decision = engine.resume()
                continue

            attempt_kwargs = kwargs
            if decision.timeout is not None:
                attempt_kwargs = {**others, "timeout": _cap_timeout(callers_timeout, decision.timeout)}
            try:
                response = super().request(method, url, **attempt_kwargs)
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_exc = exc
                kind = ErrorKind.TIMEOUT if isinstance(exc, requests.Timeout) else ErrorKind.CONNECTION
                decision = engine.observe(Outcome(error=kind))
                if isinstance(decision, Stop) and decision.reason is Reason.ERROR_NOT_RETRYABLE:
                    raise MaxRetriesExceededError(f"Request {upper} {safe_url} failed: {exc}", last_exception=exc) from exc
                logger.debug("Connection/timeout error on attempt %d: %s", engine.attempts, exc)
                continue

            decision = engine.observe(
                Outcome(
                    status=response.status_code,
                    retryable=cfg.is_retryable(response),
                    retry_after=retry_after_header(response),
                    ratelimit=ratelimit_header(response),
                )
            )
            if isinstance(decision, Stop) and decision.reason in (Reason.ACCEPTED, Reason.NON_IDEMPOTENT):
                return response
            if isinstance(decision, Sleep):
                _release(response)
            logger.debug(
                "Response %d is retryable (attempt %d/%d)",
                response.status_code,
                engine.attempts,
                cfg.max_retries,
            )
            last_exc = None  # response-level retry, not exception-based

        if decision.reason is Reason.RETRY_AFTER_TOO_LONG:
            # Server asked to wait longer than this client is willing to block.
            # Hand the response back rather than sleeping on it.
            logger.debug(
                "Retry-After on %s %s exceeds retry_after_max=%.1fs — returning response",
                upper,
                safe_url,
                cfg.retry_after_max,
            )
            assert response is not None  # only a response carries Retry-After
            return response

        if decision.reason is Reason.DEADLINE:
            logger.debug(
                "Deadline of %.2fs reached for %s %s after %d attempts",
                cfg.deadline,
                upper,
                safe_url,
                engine.attempts,
            )
        if decision.reason is Reason.BUDGET:
            logger.debug("Retry budget for %s %s spent after %d attempts", upper, safe_url, engine.attempts)
        # All attempts exhausted, the deadline reached or the budget spent: a response if there was one.
        if response is not None:
            return response
        if decision.reason is Reason.DEADLINE:
            raise DeadlineExceededError(
                f"{upper} {safe_url} did not complete within the {cfg.deadline}s deadline ({engine.attempts} attempts)",
                last_exception=last_exc,
            )
        if decision.reason is Reason.CIRCUIT_OPEN:
            assert breaker is not None  # only a breaker refuses with CIRCUIT_OPEN
            scheme, host, port = destination(url_str)
            raise CircuitOpenError(
                f"Circuit open for {scheme}://{host}:{port}; next probe in {breaker.reopens_in():.1f}s ({upper} {safe_url})",
                last_exception=last_exc,
            )
        if decision.reason is Reason.BUDGET:
            raise RetryBudgetExhaustedError(
                f"{upper} {safe_url} failed and the retry budget for its destination is spent ({engine.attempts} attempts)",
                last_exception=last_exc,
            )
        raise MaxRetriesExceededError(
            f"All {cfg.max_retries} attempts failed for {upper} {safe_url}",
            last_exception=last_exc,
        )
