"""Characterization tests for ResilientSession - pins down exactly what the code does today."""

from __future__ import annotations

from unittest import mock

import pytest
import requests

from requests_resilient.errors import MaxRetriesExceededError
from requests_resilient.retry import RetryConfig
from requests_resilient.session import ResilientSession


def _make_response(status_code: int, headers: dict | None = None) -> mock.Mock:
    r = mock.Mock(spec=requests.Response)
    r.status_code = status_code
    r.headers = headers if headers is not None else {}
    return r


# ---- Scenario 1: GET, m=3, 200 returns it, 1 call, no sleep ----
def test_get_200_returns_it_one_call_no_sleep() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, jitter=False))
    ok_response = _make_response(200)

    with mock.patch.object(requests.Session, "request", return_value=ok_response) as mock_req:
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is ok_response
    assert mock_req.call_count == 1
    sleep_mock.assert_not_called()


# ---- Scenario 2: GET, m=3, 404 returns it, 1 call, no sleep ----
def test_get_404_returns_it_one_call_no_sleep() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, jitter=False))
    not_found = _make_response(404)

    with mock.patch.object(requests.Session, "request", return_value=not_found) as mock_req:
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is not_found
    assert mock_req.call_count == 1
    sleep_mock.assert_not_called()


# ---- Scenario 3: GET, m=3, b=1, f=2, 500,500,200 returns 200, 3 calls, sleeps [1.0, 2.0] ----
def test_get_500_500_200_returns_200_three_calls_sleeps_1_2() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, backoff_base=1.0, backoff_factor=2.0, jitter=False))
    r1 = _make_response(500)
    r2 = _make_response(500)
    r3 = _make_response(200)

    with mock.patch.object(requests.Session, "request", side_effect=[r1, r2, r3]) as mock_req:
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is r3
    assert mock_req.call_count == 3
    sleep_args = [c.args[0] for c in sleep_mock.call_args_list]
    assert sleep_args == [1.0, 2.0]


# ---- Scenario 4: GET, m=3, b=1, f=2, 500,500,500 returns THIRD 500, 3 calls, sleeps [1.0, 2.0] ----
def test_get_500_three_times_returns_third_500() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, backoff_base=1.0, backoff_factor=2.0, jitter=False))
    r1 = _make_response(500)
    r2 = _make_response(500)
    r3 = _make_response(500)

    with mock.patch.object(requests.Session, "request", side_effect=[r1, r2, r3]) as mock_req:
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is r3
    assert mock_req.call_count == 3
    sleep_args = [c.args[0] for c in sleep_mock.call_args_list]
    assert sleep_args == [1.0, 2.0]


# ---- Scenario 5: GET, m=3, ConnectionError x3 raises MaxRetriesExceededError ----
def test_get_connection_error_three_times_raises_max_retries_exceeded() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, jitter=False))
    exc1 = requests.ConnectionError("boom1")
    exc2 = requests.ConnectionError("boom2")
    exc3 = requests.ConnectionError("boom3")

    with mock.patch.object(requests.Session, "request", side_effect=[exc1, exc2, exc3]) as mock_req:
        with mock.patch("time.sleep"):
            with pytest.raises(MaxRetriesExceededError) as exc_info:
                session.get("https://example.com")

    assert exc_info.value.last_exception is exc3
    assert "All 3 attempts failed" in str(exc_info.value)
    assert mock_req.call_count == 3


# ---- Scenario 6: GET, m=3, b=1, Timeout, 200 returns 200, 2 calls, sleeps [1.0] ----
def test_get_timeout_then_200_returns_200_two_calls_sleeps_1() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, backoff_base=1.0, jitter=False))
    timeout_exc = requests.Timeout("slow")
    ok_response = _make_response(200)

    with mock.patch.object(requests.Session, "request", side_effect=[timeout_exc, ok_response]) as mock_req:
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is ok_response
    assert mock_req.call_count == 2
    sleep_args = [c.args[0] for c in sleep_mock.call_args_list]
    assert sleep_args == [1.0]


# ---- Scenario 7: POST, default retry_on_post, 500 returns it, 1 call, no sleep ----
def test_post_default_retry_on_post_false_500_returns_it() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, jitter=False))
    server_error = _make_response(500)

    with mock.patch.object(requests.Session, "request", return_value=server_error) as mock_req:
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.post("https://example.com")

    assert resp is server_error
    assert mock_req.call_count == 1
    sleep_mock.assert_not_called()


