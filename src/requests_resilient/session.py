"""ResilientSession: a requests.Session subclass with automatic retry logic."""

from __future__ import annotations

import logging
import time
from typing import Any

import requests

from requests_resilient.core import Decision, ErrorKind, Outcome, Reason, RetryEngine, Sleep, Stop
from requests_resilient.errors import MaxRetriesExceededError
from requests_resilient.retry import RetryConfig, retry_after_header

logger = logging.getLogger(__name__)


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
        retry_config:   Controls retry count, backoff and retry conditions.
        retry_on_post:  By default only idempotent methods are retried.  Set
                        this to True to also retry POST / PATCH requests.

    Example::

        session = ResilientSession()
        resp = session.get("https://api.example.com/data")

        # Custom config
        cfg = RetryConfig(max_retries=5, backoff_base=0.5)
        session = ResilientSession(retry_config=cfg)
    """

    def __init__(
        self,
        retry_config: RetryConfig | None = None,
        retry_on_post: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.retry_config: RetryConfig = retry_config or RetryConfig()
        self.retry_on_post: bool = retry_on_post

    def request(  # type: ignore[override]
        self,
        method: str,
        url: str | bytes,
        **kwargs: Any,
    ) -> requests.Response:
        """Send a request with automatic retry on transient failures.

        Raises:
            MaxRetriesExceededError: When all attempts are exhausted.
        """
        cfg = self.retry_config
        upper = method.upper()
        url_str: str = url.decode() if isinstance(url, bytes) else url
        safe_url = redact_url(url_str)  # the only form of the URL that may be logged
        engine = RetryEngine(cfg, upper, retry_non_idempotent=self.retry_on_post)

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
                time.sleep(decision.seconds)

            try:
                response = super().request(method, url, **kwargs)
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
                )
            )
            if isinstance(decision, Stop) and decision.reason in (Reason.ACCEPTED, Reason.NON_IDEMPOTENT):
                return response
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

        # All attempts exhausted.
        if response is not None:
            return response
        raise MaxRetriesExceededError(
            f"All {cfg.max_retries} attempts failed for {upper} {safe_url}",
            last_exception=last_exc,
        )
