# 0007: Events and hooks, so a slow request explains itself

Status: accepted, 2026-12-11 (re-read before implementing: unhandled exceptions end a request
without a request event, now stated). Targets M5. The OpenTelemetry and Prometheus sinks and the testing
toolkit build on the events defined here and get their own documents.

## The problem

A request through this library can take nine seconds for reasons that leave no trace the caller
can read: three attempts, two backoffs, a `Retry-After`, a deadline that stopped a fourth try.
Today the only record is a handful of DEBUG log lines with free-form text. The plan's exit
criterion for M5: someone can answer "why did this request take 9 seconds" from the emitted
events alone.

## Decision 1: two events, both plain frozen dataclasses

- **`AttemptEvent`**, after every attempt: the request's id (one per logical request, so attempts
  can be grouped), the attempt number, method, destination (`scheme`, `host`, `port`), how long
  the attempt took, what it produced (`status`, or `error` as an `ErrorKind`), and what the
  engine decided next: the `Reason`, and the wait in seconds when it is a wait.
- **`RequestEvent`**, once per logical request when it ends: id, method, destination, the number
  of attempts, the total duration (attempts and waits), the final `Reason`, and the final status
  or error kind. When a request is refused before any attempt (an open circuit), it is the only
  event. The engine emits it when it decides to stop, so a request that ends in an exception the
  library does not handle (an invalid URL, an interrupt) has its attempt events but no request
  event; a sink that counts requests should know that.

Breaker transitions are not a third event: they are already logged at WARNING (0005), and a
per-request stream is the wrong place for per-destination state. A later document can add a
destination-level stream if the sinks need it.

Field names follow OpenTelemetry's HTTP conventions where one exists (`method`,
`server_address`, `server_port`, `status_code`, `error_type`, `resend_count` on the request
event, the number of attempts after the first), so the OTel sink is a translation, not a
redesign.

## Decision 2: who emits them

- **The engine builds them.** It already knows every decision and owns the clock. It gains an
  optional `on_event` callable and calls it with each event; the call is the only new thing it
  does. The engine still does no I/O itself: what the hook does is the hook's business.
- **The adapters pass the hooks in** from `RetryConfig.hooks: tuple[Callable[[Event], None],
  ...] = ()`, and give the engine the request's method and destination. Both `requests` and the
  httpx transports get events with no further code, which is the point of having the engine
  build them.
- **A hook that raises does not break the request.** The exception is caught, logged at WARNING
  with the hook's name, and the request goes on: observability must never change behaviour.
- Hooks are synchronous and called on the request's own thread (or event loop). A hook that
  needs to do slow work should hand the event to a queue. The documentation says so.

## Decision 3: one sink in the box, `LoggingHook`

`LoggingHook(logger=None, level=logging.INFO)` writes one line per event in a fixed `key=value`
form (`attempt=2 status=503 decision=retry_after wait=7.0s ...`), parseable by people and log
pipelines alike. The existing DEBUG lines stay as they are; nothing is logged at INFO unless the
user installs the hook.

## What changes for a user who changes nothing

Nothing: `hooks=()` by default, and no event object is built when there are no hooks.

## Tests that decide it is done

- The nine-second question, as a test: a request with a `503 Retry-After: 2`, a connection error
  with backoff, then a 200, on a fake clock; from the events alone, the test reconstructs every
  attempt's duration and every wait, and their sum equals the request event's total duration.
- One `AttemptEvent` per attempt and one `RequestEvent` per request, for every row of the
  decision table, through all three adapters (the 0006 table test, extended).
- A refused request (open circuit) emits only a `RequestEvent` with zero attempts.
- A hook that raises: the request still succeeds, and a WARNING names the hook.
- No hooks: no event is constructed (checked by making event construction raise).
- `LoggingHook` output for a known sequence, exactly.