# ---- Scenario 8: POST, retry_on_post=True, m=3, b=1, f=2, 500, 200 returns 200, 2 calls ----
def test_post_retry_on_post_true_500_200_returns_200_two_calls() -> None:
    session = ResilientSession(
        retry_config=RetryConfig(max_retries=3, backoff_base=1.0, backoff_factor=2.0, jitter=False),
        retry_on_post=True,
    )
    r1 = _make_response(500)
    r2 = _make_response(200)

    with mock.patch.object(requests.Session, "request", side_effect=[r1, r2]) as mock_req:
        with mock.patch("time.sleep"):
            resp = session.post("https://example.com")

    assert resp is r2
    assert mock_req.call_count == 2


# ---- Scenario 9: PATCH, retry_on_post=True, m=3, 503, 200 returns 200, 2 calls ----
def test_patch_retry_on_post_true_503_200_returns_200_two_calls() -> None:
    session = ResilientSession(
        retry_config=RetryConfig(max_retries=3, jitter=False),
        retry_on_post=True,
    )
    r1 = _make_response(503)
    r2 = _make_response(200)

    with mock.patch.object(requests.Session, "request", side_effect=[r1, r2]) as mock_req:
        with mock.patch("time.sleep"):
            resp = session.patch("https://example.com")

    assert resp is r2
    assert mock_req.call_count == 2


# ---- Scenario 10: PATCH, default, 503 returns it, 1 call ----
def test_patch_default_503_returns_it_one_call() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, jitter=False))
    service_unavailable = _make_response(503)

    with mock.patch.object(requests.Session, "request", return_value=service_unavailable) as mock_req:
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.patch("https://example.com")

    assert resp is service_unavailable
    assert mock_req.call_count == 1
    sleep_mock.assert_not_called()


# ---- Scenario 11: POST, default, ConnectionError raises MaxRetriesExceededError after 1 call ----
def test_post_default_connection_error_raises_after_one_call() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, jitter=False))
    exc = requests.ConnectionError("down")

    with mock.patch.object(requests.Session, "request", side_effect=exc) as mock_req:
        with mock.patch("time.sleep") as sleep_mock:
            with pytest.raises(MaxRetriesExceededError) as exc_info:
                session.post("https://example.com")

    assert mock_req.call_count == 1
    sleep_mock.assert_not_called()
    assert "failed:" in str(exc_info.value)


# ---- Scenario 12: GET, retry_on_exception=False, ConnectionError raises after 1 call ----
def test_get_retry_on_exception_false_connection_error_raises() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, retry_on_exception=False, jitter=False))
    exc = requests.ConnectionError("down")

    with mock.patch.object(requests.Session, "request", side_effect=exc) as mock_req:
        with mock.patch("time.sleep") as sleep_mock:
            with pytest.raises(MaxRetriesExceededError):
                session.get("https://example.com")

    assert mock_req.call_count == 1
    sleep_mock.assert_not_called()


# ---- Scenario 13: PUT, DELETE, HEAD, OPTIONS with 500, 200 returns 200, 2 calls ----
@pytest.mark.parametrize("method_name", ["put", "delete", "head", "options"])
def test_idempotent_methods_500_200_returns_200_two_calls(method_name: str) -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, jitter=False))
    r1 = _make_response(500)
    r2 = _make_response(200)

    method = getattr(session, method_name)
    with mock.patch.object(requests.Session, "request", side_effect=[r1, r2]) as mock_req:
        with mock.patch("time.sleep"):
            resp = method("https://example.com")

    assert resp is r2
    assert mock_req.call_count == 2


# ---- Scenario 14: session.request("get", ...) lower-case, 500, 200 returns 200, 2 calls ----
def test_lowercase_method_500_200_returns_200_two_calls() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, jitter=False))
    r1 = _make_response(500)
    r2 = _make_response(200)

    with mock.patch.object(requests.Session, "request", side_effect=[r1, r2]) as mock_req:
        with mock.patch("time.sleep"):
            resp = session.request("get", "https://example.com")

    assert resp is r2
    assert mock_req.call_count == 2


# ---- Scenario 15: GET, m=3, 429 with Retry-After:7, 200 sleeps [7.0] ----
def test_get_429_retry_after_7_200_sleeps_7() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, jitter=False))
    r1 = _make_response(429, headers={"Retry-After": "7"})
    r2 = _make_response(200)

    with mock.patch.object(requests.Session, "request", side_effect=[r1, r2]):
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is r2
    sleep_args = [c.args[0] for c in sleep_mock.call_args_list]
    assert sleep_args == [7.0]


# ---- Scenario 16: GET, retry_after_max=5, 429 with Retry-After:10 returns 429, 1 call ----
def test_get_retry_after_max_5_429_retry_after_10_returns_429() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, retry_after_max=5.0, jitter=False))
    r1 = _make_response(429, headers={"Retry-After": "10"})

    with mock.patch.object(requests.Session, "request", return_value=r1) as mock_req:
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is r1
    assert mock_req.call_count == 1
    sleep_mock.assert_not_called()


