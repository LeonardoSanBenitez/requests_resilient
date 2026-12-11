"""Resilient transports for httpx, sync and async (design 0006).

Requires the ``httpx`` extra: ``pip install requests_resilient[httpx]``. The same retry policy
as ``ResilientSession`` (``RetryConfig``: backoff, ``Retry-After``, deadline, idempotency keys,
throttling, retry budget, circuit breaker), driving httpx through a transport::

    import httpx
    from requests_resilient import RetryConfig
    from requests_resilient.httpx import ResilientTransport

    client = httpx.Client(transport=ResilientTransport(retry_config=RetryConfig(deadline=10.0)))

Exceptions stay httpx's: when no attempt produced a response, the last httpx exception is
raised again. The one exception of this library an httpx user can see is ``CircuitOpenError``,
raised when the circuit breaker refused the request before anything was sent.
``RetryConfig.is_retryable`` receives the ``httpx.Response`` here.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any, Literal, cast

import anyio
import httpx

from requests_resilient.core import (
    IDEMPOTENT_METHODS,
    BreakerState,
    BudgetState,
    Decision,
    ErrorKind,
    Outcome,
    Proceed,
    Reason,
    RetryEngine,
    Sleep,
    Stop,
)
from requests_resilient.errors import CircuitOpenError
from requests_resilient.hooks import fan_out
from requests_resilient.retry import RetryConfig, ratelimit_header, retry_after_header
from requests_resilient.session import DEFAULT_IDEMPOTENCY_HEADER, destination

__all__ = ["AsyncResilientTransport", "ResilientTransport"]

logger = logging.getLogger(__name__)

_Key = tuple[str, str, int | None]


def _error_kind(exc: httpx.TransportError) -> ErrorKind | None:
    """How an httpx error counts: a timeout, a connection failure, or neither (not retried)."""
    if isinstance(exc, httpx.TimeoutException):
        return ErrorKind.TIMEOUT
    if isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError)):
        return ErrorKind.CONNECTION
    return None


def _capped(timeouts: object, left: float) -> dict[str, float | None]:
    """httpx's four timeouts, each limited to ``left`` seconds (``None`` becomes ``left``)."""
    source = timeouts if isinstance(timeouts, dict) else {}
    out: dict[str, float | None] = {}
    for name in ("connect", "read", "write", "pool"):
        value = source.get(name)
        out[name] = left if value is None else min(float(value), left)
    return out


class _Policy:
    """What the sync and async transports share: options, per-destination state, bookkeeping."""

    def __init__(
        self,
        retry_config: RetryConfig | None,
        retry_on_post: bool,
        idempotency_key: Literal["auto"] | None,
        idempotency_header: str,
    ) -> None:
        if idempotency_key is not None and idempotency_key != "auto":
            raise ValueError(f"idempotency_key must be None or 'auto', got {idempotency_key!r}")
        self.retry_config = retry_config or RetryConfig()
        self.retry_on_post = retry_on_post
        self.idempotency_key = idempotency_key
        self.idempotency_header = idempotency_header
        self._lock = threading.Lock()
        self._budgets: dict[_Key, BudgetState] = {}
        self._breakers: dict[_Key, BreakerState] = {}

    def _states(self, key: _Key) -> tuple[BudgetState | None, BreakerState | None]:
        cfg = self.retry_config
        with self._lock:
            budget = None
            if cfg.retry_budget is not None:
                budget = self._budgets.get(key)
                if budget is None or budget.policy != cfg.retry_budget:
                    budget = self._budgets[key] = BudgetState(cfg.retry_budget)
                for stale in [k for k, s in self._budgets.items() if k != key and s.idle()]:
                    del self._budgets[stale]
            breaker = None
            if cfg.circuit_breaker is not None:
                breaker = self._breakers.get(key)
                if breaker is None or breaker.policy != cfg.circuit_breaker:
                    breaker = self._breakers[key] = BreakerState(cfg.circuit_breaker)
                for stale in [k for k, b in self._breakers.items() if k != key and b.idle()]:
                    del self._breakers[stale]
        return budget, breaker

    def prepare(self, request: httpx.Request) -> tuple[RetryEngine, BreakerState | None, _Key]:
        """The engine for this request; adds an ``auto`` idempotency key to the request first."""
        method = request.method.upper()
        name = self.idempotency_header
        has_key = bool(request.headers.get(name, "").strip())
        if not has_key and self.idempotency_key == "auto" and method not in IDEMPOTENT_METHODS:
            request.headers[name] = str(uuid.uuid4())
            has_key = True
        key = destination(str(request.url))
        budget, breaker = self._states(key)
        engine = RetryEngine(
            self.retry_config,
            method,
            retry_non_idempotent=self.retry_on_post,
            has_idempotency_key=has_key,
            budget=budget,
            breaker=breaker,
            on_event=fan_out(self.retry_config.hooks),
            destination=key,
        )
        if not isinstance(request.stream, httpx.ByteStream):
            engine.repeatable = False  # a streaming upload cannot be sent twice
        return engine, breaker, key

    @staticmethod
    def for_attempt(request: httpx.Request, decision: Proceed) -> httpx.Request:
        """The request to send now: the caller's, or a copy whose timeouts fit the deadline."""
        if decision.timeout is None:
            return request
        extensions = dict(request.extensions)
        extensions["timeout"] = _capped(extensions.get("timeout"), decision.timeout)
        return httpx.Request(request.method, request.url, headers=request.headers, stream=request.stream, extensions=extensions)

    def outcome(self, response: httpx.Response) -> Outcome:
        is_retryable = cast(Any, self.retry_config.is_retryable)
        return Outcome(
            status=response.status_code,
            retryable=bool(is_retryable(response)),
            retry_after=retry_after_header(response),
            ratelimit=ratelimit_header(response),
        )

    @staticmethod
    def circuit_open(key: _Key, breaker: BreakerState | None, request: httpx.Request) -> CircuitOpenError:
        scheme, host, port = key
        wait = breaker.reopens_in() if breaker is not None else 0.0
        return CircuitOpenError(f"Circuit open for {scheme}://{host}:{port}; next probe in {wait:.1f}s ({request.method} {request.url})")

    @staticmethod
    def log_transitions(key: _Key, breaker: BreakerState | None) -> None:
        if breaker is None:
            return
        scheme, host, port = key
        suffix = " (shadow mode: nothing is refused)" if breaker.policy.mode == "shadow" else ""
        words = {"open": "opened", "half_open": "half-opened", "closed": "closed"}
        for state in breaker.take_transitions():
            logger.warning("Circuit breaker for %s://%s:%s %s%s", scheme, host, port, words[state], suffix)


