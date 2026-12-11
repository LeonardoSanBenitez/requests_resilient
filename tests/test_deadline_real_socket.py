"""The deadline and idempotency keys against a real HTTP server on 127.0.0.1.

The other tests replace the transport. These go through the whole ``requests`` and ``urllib3``
stack, to show that the timeout the session computes is the one a socket obeys. Each test
takes well under two seconds.
"""

from __future__ import annotations

import http.server
import threading
import time
from collections.abc import Iterator

import pytest
import requests

from requests_resilient import DeadlineExceededError, ResilientSession, RetryConfig


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    script: list[tuple[float, int]]  # (seconds to wait before answering, status)
    seen_keys: list[str | None]


class Handler(http.server.BaseHTTPRequestHandler):
    server: Server

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self.server.seen_keys.append(self.headers.get("Idempotency-Key"))
        delay, status = self.server.script.pop(0) if self.server.script else (0.0, 200)
        time.sleep(delay)
        try:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except OSError:
            pass  # the client gave up first, which is what some tests expect

    do_GET = _answer
    do_POST = _answer


@pytest.fixture
def server() -> Iterator[Server]:
    srv = Server(("127.0.0.1", 0), Handler)
    srv.script = []
    srv.seen_keys = []
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()


def url(srv: Server) -> str:
    return f"http://127.0.0.1:{srv.server_address[1]}/"


def test_a_slow_server_is_cut_off_at_the_deadline(server: Server) -> None:
    server.script = [(3.0, 200)]
    session = ResilientSession(retry_config=RetryConfig(max_retries=5, backoff_base=0.05, jitter=False, deadline=0.5))
    started = time.monotonic()
    with pytest.raises(DeadlineExceededError) as info:
        session.get(url(server))
    elapsed = time.monotonic() - started
    assert isinstance(info.value.last_exception, requests.Timeout)
    assert 0.4 < elapsed < 1.5, elapsed
    assert len(server.seen_keys) == 1


def test_retries_fit_inside_the_deadline_and_the_last_response_comes_back(server: Server) -> None:
    server.script = [(0.0, 503)] * 50
    session = ResilientSession(retry_config=RetryConfig(max_retries=50, backoff_base=0.1, backoff_factor=1.0, jitter=False, deadline=0.55))
    started = time.monotonic()
    response = session.get(url(server))
    elapsed = time.monotonic() - started
    assert response.status_code == 503
    assert elapsed < 0.55 + 0.2, elapsed
    assert 3 <= len(server.seen_keys) <= 6


def test_a_post_with_a_key_is_retried_with_the_same_key_on_the_wire(server: Server) -> None:
    server.script = [(0.0, 503), (0.0, 502), (0.0, 201)]
    session = ResilientSession(retry_config=RetryConfig(backoff_base=0.01, jitter=False))
    response = session.post(url(server), json={"amount": 100}, headers={"Idempotency-Key": "order-42"})
    assert response.status_code == 201
    assert server.seen_keys == ["order-42", "order-42", "order-42"]


def test_auto_puts_one_generated_key_on_every_attempt(server: Server) -> None:
    server.script = [(0.0, 503), (0.0, 201)]
    session = ResilientSession(retry_config=RetryConfig(backoff_base=0.01, jitter=False), idempotency_key="auto")
    assert session.post(url(server), data=b"x").status_code == 201
    assert len(server.seen_keys) == 2 and server.seen_keys[0] is not None
    assert server.seen_keys[0] == server.seen_keys[1]