# ---- Scenario 17: GET, retry_after_max=5, 429 with Retry-After:5, 200 sleeps [5.0] ----
def test_get_retry_after_max_5_429_retry_after_5_200_sleeps_5() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, retry_after_max=5.0, jitter=False))
    r1 = _make_response(429, headers={"Retry-After": "5"})
    r2 = _make_response(200)

    with mock.patch.object(requests.Session, "request", side_effect=[r1, r2]):
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is r2
    sleep_args = [c.args[0] for c in sleep_mock.call_args_list]
    assert sleep_args == [5.0]


# ---- Scenario 18: GET, respect_retry_after=False, b=1, 429 Retry-After:30, 200 sleeps [1.0] ----
def test_get_respect_retry_after_false_429_retry_after_30_200_sleeps_1() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, backoff_base=1.0, respect_retry_after=False, jitter=False))
    r1 = _make_response(429, headers={"Retry-After": "30"})
    r2 = _make_response(200)

    with mock.patch.object(requests.Session, "request", side_effect=[r1, r2]):
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is r2
    sleep_args = [c.args[0] for c in sleep_mock.call_args_list]
    assert sleep_args == [1.0]


# ---- Scenario 19: GET, m=3, b=1, f=2, 429 Retry-After:30, ConnectionError, 200 sleeps [30, 2] ----
def test_get_429_retry_after_30_connection_error_200_sleeps_30_2() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, backoff_base=1.0, backoff_factor=2.0, jitter=False))
    r1 = _make_response(429, headers={"Retry-After": "30"})
    exc = requests.ConnectionError("boom")
    r2 = _make_response(200)

    with mock.patch.object(requests.Session, "request", side_effect=[r1, exc, r2]):
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is r2
    sleep_args = [c.args[0] for c in sleep_mock.call_args_list]
    assert sleep_args == [30.0, 2.0]


# ---- Scenario 20: GET, m=2, 500, ConnectionError returns 500, 2 calls ----
def test_get_500_connection_error_returns_500() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=2, jitter=False))
    r1 = _make_response(500)
    exc = requests.ConnectionError("boom")

    with mock.patch.object(requests.Session, "request", side_effect=[r1, exc]) as mock_req:
        with mock.patch("time.sleep"):
            resp = session.get("https://example.com")

    assert resp is r1
    assert mock_req.call_count == 2


# ---- Scenario 21: GET, m=1, 500 returns it, 1 call, no sleep ----
def test_get_m1_500_returns_it_one_call_no_sleep() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=1, jitter=False))
    r1 = _make_response(500)

    with mock.patch.object(requests.Session, "request", return_value=r1) as mock_req:
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is r1
    assert mock_req.call_count == 1
    sleep_mock.assert_not_called()


# ---- Scenario 22: GET, m=0 raises MaxRetriesExceededError, 0 calls, last_exception is None ----
def test_get_m0_raises_max_retries_exceeded_zero_calls() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=0, jitter=False))

    with mock.patch.object(requests.Session, "request") as mock_req:
        with mock.patch("time.sleep") as sleep_mock:
            with pytest.raises(MaxRetriesExceededError) as exc_info:
                session.get("https://example.com")

    assert mock_req.call_count == 0
    sleep_mock.assert_not_called()
    assert exc_info.value.last_exception is None


# ---- Scenario 23: GET, m=3, b=10, f=10, backoff_max=15, 500,500,200 sleeps [10.0, 15.0] ----
def test_get_backoff_max_15_500_500_200_sleeps_10_15() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, backoff_base=10.0, backoff_factor=10.0, backoff_max=15.0, jitter=False))
    r1 = _make_response(500)
    r2 = _make_response(500)
    r3 = _make_response(200)

    with mock.patch.object(requests.Session, "request", side_effect=[r1, r2, r3]):
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is r3
    sleep_args = [c.args[0] for c in sleep_mock.call_args_list]
    assert sleep_args == [10.0, 15.0]


# ---- Scenario 24: GET, is_retryable=lambda r: r.status_code == 404, 404, 200 returns 200 ----
def test_custom_is_retryable_404_200_returns_200() -> None:
    session = ResilientSession(
        retry_config=RetryConfig(
            max_retries=3,
            jitter=False,
            is_retryable=lambda r: r.status_code == 404,
        )
    )
    r1 = _make_response(404)
    r2 = _make_response(200)

    with mock.patch.object(requests.Session, "request", side_effect=[r1, r2]) as mock_req:
        with mock.patch("time.sleep"):
            resp = session.get("https://example.com")

    assert resp is r2
    assert mock_req.call_count == 2


