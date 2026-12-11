# 0005: A circuit breaker per destination

Status: accepted, 2026-12-11 (after a second reading: probe slots became leases). Targets M3 (0.5.0), with the retry budget of 0004, whose
`SlidingWindow` it reuses. Builds on 0003 for what counts as a failure.

## The problem

The retry budget (0004) bounds the extra load retries add. It does nothing about first
attempts: a client keeps sending every new request to a host that has failed the last hundred,
and each caller waits for its own timeout to learn what the client already knew. A circuit
breaker remembers: after enough recent failures to one destination it stops sending to it for a
while (open), then lets a few trial requests through (half-open), and resumes (closed) if they
succeed.

## What resilience4j does (read 2026-08-12, notes in the project plan)

Closed, open and half-open states; a sliding window of recent calls; a failure-rate threshold
applied only after a minimum number of calls (so one failure out of one does not trip it);
slow calls counted like failures; calls that say nothing about health ignored; a fixed wait in
the open state; a fixed number of trial calls in half-open; a metrics-only mode that decides and
enforces nothing. Its defaults (failure rate 50%, minimum 100 calls, 60 s open) suit a server
calling a server at high volume.

## Decision 1: what a call is, and how it counts

- **A call is one attempt**, not one logical request: each attempt is evidence about the host.
- **Failure**: a connection error, a timeout, or a 5xx that is not throttling.
- **Ignored**: a throttled response (429, or a spent `RateLimit` quota, design 0003). The host
  is answering and asking this client to slow down; that says nothing about its health, and
  the retry budget and the server's hints already handle it.
- **Success**: any other response, 4xx included. A 404 is a healthy host saying no.
- **Slow**: an attempt that took at least `slow_call_after` seconds counts as slow, whatever its
  result. Off by default (`None`): a ten-second response is normal for some APIs and for any
  large download, and a breaker that trips on them would be worse than none.
- The user's `is_retryable` is not consulted: whether to retry a response and whether its host
  is healthy are different questions.

## Decision 2: states and transitions

- **Closed**: every call allowed. After each call, if the window holds at least
  `minimum_calls` calls and failures (or slow calls) are at least `failure_rate`
  (`slow_call_rate`) of them, the breaker opens.
- **Open** for `open_for` seconds: no call allowed. Then half-open.
- **Half-open**: up to `half_open_probes` calls allowed at once, the rest refused. Any probe
  that fails (or is slow, when slow calls count) reopens the breaker at once; when
  `half_open_probes` probes have succeeded, it closes. This is Polly's rule rather than
  resilience4j's (which waits for all probes and compares their failure rate): a host that just
  failed a probe has not recovered, and one rule is easier to reason about than a rate over
  three calls. An ignored probe (throttled) frees its slot and counts neither way. Closing
  starts a fresh window, so old failures cannot trip it again at once.
- **Probe slots are leases.** A probe whose outcome never comes back (the attempt raised an
  exception the session does not catch, such as an invalid URL, or its thread died) would hold
  its slot for ever, and a breaker whose slots are all held refuses everything for ever. So a
  slot expires `open_for` seconds after it was granted, and an expired probe counts as neither
  success nor failure.
- Counting uses the `SlidingWindow` of 0004 with fields `calls`, `failures`, `slow`.
- One lock per destination guards state and counters; no I/O under it.

Defaults, for a client library rather than a mesh: `window=60` seconds, `minimum_calls=20`,
`failure_rate=0.5`, `slow_call_after=None`, `slow_call_rate=1.0`, `open_for=30` seconds,
`half_open_probes=3`. Each is a parameter of a frozen `CircuitBreaker` policy in `RetryConfig`;
the counters (`BreakerState`) are per destination in the session, as for the budget.

## Decision 3: what the caller sees

- **A first attempt can be refused.** That is the point of a breaker, and the difference from
  the budget, which never refuses a first attempt. `begin()` and `resume()` ask the breaker; if
  it refuses, the engine stops with `Reason.CIRCUIT_OPEN`.
- **The caller gets** the last response if an earlier attempt produced one (as for `ATTEMPTS`,
  `DEADLINE` and `BUDGET`), otherwise `CircuitOpenError`, a subclass of
  `MaxRetriesExceededError`, so code that already handles "the request failed" handles it. Its
  message names the destination and when the breaker will next let a probe through.
- **No waiting for the circuit.** A refused request fails at once; it does not sleep until the
  breaker half-opens, even inside a deadline. Failing fast is the purpose.

## Decision 4: off by default until 1.0, with a shadow mode

As for the budget: `RetryConfig(circuit_breaker=None)` by default (a breaker on by default
would refuse requests that 0.4.0 sends); `CircuitBreaker(mode="shadow")` runs the state machine,
refuses nothing, and logs each transition it would have made (opened, half-opened, closed) at
WARNING. The default becomes an enforced breaker in 1.0.

## Not decided here

- **Sharing across sessions.** Breakers live in the session; code that wants one breaker per
  host for the whole process shares one session (sessions are commonly shared across threads
  already). A process-wide registry is a later addition if anyone asks.
- Hedging, bulkheads, rate limiting.

## Tests that decide it is done

- The state machine as a state machine: a hypothesis test over random sequences of outcomes and
  clock steps, checked against a small reference model written separately in the test; plus
  examples for every transition.
- `minimum_calls`: never opens below it, whatever the failures.
- Classification: 429 and a spent quota are ignored, 404 is a success, 5xx and connection errors
  fail, slow calls count only when enabled.
- Half-open: at most `half_open_probes` concurrent probes (a threaded test), a lease that
  expires frees its slot, close on success,
  reopen on failure.
- Session: a refused first attempt raises `CircuitOpenError` without touching the network; one
  destination's open breaker does not affect another; shadow mode logs transitions and refuses
  nothing; the characterization suite passes unchanged.
- An outage simulation: a host down for 60 s then back. Without a breaker every request in the
  outage reaches the host; with one, after `minimum_calls`, only probes do, and traffic resumes
  within `open_for` of recovery.
