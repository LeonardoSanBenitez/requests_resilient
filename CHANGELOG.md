# Changelog

All notable changes to this project are documented here.
This project follows [Semantic Versioning](https://semver.org/): patch releases fix behaviour,
minor releases add to the public API without changing what already exists, and major releases may
change it with a documented migration.

## Unreleased

### Added
- Events and hooks: `RetryConfig(hooks=(...))` takes callables that receive an `AttemptEvent`
  after every attempt (its duration, its status or error, what was decided next and the wait)
  and a `RequestEvent` when a request ends (attempts, total duration, the reason it stopped).
  Field names follow OpenTelemetry's HTTP conventions. `LoggingHook` writes one `key=value`
  line per event. A hook that raises is reported once and never breaks the request; with no
  hooks no event is built. Works for `requests` and both httpx transports. See
  `docs/design/0007-events-and-hooks.md`.

## 0.6.0 - 2026-12-11

### Added
- httpx support, sync and async: `requests_resilient.httpx.ResilientTransport` and
  `AsyncResilientTransport` wrap any httpx transport with the same `RetryConfig` policy
  (backoff, `Retry-After`, deadline, idempotency keys, throttling, retry budget, circuit
  breaker). Install with `pip install requests_resilient[httpx]`; `import requests_resilient`
  does not import httpx. httpx's own exceptions are raised again when no attempt produced a
  response; `CircuitOpenError` is raised when the breaker refused before anything was sent.
  A request whose body is a stream is sent once. Async waits use `anyio`, so asyncio and
  trio both work. See `docs/design/0006-httpx-adapter.md`.

## 0.5.1 - 2026-12-11

### Fixed
- With `stream=True`, a response that was retried after kept its connection out of the pool
  until garbage collection; with a blocking pool of one connection the retry then waited for
  ever. Before retrying, the session now reads that response's body (normally a short error
  page), which returns the connection to the pool and keeps the response whole in case it is
  the one handed back.

## 0.5.0 - 2026-12-11

