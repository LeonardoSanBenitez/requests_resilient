"""ResilientSession with a deadline and with idempotency keys (design 0002).

Requests go through a recording transport adapter mounted on the session, so what is checked
is what ``requests`` prepared to send: headers after the session's and the request's were
merged, and the timeout handed to the transport.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator, Mapping
from typing import Any
from unittest import mock

import pytest
import requests
from requests.adapters import HTTPAdapter

import requests_resilient
from requests_resilient import DeadlineExceededError, MaxRetriesExceededError, ResilientSession, RetryConfig
from requests_resilient.synchronous import configure

URL = "https://api.example.com/v1/charges"

Step = int | BaseException | Callable[[], int | BaseException]


class Recorder(HTTPAdapter):
    """A transport that answers from a script and remembers every request it was given."""

    def __init__(self, script: list[Step]) -> None:
        super().__init__()
        self.script = list(script)
        self.sent: list[requests.PreparedRequest] = []
        self.timeouts: list[Any] = []

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:  # type: ignore[override]
        self.sent.append(request)
        self.timeouts.append(kwargs.get("timeout"))
        step = self.script.pop(0)
        if callable(step) and not isinstance(step, BaseException):
            step = step()
        if isinstance(step, BaseException):
            raise step
        response = requests.Response()
        response.status_code = step
        response.request = request
        response.url = request.url or ""
        return response

    def keys(self, name: str = "Idempotency-Key") -> list[str | None]:
        return [r.headers.get(name) for r in self.sent]


class FakeTime:
    """Stands in for time.monotonic and time.sleep together: sleeping moves the clock."""

    def __init__(self) -> None:
        self.now = 500.0
        self.slept: list[float] = []
        self.overrun = 0.0  # extra time each sleep takes, as on a loaded machine

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds + self.overrun

    def takes(self, seconds: float, result: int | BaseException) -> Callable[[], int | BaseException]:
        """A script step for an attempt that lasts ``seconds``."""

        def step() -> int | BaseException:
            self.now += seconds
            return result

        return step


@pytest.fixture
def fake_time() -> Iterator[FakeTime]:
    t = FakeTime()
    with mock.patch("time.monotonic", t.monotonic), mock.patch("time.sleep", t.sleep):
        yield t


def session_with(script: list[Step], **kw: Any) -> tuple[ResilientSession, Recorder]:
    config = kw.pop("retry_config", None) or RetryConfig(jitter=False, backoff_base=1.0, backoff_factor=2.0)
    s = ResilientSession(retry_config=config, **kw)
    recorder = Recorder(script)
    s.mount("https://", recorder)
    return s, recorder


def cfg(**kw: Any) -> RetryConfig:
    kw.setdefault("jitter", False)
    kw.setdefault("backoff_base", 1.0)
    kw.setdefault("backoff_factor", 2.0)
    return RetryConfig(**kw)


class TestTimeouts:
    def test_without_a_deadline_the_callers_timeout_reaches_the_transport_untouched(self, fake_time: FakeTime) -> None:
        s, rec = session_with([200])
        s.get(URL, timeout=(3.05, 27))
        assert rec.timeouts == [(3.05, 27)]

    def test_without_a_deadline_and_without_a_timeout_none_is_sent(self, fake_time: FakeTime) -> None:
        s, rec = session_with([200])
        s.get(URL)
        assert rec.timeouts == [None]

    def test_each_attempt_gets_what_is_left(self, fake_time: FakeTime) -> None:
        s, rec = session_with([fake_time.takes(2.0, 500), 200], retry_config=cfg(deadline=10.0))
        assert s.get(URL).status_code == 200
        assert fake_time.slept == [1.0]
        assert rec.timeouts == [10.0, pytest.approx(7.0)]

    def test_a_smaller_caller_timeout_wins(self, fake_time: FakeTime) -> None:
        s, rec = session_with([500, 200], retry_config=cfg(deadline=10.0))
        s.get(URL, timeout=4.0)
        assert rec.timeouts == [4.0, 4.0]

    def test_a_larger_caller_timeout_is_capped(self, fake_time: FakeTime) -> None:
        s, rec = session_with([200], retry_config=cfg(deadline=10.0))
        s.get(URL, timeout=30)
        assert rec.timeouts == [10.0]

    def test_a_connect_read_pair_is_capped_part_by_part(self, fake_time: FakeTime) -> None:
        s, rec = session_with([200, 200], retry_config=cfg(deadline=10.0))
        s.get(URL, timeout=(3.0, None))
        s.get(URL, timeout=(None, 60.0))
        assert rec.timeouts == [(3.0, 10.0), (10.0, 10.0)]

    def test_the_callers_kwargs_are_not_changed(self, fake_time: FakeTime) -> None:
        s, _ = session_with([200], retry_config=cfg(deadline=10.0))
        kwargs: dict[str, Any] = {"timeout": 30}
        s.get(URL, **kwargs)
        assert kwargs == {"timeout": 30}


class TestDeadline:
    def test_a_wait_that_does_not_fit_returns_the_last_response(self, fake_time: FakeTime) -> None:
        s, rec = session_with([fake_time.takes(4.0, 503), fake_time.takes(4.0, 503), 200], retry_config=cfg(max_retries=5, deadline=10.0))
        resp = s.get(URL)
        assert resp.status_code == 503
        assert len(rec.sent) == 2  # 4 + 1 + 4 = 9 s used; the next wait, 2 s, would end past the deadline
        assert fake_time.slept == [1.0]

    def test_only_errors_raise_deadline_exceeded(self, fake_time: FakeTime) -> None:
        boom = requests.ConnectionError("refused")
        s, rec = session_with([fake_time.takes(4.0, boom), fake_time.takes(4.0, boom)], retry_config=cfg(max_retries=5, deadline=10.0))
        with pytest.raises(DeadlineExceededError) as info:
            s.get(URL)
        assert isinstance(info.value, MaxRetriesExceededError)
        assert info.value.last_exception is boom
        assert str(info.value) == f"GET {URL} did not complete within the 10.0s deadline (2 attempts)"
        assert len(rec.sent) == 2

    def test_a_timeout_spent_against_the_deadline_is_not_retried(self, fake_time: FakeTime) -> None:
        slow = requests.ReadTimeout("read timed out")
        s, rec = session_with([fake_time.takes(10.0, slow)], retry_config=cfg(max_retries=5, deadline=10.0))
        with pytest.raises(DeadlineExceededError):
            s.get(URL)
        assert len(rec.sent) == 1
        assert fake_time.slept == []

    def test_a_long_retry_after_inside_retry_after_max_but_past_the_deadline_returns_the_response(self, fake_time: FakeTime) -> None:
        s, rec = session_with([], retry_config=cfg(deadline=10.0))

        def with_header(request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
            r = requests.Response()
            r.status_code = 429
            r.headers["Retry-After"] = "30"
            r.request = request
            return r

        with mock.patch.object(rec, "send", side_effect=with_header) as send:
            resp = s.get(URL)
        assert resp.status_code == 429
        assert send.call_count == 1
        assert fake_time.slept == []

    def test_a_sleep_that_overruns_the_deadline_is_not_followed_by_an_attempt(self, fake_time: FakeTime) -> None:
        fake_time.overrun = 9.0  # asked for 1 s, got 10 s
        s, rec = session_with([503, 200], retry_config=cfg(max_retries=5, deadline=10.0))
        assert s.get(URL).status_code == 503
        assert len(rec.sent) == 1
        assert fake_time.slept == [1.0]

    def test_an_error_mid_way_and_a_response_earlier_returns_the_response(self, fake_time: FakeTime) -> None:
        # Mirrors the ATTEMPTS rule: a real response beats an exception when the request gives up.
        boom = requests.ConnectionError("reset")
        s, rec = session_with([fake_time.takes(3.0, 503), fake_time.takes(5.0, boom)], retry_config=cfg(max_retries=5, deadline=10.0))
        assert s.get(URL).status_code == 503
        assert len(rec.sent) == 2


class TestIdempotencyKeys:
    def test_post_without_a_key_is_not_retried(self, fake_time: FakeTime) -> None:
        s, rec = session_with([503, 200])
        assert s.post(URL).status_code == 503
        assert len(rec.sent) == 1

    def test_post_with_a_key_is_retried_and_the_same_key_is_sent_each_time(self, fake_time: FakeTime) -> None:
        s, rec = session_with([503, requests.ConnectionError("reset"), 200])
        assert s.post(URL, headers={"Idempotency-Key": "k-123"}).status_code == 200
        assert rec.keys() == ["k-123", "k-123", "k-123"]

    def test_the_header_name_is_matched_without_regard_to_case(self, fake_time: FakeTime) -> None:
        s, rec = session_with([503, 200])
        assert s.post(URL, headers={"idempotency-key": "k-1"}).status_code == 200
        assert len(rec.sent) == 2

    def test_a_key_on_the_session_counts(self, fake_time: FakeTime) -> None:
        s, rec = session_with([503, 200])
        s.headers["Idempotency-Key"] = "session-wide"
        assert s.patch(URL).status_code == 200
        assert rec.keys() == ["session-wide", "session-wide"]

    def test_a_request_that_removes_the_sessions_key_is_not_retried(self, fake_time: FakeTime) -> None:
        s, rec = session_with([503, 200])
        s.headers["Idempotency-Key"] = "session-wide"
        assert s.post(URL, headers={"Idempotency-Key": None}).status_code == 503
        assert rec.keys() == [None]

    def test_an_empty_key_is_no_key(self, fake_time: FakeTime) -> None:
        s, rec = session_with([503, 200])
        assert s.post(URL, headers={"Idempotency-Key": ""}).status_code == 503
        assert len(rec.sent) == 1

    def test_a_custom_header_name(self, fake_time: FakeTime) -> None:
        s, rec = session_with([503, 200], idempotency_header="X-Request-Id")
        assert s.post(URL, headers={"X-Request-Id": "r-9"}).status_code == 200
        assert rec.keys("X-Request-Id") == ["r-9", "r-9"]
        s2, rec2 = session_with([503, 200], idempotency_header="X-Request-Id")
        assert s2.post(URL, headers={"Idempotency-Key": "k"}).status_code == 503

    def test_auto_adds_one_key_and_keeps_it_across_attempts(self, fake_time: FakeTime) -> None:
        s, rec = session_with([503, 503, 200], idempotency_key="auto")
        caller_headers = {"Accept": "application/json"}
        assert s.post(URL, headers=caller_headers).status_code == 200
        keys = rec.keys()
        assert len(keys) == 3 and len(set(keys)) == 1
        assert keys[0] is not None and uuid.UUID(keys[0]).version == 4
        assert sum(1 for name in rec.sent[0].headers if name.lower() == "idempotency-key") == 1
        assert caller_headers == {"Accept": "application/json"}

    def test_auto_gives_each_request_its_own_key(self, fake_time: FakeTime) -> None:
        s, rec = session_with([200, 200], idempotency_key="auto")
        s.post(URL)
        s.post(URL)
        assert rec.keys()[0] != rec.keys()[1]

    def test_auto_never_replaces_a_callers_key(self, fake_time: FakeTime) -> None:
        s, rec = session_with([503, 200], idempotency_key="auto")
        s.post(URL, headers={"idempotency-key": "mine"})
        assert rec.keys() == ["mine", "mine"]

    def test_auto_respects_a_request_that_removes_the_key(self, fake_time: FakeTime) -> None:
        s, rec = session_with([503, 200], idempotency_key="auto")
        assert s.post(URL, headers={"Idempotency-Key": None}).status_code == 503
        assert rec.keys() == [None]

    @pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
    def test_auto_leaves_methods_that_are_idempotent_already_alone(self, fake_time: FakeTime, method: str) -> None:
        s, rec = session_with([503, 200], idempotency_key="auto")
        assert s.request(method, URL).status_code == 200
        assert rec.keys() == [None, None]

    def test_auto_keys_other_unsafe_methods(self, fake_time: FakeTime) -> None:
        s, rec = session_with([503, 200], idempotency_key="auto")
        assert s.request("LOCK", URL).status_code == 200
        assert rec.keys()[0] is not None and rec.keys()[0] == rec.keys()[1]

    def test_retry_on_post_still_retries_without_a_key(self, fake_time: FakeTime) -> None:
        s, rec = session_with([503, 200], retry_on_post=True)
        assert s.post(URL).status_code == 200
        assert rec.keys() == [None, None]

    @pytest.mark.parametrize("bad", ["yes", "AUTO", True])
    def test_only_auto_or_none_is_accepted(self, bad: object) -> None:
        with pytest.raises(ValueError, match="idempotency_key"):
            ResilientSession(idempotency_key=bad)  # type: ignore[arg-type]


class TestConfigure:
    def test_configure_passes_the_key_options_through(self, fake_time: FakeTime) -> None:
        configure(retry_config=cfg(), idempotency_key="auto", idempotency_header="X-Key")
        try:
            session = requests_resilient.synchronous._session()
            assert session.idempotency_key == "auto"
            assert session.idempotency_header == "X-Key"
        finally:
            configure()


def test_header_lookup_handles_a_case_insensitive_mapping(fake_time: FakeTime) -> None:
    s, rec = session_with([503, 200])
    headers: Mapping[str, str] = requests.structures.CaseInsensitiveDict({"IDEMPOTENCY-KEY": "k"})
    assert s.post(URL, headers=headers).status_code == 200
    assert len(rec.sent) == 2
