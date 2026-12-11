"""Exception types for requests-resilient."""

from __future__ import annotations


class MaxRetriesExceededError(Exception):
    """Raised when the maximum number of retries has been exceeded."""

    def __init__(self, message: str, last_exception: BaseException | None = None) -> None:
        super().__init__(message)
        self.last_exception = last_exception


class DeadlineExceededError(MaxRetriesExceededError):
    """Raised when ``RetryConfig.deadline`` ran out before any attempt produced a response.

    A subclass of ``MaxRetriesExceededError``, so code that catches that keeps working.
    ``last_exception`` is the error of the last attempt.
    """


class CircuitOpenError(MaxRetriesExceededError):
    """Raised when the destination's circuit breaker refused the request (or a retry) and no
    attempt produced a response. A subclass of ``MaxRetriesExceededError``; ``last_exception``
    is the last attempt's error, or ``None`` when no attempt was made.
    """


class RetryBudgetExhaustedError(MaxRetriesExceededError):
    """Raised when the retry budget of the destination refused a retry and no attempt produced a
    response. A subclass of ``MaxRetriesExceededError``; ``last_exception`` is the last attempt's error.
    """