### Added
- `RetryConfig(retry_budget=RetryBudget())`: a retry budget shared by all requests a session
  sends to one destination (scheme, host, port). Retries may add up to 20% of the requests of
  the last 10 seconds, plus 10 retries a second so that a client making few requests can
  always retry (Finagle's defaults; all three are parameters). In an outage this keeps the
  load a client adds near 1.2 times its request rate, where without a budget it is up to
  `max_retries` times. A refused retry returns the last response, or raises
  `RetryBudgetExhaustedError` (a `MaxRetriesExceededError`) if there was none.
  `RetryBudget(mode="shadow")` refuses nothing and logs, at most once per window and
  destination, what it would have refused. Off by default until 1.0.
  See `docs/design/0004-retry-budget.md`.
- `RetryConfig(circuit_breaker=CircuitBreaker())`: a circuit breaker per destination. When at
  least `minimum_calls` (20) attempts in the last `window` (60 s) were made and `failure_rate`
  (half) of them failed (connection errors, timeouts, 5xx; throttling counts neither way, 4xx
  is a success), it refuses requests for `open_for` (30 s), then lets `half_open_probes` (3)
  through: any failed probe reopens it, that many successes close it. Slow calls can count as
  failures (`slow_call_after`, off by default). A refused request raises `CircuitOpenError` (a
  `MaxRetriesExceededError`) without being sent, or returns the last response if a retry was
  refused. Transitions are logged at WARNING; `mode="shadow"` refuses nothing. Off by default
  until 1.0. See `docs/design/0005-circuit-breaker.md`.

## 0.4.0 - 2026-12-11

### Added
- `RetryConfig(deadline=...)`: the most time, in seconds, one request may take, attempts and
  waits together. Each attempt's timeout is what is left (or the `timeout` you pass, if smaller),
  no wait starts that would end past the deadline, and no retry starts with less than
  `RetryConfig.min_attempt_seconds` (default 0.05) left. When the deadline stops a request you
  get the last response, or `DeadlineExceededError` (a subclass of `MaxRetriesExceededError`) if
  no attempt produced one. The default, `None`, changes nothing.
- Idempotency keys: a request carrying an `Idempotency-Key` header (on the request or the
  session, any letter case) is retried whatever its method, with the same key on every attempt.
  `ResilientSession(idempotency_header=...)` changes the header name, and
  `ResilientSession(idempotency_key="auto")` gives POST, PATCH and other non-idempotent requests
  a UUID4 key when they have none. Both options are also arguments of `configure()`.
  See `docs/design/0002-deadline-and-idempotency.md`.
- `RetryConfig(throttle_backoff_base=...)`: a base wait for throttled responses (429, or a spent
  `RateLimit` quota) of their own, as rate limits usually need longer than failures. The
  default, `None`, uses `backoff_base` as before.
- `RetryConfig(respect_ratelimit=True)`: a retryable response whose IETF `RateLimit` field
  shows a spent quota, for example `RateLimit: "default";a=0;w=30`, and that has no usable
  `Retry-After`, waits the window the server named (30 seconds here) instead of the
  exponential backoff, with no jitter, capped by `retry_after_max` like `Retry-After`. Both
  the current draft's `a`/`w` and the older `r`/`t` parameters are read; a malformed field is
  ignored. Off by default, because turning it on changes waits for existing callers; the
  default becomes `True` in 1.0.
  See `docs/design/0003-rate-limits.md`.

### Fixed
- A very large retry attempt number (for example `RetryConfig.wait_for_attempt(1100)` with the
  default factor of 2) raised `OverflowError` instead of waiting `backoff_max`. The backoff now
  caps at `backoff_max` whatever the attempt number.

### Changed
- Internal: the retry decisions (retry or not, how long to wait, when to stop) moved out of
  `ResilientSession` into `requests_resilient.core`, an engine that performs no I/O and imports
  only the standard library. `ResilientSession` now drives it. This is groundwork for supporting
  other HTTP clients with the same policy; see `docs/design/0001-sans-io-core.md`.
  `requests_resilient.core` is provisional and may change before 1.0.

### Notes
- `docs/decision-table.md`: what happens for each kind of response, generated from the code
  by `scripts/decision_table.py` and checked by a test.
- Code that changes nothing behaves as in 0.3.2, and the existing public API is unchanged. A characterization suite
  (`tests/test_session_behaviour.py`) pins down the retry behaviour of 0.3.2 and passes unchanged.

## 0.3.2 - 2026-11-13

### Fixed
- Credentials in a URL's user-info part (`https://user:password@host/`) no longer appear in debug
  log records or in `MaxRetriesExceededError` messages; they are replaced by `***@`. The request
  itself is sent unchanged.

### Changed
- Packaging: the license is declared as the SPDX expression `MIT`, and the package metadata links
  the changelog and the issue tracker. Building from source now needs setuptools 77 or newer.
- Tested on Python 3.13 as well as 3.10 to 3.12.

### Notes
- The repository now has a contributing guide, a security policy with a threat model
  (`SECURITY.md`), a code of conduct, and a policy on AI tools (`docs/policies/ai.md`).
- No change to the public API.

## 0.3.1 — 2026-08-12

### Added
- `Retry-After` is now honoured on retryable responses (429, 503). Both RFC 9110 forms are
  understood: delay-seconds (`Retry-After: 120`) and HTTP-date
  (`Retry-After: Wed, 21 Oct 2026 07:28:00 GMT`). A malformed value falls back to the normal
  backoff instead of raising.
- `RetryConfig.respect_retry_after` (default `True`) and `RetryConfig.retry_after_max`
  (default 120 seconds). When a server asks for longer than the cap, the response is returned to
  the caller rather than blocking the call.
- `parse_retry_after()` is exported for use on its own.
- `RetryConfig.wait_before_retry(attempt, response)`, which combines the server's instruction with
  the configured backoff. `wait_for_attempt()` is unchanged and still available.

### Fixed
- The README — and therefore the PyPI landing page — documented `async_get`, which was removed in
  0.3.0. It now documents the supported alternatives, and what is retried by default.

### Notes
- The server's `Retry-After` value is used exactly: no jitter is applied and it is not added to
  the exponential backoff.
- No breaking changes. Existing configurations behave as before except that a `Retry-After`
  header, previously ignored, is now respected; set `respect_retry_after=False` for the old
  behaviour.

## 0.3.0

- Typed rewrite with `ResilientSession`, `RetryConfig`, exponential backoff with jitter, and
  retry-on-exception support.
- Async support (`async_get` and friends) was removed.
