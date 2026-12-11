# 0002: One deadline, and idempotency keys as the way to retry unsafe methods

Status: accepted, 2026-12-11 (proposed 2026-12-07, revised after a second reading; the revisions
are listed at the end). Targets the M2 release. Builds on 0001 (the engine does no I/O).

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
- **The timeout is computed when the attempt starts, not when the wait is chosen.** Today
  `observe()` returns `Sleep` and the adapter attempts straight after sleeping, so there is no
  `Proceed` to carry a timeout and nobody notices a sleep that overran. The loop gains one call:
  after a `Sleep`, the adapter calls `engine.resume()`, which reads the clock and returns
  `Proceed(timeout=...)`, or `Stop(DEADLINE)` if the budget is gone. `begin()` returns
  `Proceed(timeout=deadline)`. The loop in 0001 becomes:

  ```python
  decision = engine.begin()
  while not isinstance(decision, Stop):
      if isinstance(decision, Sleep):
          sleep(decision.seconds)
          decision = engine.resume()
          continue
      outcome = attempt(timeout=decision.timeout)
      decision = engine.observe(outcome)
  ```
- **What the deadline bounds, with `requests`.** `requests` has no total timeout: its `timeout`
  is a connect timeout and a limit on each wait for bytes, so a server that trickles a body can
  keep one attempt alive past any number. The deadline therefore bounds when attempts start,
  every wait between them, and each attempt's connect and per-read timeouts; it does not cut off
  a slow body. The documentation says so. When an attempt returns after the deadline, the engine
  stops with `DEADLINE` instead of retrying.
- **Merging with the caller's timeout.** `requests` accepts `None`, a number, or a
  `(connect, read)` pair. With a deadline, each part becomes `min(part, remaining)`, and a part
  that is `None` (no limit) becomes `remaining`. Without a deadline the caller's value is passed
  through untouched.
- **Attempts and deadline are both caps**; whichever is reached first stops the request, and the
  reason says which (`ATTEMPTS` or `DEADLINE`). When a long `Retry-After` exceeds both
  `retry_after_max` and the deadline, the reason is `RETRY_AFTER_TOO_LONG`, the check that
  existed first.
- **What the caller gets back on `DEADLINE` is what it gets on `ATTEMPTS`**: the last response if
  any attempt produced one (the caller checks the status, as today), otherwise
  `DeadlineExceededError`, a subclass of `MaxRetriesExceededError`, so code that catches the
  existing error keeps working. Raising while holding a 503 would make the deadline the one cap
  that hides the server's answer.
- **A floor.** An attempt with a few milliseconds left mostly measures the timeout. The engine
  does not start a retry (stops with `DEADLINE`) when less than `min_attempt_seconds` (default
  0.05) would remain after the wait. The value is a guess, documented as one. The first attempt
  always runs, with the whole deadline: there is nothing yet to hand back instead.
- **A wait that does not fit is not shortened.** If the backoff would end inside the floor, the
  engine stops rather than sleeping less. The backoff is the client's own spacing; squeezing it
  to fit one more attempt turns a deadline into a burst of retries at its end.
- **Configuration.** `RetryConfig.deadline` and `RetryConfig.min_attempt_seconds`, validated:
  `deadline` is `None` or positive, `min_attempt_seconds` is non-negative.

## Decision 2: an idempotency key is what makes POST and PATCH retryable

Today POST and PATCH are retried only with `retry_on_post=True`, which retries them blindly: a
POST that reached the server but whose response was lost gets executed twice. The safe pattern
(Stripe, and the IETF `Idempotency-Key` header draft) is that the client sends a unique key and
the server executes a given key once.

- **The engine is told, not guessing.** `RetryEngine(..., has_idempotency_key: bool)`. A method
  is repeatable when it is idempotent by HTTP semantics, or when the request carries a key, or
  (legacy) when the caller opted in with `retry_on_post`.
- **The adapter looks for the key**: the `Idempotency-Key` header on the request (the header name
  configurable as `idempotency_header`), in the request's own headers or the session's, compared
  without regard to case, as HTTP header names are. The same key is sent on every attempt; the
  adapter never regenerates it, because a new key per attempt would defeat the purpose. A header
  set on the session is the same for every request, which is the caller's mistake to make; the
  library does not second-guess it.
- **Where the options live.** `idempotency_key` and `idempotency_header` are arguments of
  `ResilientSession` and of `configure()`, next to `retry_on_post`, because they are about which
  requests may repeat, not about timing. `RetryConfig` stays the timing policy.
- **`auto` keys only methods that are not idempotent already.** GET, HEAD, OPTIONS, PUT and
  DELETE are retried without a key, so a key on them would only be noise to the server.
- **A header set to `None` on the request removes the session's key**, as it removes any session
  header in `requests`; `auto` respects that and adds none. An empty value is not a key.
- **The caller's headers are not mutated.** With `auto`, the adapter copies the request's headers
  before adding the key.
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
- The characterization suite passes unchanged; hypothesis laws extended, on a fake clock where
  each attempt takes any time up to its timeout: every `Sleep` ends at least
  `min_attempt_seconds` before the deadline, every `Proceed.timeout` is at most what remains,
  and the clock never passes the deadline. (The 2026-12-07 draft said "the total of all sleeps
  plus attempt timeouts never exceeds the deadline"; that is false by construction, since each
  timeout is the whole remainder.)

## Not in this document

`RateLimit-*` response headers and distinguishing 429 from 503 (the rest of M2) get their own
design, because they change how a wait is chosen, not whether a request may be retried.

## Revisions after the second reading (2026-12-11)

- Added `engine.resume()`: the draft gave `Proceed` a timeout but `observe()` never returns
  `Proceed`, so after the first attempt there was nowhere to put it.
- Stated what a deadline bounds with `requests` (no total timeout per attempt) and how it merges
  with a caller's `(connect, read)` timeout.
- `DEADLINE` returns the last response like `ATTEMPTS` does, instead of always raising.
- The floor applies to retries; the first attempt always runs. A wait that does not fit stops
  the request rather than being shortened.
- Corrected the hypothesis law, and placed the idempotency options on the session.
