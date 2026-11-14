# 0001: Retry decisions live in an engine that does no I/O

Status: accepted, 2026-11-14. Applies from the release after 0.3.2.

## Decision

Everything that decides what happens to a request (retry it or not, how long to wait, when to
stop) is in `requests_resilient.core`. That module never sleeps, never touches a socket, and
imports only the standard library. An adapter performs the I/O and reports to it.
`ResilientSession` is the first adapter.

## Why

- **One policy for several clients.** The plan is for the same retry policy to drive `requests`,
  `httpx` and `httpx` async. If the decisions were written inside each client's loop, they would
  be written three times and would drift. With the engine, an adapter is a short loop, and one
  test suite can be run against every adapter.
- **Fast, exact tests.** Engine tests pass in outcomes and check decisions. No network, no clock,
  no patching of `time.sleep`.
- **Explainable behaviour.** Each decision carries a `Reason` (`BACKOFF`, `RETRY_AFTER`,
  `ATTEMPTS`, `NON_IDEMPOTENT`, ...). Logging, metrics and tracing can report why a request
  took as long as it did, not only that it did.

This is the "sans-I/O" pattern used by `h11` and `h2`, applied to a retry policy instead of a
wire protocol.

## Shape

```python
engine = RetryEngine(config, method, retry_non_idempotent=False)
decision = engine.begin()                  # Proceed, or Stop when no attempt is allowed
while not isinstance(decision, Stop):
    if isinstance(decision, Sleep):
        time.sleep(decision.seconds)       # an async adapter would await instead
    outcome = ...                          # one attempt, described as an Outcome
    decision = engine.observe(outcome)     # Sleep or Stop
# decision.reason tells the adapter whether to return the response or raise
```

An `Outcome` is either a status code (with the caller's "is this retryable?" verdict and the raw
`Retry-After` value) or an `ErrorKind`. The verdict stays with the adapter because
`RetryConfig.is_retryable` receives the client's own response object, and the engine must not
know what that is.

## What did not change

Behaviour is the same as 0.3.2, including two details that may be revisited later and are now
pinned by tests so that any change is a deliberate one:

- When attempts run out and the last attempt raised, the last *response* received earlier is
  returned rather than an exception.
- `wait_for_attempt` computes `factor ** (attempt - 1)` before applying `backoff_max`, so an
  extremely large attempt number raises `OverflowError` instead of returning the cap.

## Consequences

- `requests_resilient.core` is importable but provisional until 1.0.
- New features (a total deadline, retry budgets, circuit breakers) are added to the engine first,
  and reach every adapter at once.
