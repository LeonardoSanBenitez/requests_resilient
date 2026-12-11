"""A response retried after gives its connection back, so a streamed retry cannot starve the pool.

With ``stream=True``, requests cannot return a connection to the pool until the body is read
or ``Response.close()`` is called. A retry that drops the previous response without closing it
holds that connection until garbage collection.
"""

from __future__ import annotations

import http.server
import threading
from collections.abc import Iterator
from unittest import mock

import pytest
import requests

from requests_resilient import ResilientSession, RetryConfig

CFG = RetryConfig(max_retries=3, backoff_base=0.0, jitter=False)


def fake(status: int) -> mock.Mock:
    r = mock.Mock(spec=requests.Response)
    r.status_code = status
    r.headers = {}
    return r


def run(steps: list[object]) -> requests.Response:
    with mock.patch.object(requests.Session, "request", side_effect=steps):
        return ResilientSession(retry_config=CFG).get("https://api.example/", stream=True)


def test_a_body_that_cannot_be_read_is_closed_before_the_retry() -> None:
    r1, r2 = fake(503), fake(200)
    type(r1).content = mock.PropertyMock(side_effect=requests.ConnectionError("cut"))
    assert run([r1, r2]) is r2
    r1.close.assert_called_once()
    r2.close.assert_not_called()


def test_a_response_kept_because_later_attempts_raised_is_not_closed() -> None:
    r1 = fake(503)
    result = run([r1, requests.ConnectionError("reset"), requests.ConnectionError("reset")])
    assert result is r1
    r1.close.assert_not_called()


def test_the_last_retryable_response_returned_when_attempts_run_out_is_not_closed() -> None:
    r1, r2, r3 = fake(503), fake(503), fake(503)
    assert run([r1, r2, r3]) is r3
    r3.close.assert_not_called()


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
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/"
    finally:
        srv.shutdown()
        srv.server_close()


def test_streamed_retries_through_a_pool_of_one_do_not_exhaust_it(server: str) -> None:
    # A pool of one connection that blocks when empty: a connection still held by a discarded
    # 503 makes the retry wait for it for ever. Run the request in a thread and give it 10 s.
    Handler.statuses = [503, 503]
    session = ResilientSession(retry_config=CFG)
    session.mount("http://", requests.adapters.HTTPAdapter(pool_connections=1, pool_maxsize=1, pool_block=True))
    result: list[requests.Response] = []

    def send() -> None:
        response = session.get(server, stream=True, timeout=5.0)
        _ = response.content  # read it: the connection goes back to the pool
        result.append(response)

    worker = threading.Thread(target=send, daemon=True)
    worker.start()
    worker.join(10.0)
    assert not worker.is_alive(), "the retry is stuck waiting for a connection nobody released"
    assert result[0].status_code == 200
