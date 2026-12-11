"""The httpx transports (design 0006), sync and async, around httpx's own MockTransport."""

from __future__ import annotations

import http.server
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from typing import Any
from unittest import mock

import anyio
import httpx
import pytest

from requests_resilient import CircuitBreaker, CircuitOpenError, RetryBudget, RetryConfig
from requests_resilient.httpx import AsyncResilientTransport, ResilientTransport

URL = "https://api.example.com/v1/items"
FAST = RetryConfig(max_retries=3, backoff_base=1.0, backoff_factor=2.0, jitter=False)

Step = int | Exception


class Script:
    """Answers attempts from a list, and records each request the inner transport received."""

    def __init__(self, steps: list[Step]) -> None:
        self.steps = list(steps)
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        request.read()
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return httpx.Response(step, request=request)


def client(script: Script, config: RetryConfig = FAST, **kw: Any) -> httpx.Client:
    return httpx.Client(transport=ResilientTransport(httpx.MockTransport(script), retry_config=config, **kw))


@pytest.fixture
def slept() -> Iterator[list[float]]:
    waits: list[float] = []
    with mock.patch("time.sleep", waits.append):
        yield waits


class TestSync:
    def test_a_server_error_then_success(self, slept: list[float]) -> None:
        s = Script([503, 200])
        assert client(s).get(URL).status_code == 200
        assert len(s.seen) == 2
        assert slept == [1.0]

    def test_attempts_run_out_and_the_last_response_comes_back(self, slept: list[float]) -> None:
        s = Script([503, 503, 503])
        assert client(s).get(URL).status_code == 503
        assert slept == [1.0, 2.0]

    def test_connection_errors_then_success(self, slept: list[float]) -> None:
        s = Script([httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("closed"), 200])
        assert client(s, RetryConfig(max_retries=4, backoff_base=0.0)).get(URL).status_code == 200

    def test_the_last_httpx_exception_is_re_raised(self, slept: list[float]) -> None:
        last = httpx.ConnectError("third")
        s = Script([httpx.ConnectError("first"), httpx.ConnectError("second"), last])
        with pytest.raises(httpx.ConnectError) as info:
            client(s).get(URL)
        assert info.value is last

    def test_other_transport_errors_propagate_at_once(self, slept: list[float]) -> None:
        s = Script([httpx.UnsupportedProtocol("ftp?"), 200])
        with pytest.raises(httpx.UnsupportedProtocol):
            client(s).get(URL)
        assert len(s.seen) == 1

    def test_post_is_not_retried_without_a_key(self, slept: list[float]) -> None:
        s = Script([503, 200])
        assert client(s).post(URL, json={"a": 1}).status_code == 503

    def test_post_with_a_key_is_retried_with_the_same_key(self, slept: list[float]) -> None:
        s = Script([503, httpx.ConnectError("reset"), 201])
        r = client(s).post(URL, json={"a": 1}, headers={"idempotency-key": "k-9"})
        assert r.status_code == 201
        assert [q.headers.get("Idempotency-Key") for q in s.seen] == ["k-9"] * 3
        assert [q.content for q in s.seen] == [b'{"a":1}'] * 3

    def test_auto_adds_one_key_for_post_only(self, slept: list[float]) -> None:
        s = Script([503, 201, 200])
        c = client(s, idempotency_key="auto")
        c.post(URL, content=b"x")
        c.get(URL)
        keys = [q.headers.get("Idempotency-Key") for q in s.seen]
        assert keys[0] is not None and keys[0] == keys[1] and keys[2] is None

    def test_a_streaming_body_is_sent_once(self, slept: list[float]) -> None:
        def body() -> Iterator[bytes]:
            yield b"chunk"

        s = Script([503, 200])
        assert client(s).put(URL, content=body()).status_code == 503
        assert len(s.seen) == 1

    def test_timeouts_are_capped_by_the_deadline_in_extensions(self) -> None:
        now = [100.0]

        def sleep(seconds: float) -> None:
            now[0] += seconds

        s = Script([503, 200])
        cfg = RetryConfig(max_retries=3, backoff_base=1.0, jitter=False, deadline=4.0)
        with mock.patch("time.sleep", sleep), mock.patch("time.monotonic", lambda: now[0]):
            client(s, cfg).get(URL, timeout=httpx.Timeout(10.0, connect=2.0))
        first, second = (q.extensions["timeout"] for q in s.seen)
        assert first == {"connect": 2.0, "read": 4.0, "write": 4.0, "pool": 4.0}
        assert second == {"connect": 2.0, "read": 3.0, "write": 3.0, "pool": 3.0}

    def test_an_unlimited_timeout_becomes_what_is_left(self) -> None:
        s = Script([200])
        cfg = RetryConfig(deadline=4.0)
        with mock.patch("time.monotonic", lambda: 100.0):
            client(s, cfg).get(URL, timeout=None)
        assert s.seen[0].extensions["timeout"] == {"connect": 4.0, "read": 4.0, "write": 4.0, "pool": 4.0}

    def test_without_a_deadline_the_request_is_passed_untouched(self, slept: list[float]) -> None:
        s = Script([200])
        client(s).get(URL, timeout=7.0)
        assert s.seen[0].extensions["timeout"] == {"connect": 7.0, "read": 7.0, "write": 7.0, "pool": 7.0}

    def test_is_retryable_receives_the_httpx_response(self, slept: list[float]) -> None:
        got: list[object] = []

        def never(response: Any) -> bool:
            got.append(response)
            return False

        s = Script([503])
        client(s, RetryConfig(is_retryable=never)).get(URL)
        assert isinstance(got[0], httpx.Response)

    def test_retry_after_is_honoured(self, slept: list[float]) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            first = not handler.done  # type: ignore[attr-defined]
            handler.done = True  # type: ignore[attr-defined]
            return httpx.Response(429, headers={"Retry-After": "7"}) if first else httpx.Response(200)

        handler.done = False  # type: ignore[attr-defined]
        c = httpx.Client(transport=ResilientTransport(httpx.MockTransport(handler), retry_config=FAST))
        assert c.get(URL).status_code == 200
        assert slept == [7.0]

    def test_an_open_breaker_raises_circuit_open_without_sending(self, slept: list[float]) -> None:
        s = Script([503, 503])
        cfg = RetryConfig(max_retries=1, circuit_breaker=CircuitBreaker(minimum_calls=2, open_for=30.0))
        c = client(s, cfg)
        c.get(URL)
        c.get(URL)
        with pytest.raises(CircuitOpenError):
            c.get(URL)
        assert len(s.seen) == 2

    def test_a_budget_refusal_re_raises_the_last_httpx_error(self, slept: list[float]) -> None:
        last = httpx.ConnectError("again")
        s = Script([httpx.ConnectError("down"), last])
        budget = RetryBudget(ratio=0.0, reserve_per_second=0.1, window=10)  # one retry
        with pytest.raises(httpx.ConnectError) as info:
            client(s, RetryConfig(max_retries=5, backoff_base=0.0, retry_budget=budget)).get(URL)
        assert info.value is last

    def test_closing_the_transport_closes_the_inner_one(self) -> None:
        inner = mock.Mock(spec=httpx.BaseTransport)
        ResilientTransport(inner).close()
        inner.close.assert_called_once()

    @pytest.mark.parametrize("bad", ["yes", True])
    def test_idempotency_key_must_be_auto_or_none(self, bad: object) -> None:
        with pytest.raises(ValueError, match="idempotency_key"):
            ResilientTransport(idempotency_key=bad)  # type: ignore[arg-type]