# ---- Scenario 24 continued: 500 with this predicate is returned after 1 call ----
def test_custom_is_retryable_500_returns_after_one_call() -> None:
    session = ResilientSession(
        retry_config=RetryConfig(
            max_retries=3,
            jitter=False,
            is_retryable=lambda r: r.status_code == 404,
        )
    )
    r1 = _make_response(500)

    with mock.patch.object(requests.Session, "request", return_value=r1) as mock_req:
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is r1
    assert mock_req.call_count == 1
    sleep_mock.assert_not_called()


# ---- Scenario 25: GET with timeout=5, headers={"X": "1"}, 500, 200 every call gets timeout and headers ----
def test_get_with_timeout_and_headers_forwards_kwargs() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, jitter=False))
    r1 = _make_response(500)
    r2 = _make_response(200)

    with mock.patch.object(requests.Session, "request", side_effect=[r1, r2]) as mock_req:
        with mock.patch("time.sleep"):
            resp = session.get("https://example.com", timeout=5, headers={"X": "1"})

    assert resp is r2
    assert mock_req.call_count == 2
    for call in mock_req.call_args_list:
        assert call.kwargs.get("timeout") == 5
        assert call.kwargs.get("headers") == {"X": "1"}


# ---- Scenario 26: GET https://user:secret@example.com/x, m=2, ConnectionError x2 ----
def test_credentials_in_url_redacted_in_exception_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=2, jitter=False))
    exc1 = requests.ConnectionError("boom1")
    exc2 = requests.ConnectionError("boom2")
    url = "https://user:secret@example.com/x"

    with caplog.at_level("DEBUG", logger="requests_resilient.session"):
        with mock.patch.object(requests.Session, "request", side_effect=[exc1, exc2]):
            with mock.patch("time.sleep"):
                with pytest.raises(MaxRetriesExceededError) as exc_info:
                    session.get(url)

    msg = str(exc_info.value)
    assert "secret" not in msg
    assert "***@example.com" in msg
    for record in caplog.records:
        msg = record.getMessage()
        assert "secret" not in msg
        if "example.com" in msg:
            assert "***@example.com" in msg


# ---- Scenario 27: POST https://user:secret@example.com/x, ConnectionError ----
def test_post_credentials_redacted_in_exception() -> None:
    session = ResilientSession(retry_config=RetryConfig(max_retries=3, jitter=False))
    exc = requests.ConnectionError("down")
    url = "https://user:secret@example.com/x"

    with mock.patch.object(requests.Session, "request", side_effect=exc):
        with mock.patch("time.sleep"):
            with pytest.raises(MaxRetriesExceededError) as exc_info:
                session.post(url)

    msg = str(exc_info.value)
    assert "secret" not in msg


# ---- Scenario 28: RetryConfig() defaults except jitter=False, 500,500,500 3 calls sleeps [1, 2] ----
def test_retry_config_defaults_except_jitter_false_500_three_times() -> None:
    cfg = RetryConfig(jitter=False)
    session = ResilientSession(retry_config=cfg)
    r1 = _make_response(500)
    r2 = _make_response(500)
    r3 = _make_response(500)

    with mock.patch.object(requests.Session, "request", side_effect=[r1, r2, r3]):
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is r3
    sleep_args = [c.args[0] for c in sleep_mock.call_args_list]
    assert sleep_args == [1.0, 2.0]


# ---- Scenario 29: RetryConfig() defaults, 429 with Retry-After:121 returns 429 after 1 call ----
def test_retry_config_defaults_429_retry_after_121_returns_429() -> None:
    session = ResilientSession(retry_config=RetryConfig())
    r1 = _make_response(429, headers={"Retry-After": "121"})

    with mock.patch.object(requests.Session, "request", return_value=r1):
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is r1
    sleep_mock.assert_not_called()


# ---- Scenario 30: RetryConfig() defaults, 429 with Retry-After:120, 200 sleeps [120.0] ----
def test_retry_config_defaults_429_retry_after_120_200_sleeps_120() -> None:
    session = ResilientSession(retry_config=RetryConfig(jitter=False))
    r1 = _make_response(429, headers={"Retry-After": "120"})
    r2 = _make_response(200)

    with mock.patch.object(requests.Session, "request", side_effect=[r1, r2]):
        with mock.patch("time.sleep") as sleep_mock:
            resp = session.get("https://example.com")

    assert resp is r2
    sleep_args = [c.args[0] for c in sleep_mock.call_args_list]
    assert sleep_args == [120.0]


# ---- Scenario 31: RetryConfig() defaults, ConnectionError, 200 returns 200 ----
def test_retry_config_defaults_connection_error_200_returns_200() -> None:
    session = ResilientSession(retry_config=RetryConfig(jitter=False))
    exc = requests.ConnectionError("boom")
    r1 = _make_response(200)

    with mock.patch.object(requests.Session, "request", side_effect=[exc, r1]):
        with mock.patch("time.sleep"):
            resp = session.get("https://example.com")

    assert resp is r1
