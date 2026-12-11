"""Tests for the I/O-free retry engine: feed outcomes, assert decisions."""

from __future__ import annotations

import ast
import importlib.util
import pathlib
import subprocess
import sys

import pytest

from requests_resilient.core import (
    ErrorKind,
    Outcome,
    Proceed,
    Reason,
    RetryEngine,
    Sleep,
    Stop,
    backoff_delay,
)
from requests_resilient.retry import RetryConfig

CORE = pathlib.Path(__file__).resolve().parent.parent / "src" / "requests_resilient" / "core.py"

OK = Outcome(status=200)
E500 = Outcome(status=500, retryable=True)
CONN = Outcome(error=ErrorKind.CONNECTION)


def cfg(**kw: object) -> RetryConfig:
    kw.setdefault("jitter", False)
    return RetryConfig(**kw)  # type: ignore[arg-type]


class TestIsolation:
    def test_core_imports_only_the_standard_library(self) -> None:
        tree = ast.parse(CORE.read_text(encoding="utf-8"))
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots.add(node.module.split(".")[0])
        stdlib = set(sys.stdlib_module_names) | {"__future__"}
        assert roots <= stdlib, f"non-stdlib imports in core.py: {sorted(roots - stdlib)}"

    def test_core_loads_without_requests_installed_in_the_process(self) -> None:
        # Load the file on its own, in a fresh interpreter where importing requests fails.
        script = (
            "import sys, importlib.util\n"
            "sys.modules['requests'] = None\n"
            "sys.modules['httpx'] = None\n"
            f"spec = importlib.util.spec_from_file_location('isolated_core', {str(CORE)!r})\n"
            "m = importlib.util.module_from_spec(spec)\n"
            "sys.modules['isolated_core'] = m\n"
            "spec.loader.exec_module(m)\n"
            "print(type(m.RetryEngine).__name__)\n"
        )
        r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        assert importlib.util.find_spec("requests") is not None  # the guard above was real


class TestOutcome:
    def test_needs_exactly_one_of_status_and_error(self) -> None:
        with pytest.raises(ValueError):
            Outcome()
        with pytest.raises(ValueError):
            Outcome(status=500, error=ErrorKind.TIMEOUT)


class TestEngine:
    def test_begin_proceeds_unless_no_attempt_is_allowed(self) -> None:
        assert RetryEngine(cfg(), "GET").begin() == Proceed()
        assert RetryEngine(cfg(max_retries=0), "GET").begin() == Stop(Reason.ATTEMPTS)

    def test_a_non_retryable_response_is_accepted(self) -> None:
        assert RetryEngine(cfg(), "GET").observe(OK) == Stop(Reason.ACCEPTED)

    def test_backoff_grows_then_attempts_run_out(self) -> None:
        e = RetryEngine(cfg(max_retries=3, backoff_base=1.0, backoff_factor=2.0), "GET")
        assert e.observe(E500) == Sleep(1.0, Reason.BACKOFF)
        assert e.observe(E500) == Sleep(2.0, Reason.BACKOFF)
        assert e.observe(E500) == Stop(Reason.ATTEMPTS)
        assert e.attempts == 3

    def test_method_case_does_not_matter(self) -> None:
        assert isinstance(RetryEngine(cfg(), "get").observe(E500), Sleep)

    @pytest.mark.parametrize("method", ["POST", "PATCH"])
    def test_non_idempotent_methods_are_not_retried_unless_opted_in(self, method: str) -> None:
        assert RetryEngine(cfg(), method).observe(E500) == Stop(Reason.NON_IDEMPOTENT)
        assert RetryEngine(cfg(), method).observe(CONN) == Stop(Reason.ERROR_NOT_RETRYABLE)
        assert isinstance(RetryEngine(cfg(), method, retry_non_idempotent=True).observe(E500), Sleep)

    def test_other_methods_are_not_covered_by_the_opt_in(self) -> None:
        assert RetryEngine(cfg(), "CONNECT", retry_non_idempotent=True).observe(E500) == Stop(Reason.NON_IDEMPOTENT)

    def test_errors_follow_retry_on_exception(self) -> None:
        assert isinstance(RetryEngine(cfg(), "GET").observe(CONN), Sleep)
        assert RetryEngine(cfg(retry_on_exception=False), "GET").observe(CONN) == Stop(Reason.ERROR_NOT_RETRYABLE)

    def test_retry_after_wins_over_backoff_and_is_named_as_the_reason(self) -> None:
        e = RetryEngine(cfg(backoff_base=1.0), "GET")
        assert e.observe(Outcome(status=429, retryable=True, retry_after="7")) == Sleep(7.0, Reason.RETRY_AFTER)

    def test_unusable_retry_after_falls_back_to_backoff(self) -> None:
        e = RetryEngine(cfg(backoff_base=1.0), "GET")
        assert e.observe(Outcome(status=429, retryable=True, retry_after="soon")) == Sleep(1.0, Reason.THROTTLED)

    def test_ignored_retry_after_is_backoff(self) -> None:
        e = RetryEngine(cfg(backoff_base=1.0, respect_retry_after=False), "GET")
        assert e.observe(Outcome(status=429, retryable=True, retry_after="7")) == Sleep(1.0, Reason.THROTTLED)

    def test_retry_after_above_the_cap_stops(self) -> None:
        e = RetryEngine(cfg(retry_after_max=5), "GET")
        assert e.observe(Outcome(status=429, retryable=True, retry_after="6")) == Stop(Reason.RETRY_AFTER_TOO_LONG)

    def test_a_connection_error_clears_the_retry_after_hint(self) -> None:
        e = RetryEngine(cfg(max_retries=4, backoff_base=1.0, backoff_factor=2.0), "GET")
        assert e.observe(Outcome(status=429, retryable=True, retry_after="30")) == Sleep(30.0, Reason.RETRY_AFTER)
        assert e.observe(CONN) == Sleep(2.0, Reason.BACKOFF)

    def test_the_final_attempt_stops_even_with_a_retry_after(self) -> None:
        e = RetryEngine(cfg(max_retries=1, retry_after_max=5), "GET")
        assert e.observe(Outcome(status=429, retryable=True, retry_after="60")) == Stop(Reason.ATTEMPTS)

    def test_settings_are_read_at_each_decision(self) -> None:
        c = cfg(max_retries=5, backoff_base=1.0)
        e = RetryEngine(c, "GET")
        c.backoff_base = 3.0
        assert e.observe(E500) == Sleep(3.0, Reason.BACKOFF)


@pytest.mark.parametrize("factor", [2.0, 2, 10.0])
@pytest.mark.parametrize("attempt", [64, 1100, 10**6])
def test_backoff_delay_reaches_the_cap_without_overflow(factor: float, attempt: int) -> None:
    settings = RetryConfig(backoff_base=0.5, backoff_factor=factor, backoff_max=30.0, jitter=False)
    assert backoff_delay(settings, attempt) == 30.0


def test_backoff_delay_with_zero_base_stays_zero_at_large_attempts() -> None:
    settings = RetryConfig(backoff_base=0.0, backoff_factor=2.0, backoff_max=30.0, jitter=False)
    assert backoff_delay(settings, 1100) == 0.0
