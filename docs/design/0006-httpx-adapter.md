# 0006: httpx, sync and async, through a transport

Status: accepted, 2026-12-11 (after a second reading: how `is_retryable` is typed and called, and
where `auto` puts the key). Targets M4. Builds on 0001 (the engine does no I/O), which was
written so that this adapter would need no new decisions, only new I/O.

## The problem

The policy (deadline, idempotency keys, throttling, budget, breaker) is client-independent and
lives in `requests_resilient.core`. Only `requests` can use it. `httpx` is the other major
client (about half of `requests`' downloads in August 2026), and the only one of the two with
async; its own `HTTPTransport(retries=N)` retries only `ConnectError` and `ConnectTimeout`, and
its documentation points users to a general-purpose library for anything else.

## Facts the design rests on (read in httpx 0.29.0's source, 2026-12-11)

- A transport implements `handle_request(request) -> Response` (`BaseTransport`) or
  `async handle_async_request(request) -> Response` (`AsyncBaseTransport`), plus `close` /
  `aclose`. Wrapping another transport is the documented pattern for custom behaviour.
- The client puts the request's timeout into `request.extensions["timeout"]`, a dict with
  `connect`, `read`, `write` and `pool` (seconds or `None`); the transport below reads it.
- `Request.read()` / `aread()` reads the body into memory and replaces a non-replayable stream
  with a `ByteStream`. A request built from `content=bytes`, `data=` or `json=` already has a
  `ByteStream`.
- httpx depends on `anyio`, so `anyio.sleep` works under asyncio and trio alike.

## Decision 1: a transport, not a client subclass

`ResilientTransport(transport=None, retry_config=None, retry_on_post=False,
idempotency_key=None, idempotency_header="Idempotency-Key")` wraps any `BaseTransport`
(`httpx.HTTPTransport()` by default); `AsyncResilientTransport` wraps an `AsyncBaseTransport`.
Use:

```python
client = httpx.Client(transport=ResilientTransport(retry_config=RetryConfig(deadline=10.0)))
```

A transport composes with everything a client does (base URLs, auth, mounts per host, event
hooks, HTTP/2) without our code knowing about it, and the same class serves `Client` and,
in its async form, `AsyncClient`. A `Client` subclass would have to re-implement or forward
each of those.

## Decision 2: what an attempt is, in httpx terms

- **Outcomes**: a response is described as for `requests` (status, `Retry-After`,
  `RateLimit`, `retry_config.is_retryable`, which receives the `httpx.Response`).
  `httpx.TimeoutException` is `ErrorKind.TIMEOUT`; `httpx.NetworkError` and
  `httpx.RemoteProtocolError` are `ErrorKind.CONNECTION`. Anything else propagates.
- **`is_retryable` receives the client's own response.** Its annotation stays
  `Callable[[requests.Response], bool]`: widening it to a protocol would make every user's
  callback typed `(r: requests.Response) -> bool` fail type checking (parameters are
  contravariant). The httpx adapter calls it through a cast, and the documentation says the
  callback gets an `httpx.Response` there; the default reads only `status_code`, which both have.
- **`idempotency_key="auto"`** sets the key on the request's headers before the first attempt,
  so `response.request` shows the key that was sent.
- **Per-attempt timeout**: each attempt gets a copy of the request's extensions whose four
  timeouts are each `min(value, remaining)` (`None` becomes `remaining`), as 0002 decided for
  `requests`.
- **Replaying the body**: a request is retried only if its body can be sent again: its stream is
  a `ByteStream`, or it has no body. A streaming upload (a generator, a file object in a
  multipart form) is sent once, as if the method were not repeatable, rather than read into
  memory behind the caller's back. The documentation says how to make an upload retryable
  (pass `content=bytes`).
- **Releasing a response retried after**: `response.read()` then `response.close()` (async:
  `aread`, `aclose`), the lesson of 0.5.1: a streamed response holds its connection until read
  or closed.
- **Waits**: `time.sleep` in the sync transport, `anyio.sleep` in the async one.
- **Budget and breaker** are per destination and per transport instance, as they are per
  session for `requests`. Their locks are `threading.Lock`, held only for counter updates and
  never across an `await`, so they are safe to use from async code.

## Decision 3: what the caller gets, in httpx's terms

The `requests` adapter raises `MaxRetriesExceededError` when no attempt produced a response.
An httpx transport should not change the exceptions an httpx user already catches, so:

- When attempts were made and none produced a response, the transport **re-raises the last
  httpx exception** (an `httpx.ConnectError`, a `httpx.ReadTimeout`), whatever stopped the
  retries (attempts, deadline, budget). Code written for httpx keeps working.
- When **no attempt was made** because the circuit breaker refused, there is no httpx exception
  to re-raise, so the transport raises `CircuitOpenError`, documented as the one exception of
  ours an httpx user can see.
- When a response exists, it is returned, as everywhere else.

## Decision 4: packaging

`httpx` becomes an optional extra, `pip install requests_resilient[httpx]`. The adapters live in
`requests_resilient.httpx`, which imports `httpx`; `import requests_resilient` does not, so
users of `requests` alone pay nothing. (Making `requests` itself optional is the other half of
the 2026-08-12 decision on the name, and a separate change.)

## Tests that decide it is done (the M4 exit)

- **One table, three adapters.** The decision table of `scripts/decision_table.py` is computed
  through the `requests` session, the sync transport and the async transport, and the three
  must agree row for row (what was sent, the waits, what the caller got; exception rows compare
  by kind). This is the "identical decisions, three clients" criterion of the plan, made a test.
- Adapter specifics: timeouts capped per attempt in `extensions`; a `ByteStream` body replayed
  and a generator body sent once; a retried-after streamed response read and closed (a pool of
  one connection, as in 0.5.1's test); the last httpx exception re-raised; `CircuitOpenError`
  when nothing was sent; asyncio and trio both run the async transport.
- `import requests_resilient` works without httpx installed (a test in a fresh interpreter, as
  for the core's isolation).

## Not in this document

Making `requests` optional; the `RetryOn` and pluggable-jitter API ideas in `API.md`.