class TestAsync:
    @pytest.mark.parametrize("backend", ["asyncio", "trio"])
    def test_retries_and_waits_with_anyio(self, backend: str) -> None:
        waits: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            waits.append(seconds)

        async def main() -> list[int]:
            s = Script([503, httpx.ConnectError("reset"), 200])
            t = AsyncResilientTransport(httpx.MockTransport(s), retry_config=FAST)
            async with httpx.AsyncClient(transport=t) as c:
                r = await c.get(URL)
            return [r.status_code, len(s.seen)]

        with mock.patch("anyio.sleep", fake_sleep):
            assert anyio.run(main, backend=backend) == [200, 3]
        assert waits == [1.0, 2.0]

    def test_the_last_httpx_exception_is_re_raised(self) -> None:
        async def main() -> None:
            s = Script([httpx.ConnectError("a"), httpx.ConnectError("b"), httpx.ConnectError("c")])
            t = AsyncResilientTransport(httpx.MockTransport(s), retry_config=RetryConfig(backoff_base=0.0))
            async with httpx.AsyncClient(transport=t) as c:
                await c.get(URL)

        with pytest.raises(httpx.ConnectError, match="^c$"):
            anyio.run(main)

    def test_an_open_breaker_raises_circuit_open(self) -> None:
        async def main() -> int:
            s = Script([503, 503])
            cfg = RetryConfig(max_retries=1, circuit_breaker=CircuitBreaker(minimum_calls=2, open_for=30.0))
            t = AsyncResilientTransport(httpx.MockTransport(s), retry_config=cfg)
            async with httpx.AsyncClient(transport=t) as c:
                await c.get(URL)
                await c.get(URL)
                try:
                    await c.get(URL)
                except CircuitOpenError:
                    return len(s.seen)
            return -1

        assert anyio.run(main) == 2


# A real server, to show that a streamed response retried after gives its connection back.
class Handler(http.server.BaseHTTPRequestHandler):
    statuses: list[int] = []

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        status = Handler.statuses.pop(0) if Handler.statuses else 200
        body = b"x" * 100_000
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass


@pytest.fixture
def server() -> Iterator[str]:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/"
    finally:
        srv.shutdown()
        srv.server_close()


def run_streamed(make: Callable[[], httpx.Client], url: str) -> tuple[int, int]:
    with make() as c, c.stream("GET", url) as r:
        return r.status_code, len(r.read())


def test_sync_streamed_retries_through_a_pool_of_one(server: str) -> None:
    Handler.statuses = [503, 503]
    inner = httpx.HTTPTransport(limits=httpx.Limits(max_connections=1))
    cfg = RetryConfig(max_retries=3, backoff_base=0.0)
    make = lambda: httpx.Client(transport=ResilientTransport(inner, retry_config=cfg), timeout=httpx.Timeout(5.0, pool=2.0))  # noqa: E731
    assert run_streamed(make, server) == (200, 100_000)


def test_async_streamed_retries_through_a_pool_of_one(server: str) -> None:
    Handler.statuses = [503, 503]

    async def main() -> tuple[int, int]:
        inner = httpx.AsyncHTTPTransport(limits=httpx.Limits(max_connections=1))
        t = AsyncResilientTransport(inner, retry_config=RetryConfig(max_retries=3, backoff_base=0.0))
        async with httpx.AsyncClient(transport=t, timeout=httpx.Timeout(5.0, pool=2.0)) as c, c.stream("GET", server) as r:
            return r.status_code, len(await r.aread())

    assert anyio.run(main) == (200, 100_000)


def test_the_package_imports_without_httpx() -> None:
    script = "import sys; sys.modules['httpx'] = None; import requests_resilient; print('ok')"
    r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr
