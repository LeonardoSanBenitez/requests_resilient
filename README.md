# Requests Resilient

Wrapper around the `requests` python library to make it resilient to network failures.

Drop-in for the `requests` top-level API: swap the import and requests retry themselves on
transient failures, with exponential backoff, jitter, and respect for a server's `Retry-After`.

# Getting started

## Synchronous requests

```python
import requests_resilient

r = requests_resilient.get('https://google.com')
print(r.status_code)  # int, 200
print(r.text)  # str
```

For connection pooling, shared headers or auth, create a session instead of using the
module-level functions:

```python
from requests_resilient import ResilientSession, RetryConfig

session = ResilientSession(retry_config=RetryConfig(max_retries=5, backoff_base=0.5))
r = session.get('https://api.example.com/v1/items')
```

## What gets retried

By default: 5xx responses, 429 Too Many Requests, and connection/timeout errors — and only on
idempotent methods (GET, HEAD, OPTIONS, PUT, DELETE). POST and PATCH are left alone unless the
request carries an idempotency key (below), because retrying a request the server already ran
can duplicate a side effect: a second charge, a second order.

[`docs/decision-table.md`](docs/decision-table.md) lists, case by case, what the server sends,
how long the client waits, and what your code gets back. It is generated from the library
itself, and a test fails if it falls out of date.

## Retrying POST safely: idempotency keys

A server that supports idempotency keys (Stripe does; the `Idempotency-Key` header is an IETF
draft) runs a given key once and answers a repeat with the first result. A request carrying such
a key is retried whatever its method, and the same key is sent on every attempt:

```python
session = ResilientSession()
session.post(url, json=order, headers={'Idempotency-Key': order_id})
```

The header is found on the request or on the session, in any letter case. If your server uses
another name, pass `idempotency_header='X-Request-Id'`.

To have a key generated for you, pass `idempotency_key='auto'`: a POST, PATCH or other
non-idempotent request without a key gets a new UUID4 key, kept across its retries. Use it only
against servers that implement keys. Elsewhere the header is ignored, and a retried POST can run
twice; that is why it is not the default.

`retry_on_post=True` still retries POST and PATCH without a key. It is the unsafe option, kept
for compatibility.

## A deadline for the whole request

`max_retries` bounds the number of attempts, not the time they take. `deadline` bounds the time,
attempts and waits together:

```python
session = ResilientSession(retry_config=RetryConfig(max_retries=10, deadline=5.0))
r = session.get(url, timeout=2.0)
```

Each attempt's timeout is what is left of the deadline, or yours if that is smaller (each part of
a `(connect, read)` pair separately). No wait starts that would end past the deadline, and a retry
is not made with less than `min_attempt_seconds` (default 0.05s) left. When the deadline stops the
request, you get the last response if there was one, as when the attempts run out; otherwise
`DeadlineExceededError`, a subclass of `MaxRetriesExceededError`.

One limit to know: `requests` has no total timeout for a single attempt. Its `timeout` limits
connecting and each wait for bytes, so a server sending a body very slowly can keep one attempt
running past the deadline. No retry starts after it.

## Rate limits: `Retry-After`

When a retryable response carries a `Retry-After` header, that value is used as the wait instead
of the computed backoff. Both wire formats from RFC 9110 are understood — `Retry-After: 120` and
`Retry-After: Wed, 21 Oct 2026 07:28:00 GMT` — and a malformed value falls back to the normal
backoff rather than raising.

The server's value is honoured exactly: no jitter, and not added to the exponential backoff.
It named a time, and retrying earlier than it asked is how a client earns a hard ban.

```python
from requests_resilient import ResilientSession, RetryConfig

# Wait up to 5 minutes when a server asks us to; beyond that, hand the response back.
session = ResilientSession(retry_config=RetryConfig(retry_after_max=300.0))

# Or ignore the header entirely and always use the configured backoff.
session = ResilientSession(retry_config=RetryConfig(respect_retry_after=False))
```

If a server asks for **longer** than `retry_after_max` (default 120s), the response is returned to
you rather than blocking the call. Sleeping less than the server asked practically guarantees
another 429, and silently blocking a library call for an hour is worse than letting you decide:
the response still carries the header, so you can queue the work, fail the job, or wait.

The parser is exported if you want it on its own:

```python
from requests_resilient import parse_retry_after

parse_retry_after('120')                              # 120.0
parse_retry_after('Wed, 21 Oct 2026 07:28:00 GMT')    # seconds from now, never negative
parse_retry_after('soon')                             # None -> no usable hint
```

## Rate limits: the `RateLimit` field, and throttling apart from failure

Some servers describe their quota with the IETF `RateLimit` field (an Internet-Draft, not yet
an RFC). With `RetryConfig(respect_ratelimit=True)` (off by default until 1.0, so that
upgrading changes no waits), when a retryable response has no usable `Retry-After` but says a
quota is spent,
`RateLimit: "default";a=0;w=30`, the next attempt waits that window, 30 seconds, under the same
rules as `Retry-After`: no jitter, and above `retry_after_max` the response is returned to you.
`Retry-After` wins when both are present. The older drafts' `r` and `t` parameters are read too,
and a malformed field is ignored.

A throttled response (429, or a spent quota) and a failed one (5xx, a broken connection) are
told apart. A rate limit usually needs a longer wait than a failure, so throttling can have its
own base:

```python
# Failures retry fast; rate limits start at one second.
RetryConfig(backoff_base=0.05, throttle_backoff_base=1.0)
```

Vendor fields such as `X-RateLimit-Reset` are not read: their meanings differ by vendor (an
epoch time at one, a duration at another), and a wrong guess is a very long wait or none.

## A retry budget: retries that cannot multiply an outage

Each request retrying three times is reasonable. Every request retrying three times while a
server is down triples the load on it at the worst moment. A retry budget limits retries across
requests:

```python
from requests_resilient import ResilientSession, RetryBudget, RetryConfig

session = ResilientSession(retry_config=RetryConfig(retry_budget=RetryBudget()))
```

Per destination (scheme, host and port), retries may add up to `ratio` (20%) of the requests
of the last `window` (10) seconds, plus `reserve_per_second` (10) retries a second, so a client
that makes few requests can always retry. Within any 10 whole seconds (budgets count in
one-second steps), attempts are at most
`1.2 * requests + 100`. A refused retry returns the last response, or raises
`RetryBudgetExhaustedError` (a `MaxRetriesExceededError`) if there was none.

To see what a budget would do before enforcing it, use `RetryBudget(mode="shadow")`: nothing
is refused, and a warning is logged, at most once per window for each destination, when a
retry would have been. The budget is off by default until 1.0, so that upgrading changes
nothing.

## A circuit breaker: stop sending to a host that keeps failing

The retry budget limits retries; it does not stop a client from sending every new request to
a host that failed the last hundred. A circuit breaker does:

```python
from requests_resilient import CircuitBreaker, CircuitOpenError, ResilientSession, RetryConfig

session = ResilientSession(retry_config=RetryConfig(circuit_breaker=CircuitBreaker()))
try:
    r = session.get('https://api.example.com/v1/items')
except CircuitOpenError:
    ...  # the host is known to be failing; nothing was sent
```

Per destination, once at least 20 attempts in the last 60 seconds were made and half of them
failed, the breaker opens: requests fail at once with `CircuitOpenError` (a
`MaxRetriesExceededError`) for 30 seconds. Then 3 probe requests go through; one failure
reopens it, three successes close it. Connection errors, timeouts and 5xx are failures; 429 and
a spent `RateLimit` quota count neither way (the host is up and asking you to slow down); 4xx
is a success. Every number is a parameter, and `slow_call_after=10.0` makes slow responses count
as failures too. Each state change is logged at WARNING.

As with the budget, `CircuitBreaker(mode="shadow")` refuses nothing and logs what it would do,
and the breaker is off by default until 1.0.

## Why did that request take nine seconds?

Give `RetryConfig` hooks, and every attempt and every request reports itself:

```python
import logging
from requests_resilient import LoggingHook, ResilientSession, RetryConfig

logging.basicConfig(level=logging.INFO)
session = ResilientSession(retry_config=RetryConfig(hooks=(LoggingHook(),)))
```

```text
attempt request=3f2a9c1e n=1 GET https://api.example.com:443 status=503 duration=0.500s decision=retry_after wait=2.000s
attempt request=3f2a9c1e n=2 GET https://api.example.com:443 error=connection duration=1.000s decision=backoff wait=2.000s
attempt request=3f2a9c1e n=3 GET https://api.example.com:443 status=200 duration=0.300s decision=accepted
request request=3f2a9c1e GET https://api.example.com:443 attempts=3 duration=5.800s reason=accepted status=200
```

A hook is any callable taking one event: `AttemptEvent` (duration, status or error, the
decision and the wait) or `RequestEvent` (attempts, total duration, the reason it stopped).
The attempts' durations and waits add up to the request's duration, so the events alone
explain where the time went. Field names follow OpenTelemetry's HTTP conventions
(`server_address`, `status_code`, `resend_count`). Hooks run synchronously on the request's
thread; a hook that raises is reported once and never breaks the request.

## httpx, sync and async

The same policy drives httpx through a transport (`pip install requests_resilient[httpx]`):

```python
import httpx
from requests_resilient import RetryConfig
from requests_resilient.httpx import AsyncResilientTransport, ResilientTransport

client = httpx.Client(transport=ResilientTransport(retry_config=RetryConfig(deadline=10.0)))
async_client = httpx.AsyncClient(transport=AsyncResilientTransport())
```

Everything above applies, with three httpx-specific points. When no attempt produced a
response, the last httpx exception (`httpx.ConnectError`, `httpx.ReadTimeout`, ...) is raised
again, so code written for httpx keeps working; the one exception of ours you can see is
`CircuitOpenError`, when the breaker refused before anything was sent. A request whose body is
a stream (a generator, a file in a multipart form) is sent once: pass `content=bytes` to make
an upload retryable. And `RetryConfig.is_retryable` receives the `httpx.Response`. The async
transport waits with `anyio`, so it works under asyncio and trio.

## Asynchronous requests with `requests`

**Removed in v0.3.0.** There is no `async_get`. For async HTTP with retry, use
`AsyncResilientTransport` with httpx (above), or run the synchronous call in a thread so it does
not block the event loop:

```python
import asyncio
import requests_resilient

r = await asyncio.to_thread(requests_resilient.get, 'https://google.com')
```
