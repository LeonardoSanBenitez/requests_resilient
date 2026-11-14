"""Property-based tests for backoff and Retry-After laws."""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import format_datetime
from unittest import mock

import pytest
import requests
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from requests_resilient.retry import RetryConfig, parse_retry_after

# Common strategies
st_attempt = st.integers(min_value=0, max_value=60)
st_backoff_base = st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False)
st_backoff_factor = st.floats(min_value=1.0, max_value=10.0, allow_nan=False, allow_infinity=False)
st_backoff_max = st.floats(min_value=0.0, max_value=1000.0, allow_nan=False, allow_infinity=False)
st_retry_after_max = st.floats(min_value=0.0, max_value=10000.0, allow_nan=False, allow_infinity=False)
st_jitter_u = st.floats(min_value=0.0, max_value=1.0, exclude_max=True)


# Helper to compute raw(n) = min(base * factor ** (n - 1), max) for n >= 1
def raw_value(attempt: int, base: float, factor: float, max_val: float) -> float:
    if attempt < 1:
        return 0.0
    return min(base * (factor ** (attempt - 1)), max_val)


# ============================================================================
# L1: wait_for_attempt(n) == 0.0 for every n <= 0, for any config, jitter on or off.
# ============================================================================
@given(
    attempt=st.integers(min_value=-5, max_value=0),
    base=st.floats(min_value=0.1, max_value=100.0, allow_nan=False, allow_infinity=False),
    factor=st_backoff_factor,
    max_val=st.floats(min_value=0.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
    jitter=st.booleans(),
)
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L1_wait_for_attempt_non_positive_is_zero(attempt: int, base: float, factor: float, max_val: float, jitter: bool) -> None:
    """L1: wait_for_attempt(n) == 0.0 for every n <= 0, for any config, jitter on or off."""
    cfg = RetryConfig(
        backoff_base=base,
        backoff_factor=factor,
        backoff_max=max_val,
        jitter=jitter,
    )
    assert cfg.wait_for_attempt(attempt) == 0.0


# ============================================================================
# L2: jitter off: wait_for_attempt(n) == raw(n) for n >= 1.
# ============================================================================
@given(
    attempt=st.integers(min_value=1, max_value=60),
    base=st_backoff_base,
    factor=st_backoff_factor,
    max_val=st_backoff_max,
)
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L2_jitter_off_equals_raw(attempt: int, base: float, factor: float, max_val: float) -> None:
    """L2: jitter off: wait_for_attempt(n) == raw(n) for n >= 1."""
    cfg = RetryConfig(
        backoff_base=base,
        backoff_factor=factor,
        backoff_max=max_val,
        jitter=False,
    )
    expected = raw_value(attempt, base, factor, max_val)
    assert cfg.wait_for_attempt(attempt) == pytest.approx(expected, rel=1e-9, abs=1e-9)


# ============================================================================
# L3: jitter off: 0.0 <= wait_for_attempt(n) <= backoff_max.
# ============================================================================
@given(
    attempt=st_attempt,
    base=st_backoff_base,
    factor=st_backoff_factor,
    max_val=st_backoff_max,
)
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L3_jitter_off_bounded(attempt: int, base: float, factor: float, max_val: float) -> None:
    """L3: jitter off: 0.0 <= wait_for_attempt(n) <= backoff_max."""
    cfg = RetryConfig(
        backoff_base=base,
        backoff_factor=factor,
        backoff_max=max_val,
        jitter=False,
    )
    result = cfg.wait_for_attempt(attempt)
    assert 0.0 <= result <= max_val


# ============================================================================
# L4: jitter off: wait_for_attempt(n) <= wait_for_attempt(n + 1) (monotone).
# ============================================================================
@given(
    attempt=st.integers(min_value=1, max_value=59),
    base=st_backoff_base,
    factor=st_backoff_factor,
    max_val=st_backoff_max,
)
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L4_jitter_off_monotone(attempt: int, base: float, factor: float, max_val: float) -> None:
    """L4: jitter off: wait_for_attempt(n) <= wait_for_attempt(n + 1) (monotone)."""
    cfg = RetryConfig(
        backoff_base=base,
        backoff_factor=factor,
        backoff_max=max_val,
        jitter=False,
    )
    w1 = cfg.wait_for_attempt(attempt)
    w2 = cfg.wait_for_attempt(attempt + 1)
    assert w1 <= w2


# ============================================================================
# L5: jitter on, random.random() patched to u: wait_for_attempt(n) == raw(n) * (0.5 + 0.5 * u).
# ============================================================================
@given(
    attempt=st.integers(min_value=1, max_value=60),
    base=st_backoff_base,
    factor=st_backoff_factor,
    max_val=st_backoff_max,
    u=st_jitter_u,
)
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L5_jitter_on_exact_formula(attempt: int, base: float, factor: float, max_val: float, u: float) -> None:
    """L5: jitter on, random.random() patched to u: wait_for_attempt(n) == raw(n) * (0.5 + 0.5 * u)."""
    cfg = RetryConfig(
        backoff_base=base,
        backoff_factor=factor,
        backoff_max=max_val,
        jitter=True,
    )
    raw = raw_value(attempt, base, factor, max_val)
    expected = raw * (0.5 + 0.5 * u)
    with mock.patch("requests_resilient.retry.random.random", return_value=u):
        result = cfg.wait_for_attempt(attempt)
    assert result == pytest.approx(expected, rel=1e-9, abs=1e-9)


# ============================================================================
# L6: jitter on, any u in [0, 1): 0.5 * raw(n) <= wait_for_attempt(n) <= raw(n).
# ============================================================================
@given(
    attempt=st.integers(min_value=1, max_value=60),
    base=st_backoff_base,
    factor=st_backoff_factor,
    max_val=st_backoff_max,
    u=st_jitter_u,
)
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L6_jitter_on_bounded(attempt: int, base: float, factor: float, max_val: float, u: float) -> None:
    """L6: jitter on, any u in [0, 1): 0.5 * raw(n) <= wait_for_attempt(n) <= raw(n)."""
    cfg = RetryConfig(
        backoff_base=base,
        backoff_factor=factor,
        backoff_max=max_val,
        jitter=True,
    )
    raw = raw_value(attempt, base, factor, max_val)
    with mock.patch("requests_resilient.retry.random.random", return_value=u):
        result = cfg.wait_for_attempt(attempt)
    lower = 0.5 * raw
    upper = raw
    assert lower <= result <= upper


# ============================================================================
# L7: parse_retry_after(str(k)) == float(k) for every integer k in 0..10**9,
#     also with surrounding spaces (" %d " % k).
# ============================================================================
@given(k=st.integers(min_value=0, max_value=10**9))
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L7_parse_retry_after_integer_string(k: int) -> None:
    """L7: parse_retry_after(str(k)) == float(k) for integer k in 0..10**9, also with spaces."""
    assert parse_retry_after(str(k)) == float(k)
    assert parse_retry_after(f" {k} ") == float(k)


# ============================================================================
# L8: parse_retry_after(str(k)) == 0.0 for every negative integer k (never negative).
# ============================================================================
@given(k=st.integers(min_value=-(10**9), max_value=-1))
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L8_parse_retry_after_negative_integer(k: int) -> None:
    """L8: parse_retry_after(str(k)) == 0.0 for every negative integer k."""
    assert parse_retry_after(str(k)) == 0.0


# ============================================================================
# L9: parse_retry_after(v) is None for each of "nan", "NaN", "inf", "-inf", "Infinity".
# ============================================================================
@given(v=st.sampled_from(["nan", "NaN", "inf", "-inf", "Infinity"]))
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L9_parse_retry_after_special_strings(v: str) -> None:
    """L9: parse_retry_after(v) is None for special string values."""
    assert parse_retry_after(v) is None


# ============================================================================
# L10: for any st.text(), parse_retry_after never raises and returns None or a float >= 0.0.
# ============================================================================
@given(v=st.text())
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L10_parse_retry_after_any_text_never_raises(v: str) -> None:
    """L10: for any st.text(), parse_retry_after never raises and returns None or a float >= 0.0."""
    try:
        result = parse_retry_after(v)
        assert result is None or (isinstance(result, float) and result >= 0.0)
    except Exception:
        pytest.fail(f"parse_retry_after raised on input {v!r}")


# ============================================================================
# L11: for any non-string, parse_retry_after returns None.
# ============================================================================
@given(
    v=st.one_of(
        st.integers(),
        st.floats(allow_nan=False, allow_infinity=False),
        st.none(),
        st.binary(),
        st.lists(st.integers()),
    )
)
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L11_parse_retry_after_non_string_returns_none(v: object) -> None:
    """L11: for any non-string, parse_retry_after returns None."""
    assert parse_retry_after(v) is None


# ============================================================================
# L12: for d and now aware in UTC (years 2000..2100), parse_retry_after(format_datetime(d),
#      now=now) == max(0.0, (d - now).total_seconds()).
# ============================================================================
@given(
    d_year=st.integers(min_value=2000, max_value=2100),
    d_month=st.integers(min_value=1, max_value=12),
    d_day=st.integers(min_value=1, max_value=28),
    d_hour=st.integers(min_value=0, max_value=23),
    d_minute=st.integers(min_value=0, max_value=59),
    d_second=st.integers(min_value=0, max_value=59),
    now_year=st.integers(min_value=2000, max_value=2100),
    now_month=st.integers(min_value=1, max_value=12),
    now_day=st.integers(min_value=1, max_value=28),
    now_hour=st.integers(min_value=0, max_value=23),
    now_minute=st.integers(min_value=0, max_value=59),
    now_second=st.integers(min_value=0, max_value=59),
)
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L12_parse_retry_after_http_date_utc(
    d_year: int,
    d_month: int,
    d_day: int,
    d_hour: int,
    d_minute: int,
    d_second: int,
    now_year: int,
    now_month: int,
    now_day: int,
    now_hour: int,
    now_minute: int,
    now_second: int,
) -> None:
    """L12: for d and now aware in UTC, parse_retry_after HTTP-date equals time difference."""
    d = datetime(d_year, d_month, d_day, d_hour, d_minute, d_second, tzinfo=timezone.utc).replace(microsecond=0)
    now = datetime(now_year, now_month, now_day, now_hour, now_minute, now_second, tzinfo=timezone.utc).replace(microsecond=0)
    date_str = format_datetime(d, usegmt=True)
    expected = max(0.0, (d - now).total_seconds())
    result = parse_retry_after(date_str, now=now)
    assert result == pytest.approx(expected, rel=1e-9, abs=1e-9)


# ============================================================================
# L13: same as L12 with a naive d rendered with -0000: result equals L12 formula with d as UTC.
# ============================================================================
@given(
    d_year=st.integers(min_value=2000, max_value=2100),
    d_month=st.integers(min_value=1, max_value=12),
    d_day=st.integers(min_value=1, max_value=28),
    d_hour=st.integers(min_value=0, max_value=23),
    d_minute=st.integers(min_value=0, max_value=59),
    d_second=st.integers(min_value=0, max_value=59),
    now_year=st.integers(min_value=2000, max_value=2100),
    now_month=st.integers(min_value=1, max_value=12),
    now_day=st.integers(min_value=1, max_value=28),
    now_hour=st.integers(min_value=0, max_value=23),
    now_minute=st.integers(min_value=0, max_value=59),
    now_second=st.integers(min_value=0, max_value=59),
)
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L13_parse_retry_after_http_date_naive_as_utc(
    d_year: int,
    d_month: int,
    d_day: int,
    d_hour: int,
    d_minute: int,
    d_second: int,
    now_year: int,
    now_month: int,
    now_day: int,
    now_hour: int,
    now_minute: int,
    now_second: int,
) -> None:
    """L13: naive d rendered with -0000 equals L12 formula with d read as UTC."""
    d_naive = datetime(d_year, d_month, d_day, d_hour, d_minute, d_second).replace(microsecond=0)
    now = datetime(now_year, now_month, now_day, now_hour, now_minute, now_second, tzinfo=timezone.utc).replace(microsecond=0)
    date_str = format_datetime(d_naive)
    d_utc = d_naive.replace(tzinfo=timezone.utc)
    expected = max(0.0, (d_utc - now).total_seconds())
    result = parse_retry_after(date_str, now=now)
    assert result == pytest.approx(expected, rel=1e-9, abs=1e-9)


# ============================================================================
# L14: wait_before_retry(n, resp) with headers={"Retry-After": str(h)}, h in 0..int(retry_after_max),
#      respect_retry_after=True, returns exactly float(h).
# ============================================================================
@given(
    attempt=st.integers(min_value=1, max_value=60),
    retry_after_max=st_retry_after_max,
    h=st.integers(min_value=0, max_value=10000),
)
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L14_wait_before_retry_respects_header_within_max(attempt: int, retry_after_max: float, h: int) -> None:
    """L14: wait_before_retry with Retry-After header within retry_after_max returns float(h)."""
    max_int = int(retry_after_max)
    # Ensure h <= int(retry_after_max) as required by the law
    assume(h <= max_int)
    cfg = RetryConfig(
        retry_after_max=retry_after_max,
        respect_retry_after=True,
        jitter=False,
    )
    resp = mock.Mock(spec=requests.Response)
    resp.headers = {"Retry-After": str(h)}
    result = cfg.wait_before_retry(attempt, response=resp)
    assert result == float(h)


# ============================================================================
# L15: same with h strictly greater than retry_after_max: returns None.
# ============================================================================
@given(
    attempt=st.integers(min_value=1, max_value=60),
    retry_after_max=st_retry_after_max,
    h=st.integers(min_value=0, max_value=10000),
)
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L15_wait_before_retry_rejects_header_over_max(attempt: int, retry_after_max: float, h: int) -> None:
    """L15: wait_before_retry with Retry-After header > retry_after_max returns None."""
    max_int = int(retry_after_max)
    # Ensure h > int(retry_after_max) as required by the law
    assume(h > max_int)
    cfg = RetryConfig(
        retry_after_max=retry_after_max,
        respect_retry_after=True,
        jitter=False,
    )
    resp = mock.Mock(spec=requests.Response)
    resp.headers = {"Retry-After": str(h)}
    result = cfg.wait_before_retry(attempt, response=resp)
    assert result is None


# ============================================================================
# L16: respect_retry_after=False, jitter off: wait_before_retry(n, resp) == wait_for_attempt(n)
#      whatever the header says.
# ============================================================================
@given(
    attempt=st_attempt,
    base=st_backoff_base,
    factor=st_backoff_factor,
    max_val=st_backoff_max,
    retry_after_max=st_retry_after_max,
)
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L16_respect_retry_after_false_uses_backoff(attempt: int, base: float, factor: float, max_val: float, retry_after_max: float) -> None:
    """L16: respect_retry_after=False, jitter off: wait_before_retry(n, resp) == wait_for_attempt(n)."""
    cfg = RetryConfig(
        backoff_base=base,
        backoff_factor=factor,
        backoff_max=max_val,
        retry_after_max=retry_after_max,
        respect_retry_after=False,
        jitter=False,
    )
    resp = mock.Mock(spec=requests.Response)
    resp.headers = {"Retry-After": "999999"}
    result = cfg.wait_before_retry(attempt, response=resp)
    expected = cfg.wait_for_attempt(attempt)
    assert result == pytest.approx(expected, rel=1e-9, abs=1e-9)


# ============================================================================
# L17: response=None, jitter off: wait_before_retry(n, None) == wait_for_attempt(n).
# ============================================================================
@given(
    attempt=st_attempt,
    base=st_backoff_base,
    factor=st_backoff_factor,
    max_val=st_backoff_max,
)
@settings(derandomize=True, max_examples=200, deadline=None, database=None)
def test_L17_wait_before_retry_none_uses_backoff(attempt: int, base: float, factor: float, max_val: float) -> None:
    """L17: response=None, jitter off: wait_before_retry(n, None) == wait_for_attempt(n)."""
    cfg = RetryConfig(
        backoff_base=base,
        backoff_factor=factor,
        backoff_max=max_val,
        jitter=False,
    )
    result = cfg.wait_before_retry(attempt, response=None)
    expected = cfg.wait_for_attempt(attempt)
    assert result == pytest.approx(expected, rel=1e-9, abs=1e-9)
