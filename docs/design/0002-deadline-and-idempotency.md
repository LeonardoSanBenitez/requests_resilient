# 0002: One deadline, and idempotency keys as the way to retry unsafe methods

Status: proposed, 2026-12-07. Targets the M2 release. Builds on 0001 (the engine does no I/O).

## Decision 1: a total deadline, shrinking across attempts

`RetryConfig.deadline: float | None = None`: the most time, in seconds, that one logical
request may take, attempts and waits together. `None` keeps today's behaviour exactly.

- **The engine gets a clock.** `RetryEngine(..., clock=time.monotonic)`: a callable returning
  seconds, injected so tests pass a fake one. The engine reads it at `begin()` and at every
  `observe()`; it still never sleeps.
- **No wait past the deadline.** If the wait it would ask for (backoff or `Retry-After`) does
  not leave time for another attempt, the engine stops with a new reason, `Reason.DEADLINE`,
  instead of sleeping. Sleeping until the deadline and then failing would only make the caller
  wait longer for the same failure.
- **Per-attempt timeouts come from what is left.** `Proceed` gains `timeout: float | None`, the
  remaining budget (or `None` with no deadline). The adapter passes it to the HTTP client, capped
  by any timeout the caller set on the request. This is the gRPC model: one budget, spent down.
- **Attempts and deadline are both caps**; whichever is reached first stops the request, and the
  reason says which (`ATTEMPTS` or `DEADLINE`).
- **The adapter raises** `DeadlineExceededError`, a subclass of `MaxRetriesExceededError`, so
  code that catches the existing error keeps working.
- **A floor.** An attempt with a few milliseconds left mostly measures the timeout. The engine
  stops (`DEADLINE`) when less than `min_attempt_seconds` (default 0.05) remains. The value is a
  guess, documented as one.

## Decision 2: an idempotency key is what makes POST and PATCH retryable

Today POST and PATCH are retried only with `retry_on_post=True`, which retries them blindly: a
POST that reached the server but whose response was lost gets executed twice. The safe pattern
(Stripe, and the IETF `Idempotency-Key` header draft) is that the client sends a unique key and
the server executes a given key once.

- **The engine is told, not guessing.** `RetryEngine(..., has_idempotency_key: bool)`. A method
  is repeatable when it is idempotent by HTTP semantics, or when the request carries a key, or
  (legacy) when the caller opted in with `retry_on_post`.
- **The adapter looks for the key**: the `Idempotency-Key` header on the request (the header name
  configurable as `idempotency_header`). The same key is sent on every attempt; the adapter never
  regenerates it, because a new key per attempt would defeat the purpose.
- **No automatic keys by default.** A key only makes a retry safe if the server honours it, and
  the client cannot know that. Generating keys silently would turn an honest refusal to retry
  POST into a retry that looks safe and is not. So the default stays: no key, no retry of POST.
  `idempotency_key="auto"` exists as an explicit opt-in that both generates a UUID4 key when the
  request has none and enables retrying; its documentation says it is safe only against servers
  that implement keys.
- **`retry_on_post` stays** for compatibility, documented as the unsafe option, with a pointer to
  keys. Removing it is a 1.0 question.

## What changes for a user who changes nothing

Nothing: `deadline=None`, no key, `retry_on_post=False` reproduce today's decisions, and the
characterization suite (`tests/test_session_behaviour.py`) must pass unchanged. `Proceed()`
still constructs without arguments.

## Tests that decide it is done

- Engine, with a fake clock: no `Sleep` whose end passes the deadline; `Proceed.timeout` equals
  the remaining budget; `DEADLINE` vs `ATTEMPTS` picks whichever cap is hit first; the floor.
- Engine: POST with a key is repeatable, without one it is not, `retry_on_post` still forces it.
- Adapter: the same key on every attempt (inspected on the wire with the test transport); `auto`
  adds exactly one key and keeps it; a caller's own key is never replaced.
- The characterization suite passes unchanged; hypothesis laws extended: the total of all
  `Sleep`s plus attempt timeouts never exceeds the deadline.

## Not in this document

`RateLimit-*` response headers and distinguishing 429 from 503 (the rest of M2) get their own
design, because they change how a wait is chosen, not whether a request may be retried.