class ResilientTransport(httpx.BaseTransport):
    """An httpx transport that retries through another one (``httpx.HTTPTransport()`` by default).

    Arguments as for ``ResilientSession``: ``retry_config``, ``retry_on_post``,
    ``idempotency_key`` (``None`` or ``"auto"``) and ``idempotency_header``. A request whose body
    is a stream (a generator, a file in a multipart form) is sent once: pass ``content=bytes``
    to make an upload retryable.
    """

    def __init__(
        self,
        transport: httpx.BaseTransport | None = None,
        retry_config: RetryConfig | None = None,
        retry_on_post: bool = False,
        idempotency_key: Literal["auto"] | None = None,
        idempotency_header: str = DEFAULT_IDEMPOTENCY_HEADER,
    ) -> None:
        self._policy = _Policy(retry_config, retry_on_post, idempotency_key, idempotency_header)
        self._transport = transport if transport is not None else httpx.HTTPTransport()

    @property
    def retry_config(self) -> RetryConfig:
        return self._policy.retry_config

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        engine, breaker, key = self._policy.prepare(request)
        response: httpx.Response | None = None
        last_exc: httpx.TransportError | None = None
        try:
            decision: Decision = engine.begin()
            while not isinstance(decision, Stop):
                if isinstance(decision, Sleep):
                    time.sleep(decision.seconds)
                    decision = engine.resume()
                    continue
                try:
                    new = self._transport.handle_request(self._policy.for_attempt(request, decision))
                except httpx.TransportError as exc:
                    kind = _error_kind(exc)
                    if kind is None:
                        raise
                    last_exc = exc
                    decision = engine.observe(Outcome(error=kind))
                    continue
                response = new
                decision = engine.observe(self._policy.outcome(new))
                if isinstance(decision, Sleep):
                    try:  # give the connection back; keep the body in case this is the answer
                        new.read()
                    finally:
                        new.close()
            if response is not None:
                return response
            if decision.reason is Reason.CIRCUIT_OPEN and last_exc is None:
                raise self._policy.circuit_open(key, breaker, request)
            assert last_exc is not None  # every other stop without a response follows an error
            raise last_exc
        finally:
            self._policy.log_transitions(key, breaker)

    def close(self) -> None:
        self._transport.close()


class AsyncResilientTransport(httpx.AsyncBaseTransport):
    """The async form of ``ResilientTransport``, for ``httpx.AsyncClient`` (asyncio or trio)."""

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_config: RetryConfig | None = None,
        retry_on_post: bool = False,
        idempotency_key: Literal["auto"] | None = None,
        idempotency_header: str = DEFAULT_IDEMPOTENCY_HEADER,
    ) -> None:
        self._policy = _Policy(retry_config, retry_on_post, idempotency_key, idempotency_header)
        self._transport = transport if transport is not None else httpx.AsyncHTTPTransport()

    @property
    def retry_config(self) -> RetryConfig:
        return self._policy.retry_config

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        engine, breaker, key = self._policy.prepare(request)
        response: httpx.Response | None = None
        last_exc: httpx.TransportError | None = None
        try:
            decision: Decision = engine.begin()
            while not isinstance(decision, Stop):
                if isinstance(decision, Sleep):
                    await anyio.sleep(decision.seconds)
                    decision = engine.resume()
                    continue
                try:
                    new = await self._transport.handle_async_request(self._policy.for_attempt(request, decision))
                except httpx.TransportError as exc:
                    kind = _error_kind(exc)
                    if kind is None:
                        raise
                    last_exc = exc
                    decision = engine.observe(Outcome(error=kind))
                    continue
                response = new
                decision = engine.observe(self._policy.outcome(new))
                if isinstance(decision, Sleep):
                    try:
                        await new.aread()
                    finally:
                        await new.aclose()
            if response is not None:
                return response
            if decision.reason is Reason.CIRCUIT_OPEN and last_exc is None:
                raise self._policy.circuit_open(key, breaker, request)
            assert last_exc is not None
            raise last_exc
        finally:
            self._policy.log_transitions(key, breaker)

    async def aclose(self) -> None:
        await self._transport.aclose()
