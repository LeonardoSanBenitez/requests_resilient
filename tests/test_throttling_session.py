"""ResilientSession hands the RateLimit field to the engine (design 0003)."""

from __future__ import annotations

from unittest import mock

import requests

from requests_resilient import ResilientSession, RetryConfig


def response(status: int, **headers: str) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    for name, value in headers.items():
        r.headers[name.replace("_", "-")] = value
    return r


def run(responses: list[requests.Response], config: RetryConfig) -> tuple[requests.Response, list[float]]:
    session = ResilientSession(retry_config=config)
    with mock.patch.object(requests.Session, "request", side_effect=responses), mock.patch("time.sleep") as sleep:
        result = session.get("https://api.example.com/")
    return result, [c.args[0] for c in sleep.call_args_list]


def test_a_spent_quota_waits_its_window() -> None:
    result, slept = run([response(429, RateLimit='"default";a=0;w=30'), response(200)], RetryConfig(jitter=False, respect_ratelimit=True))
    assert result.status_code == 200
    assert slept == [30.0]


def test_the_header_name_is_case_insensitive() -> None:
    _, slept = run([response(503, ratelimit='"default";r=0;t=12'), response(200)], RetryConfig(jitter=False, respect_ratelimit=True))
    assert slept == [12.0]


def test_retry_after_wins_on_the_wire_too() -> None:
    _, slept = run([response(429, RateLimit='"d";a=0;w=30', Retry_After="4"), response(200)], RetryConfig(jitter=False, respect_ratelimit=True))
    assert slept == [4.0]


def test_a_429_without_hints_uses_the_throttle_base() -> None:
    _, slept = run([response(429), response(503), response(200)], RetryConfig(jitter=False, backoff_base=0.05, throttle_backoff_base=1.0))
    assert slept == [1.0, 0.1]


def test_a_window_above_retry_after_max_hands_the_response_back() -> None:
    first = response(429, RateLimit='"day";a=0;w=86400')
    result, slept = run([first, response(200)], RetryConfig(jitter=False, respect_ratelimit=True))
    assert result is first
    assert slept == []


def test_by_default_the_window_is_not_used_until_1_0() -> None:
    _, slept = run([response(429, RateLimit='"default";a=0;w=30'), response(200)], RetryConfig(jitter=False))
    assert slept == [1.0]
