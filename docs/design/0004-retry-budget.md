# 0004: A retry budget, so that retries cannot multiply an outage

Status: accepted, 2026-12-11 (after a second reading: policy and state split, idle states dropped,
shadow logging in the session). Targets M3 (0.5.0). Builds on 0001 (the engine does no I/O),
0002 (one deadline) and 0003 (throttling told apart from failure). The circuit breaker, which
shares the sliding window defined here, is design 0005.

## The problem

Every retry policy in this library is per request: three attempts, a deadline, a wait. Each is
reasonable alone. Together, across many requests, they are not: when a server is down, every
request makes all its attempts, so a client sends three times its normal load to the server at
the moment it can least take it. Across services that each retry, the factor multiplies (the
Google SRE book's example: three layers retrying four times each give 64 attempts at the
bottom). A per-request limit cannot see this; only a limit shared across requests can.

## What others do (checked 2026-08-12 and 2026-12-11)

- **Google SRE book, "Handling overload"**: each client tracks the ratio of retries to
  requests and stops retrying above about 10%, in addition to a per-request cap of 3.
- **Finagle** (Twitter's RPC library): a `RetryBudget` "backed by a leaky token bucket" whose
  default "allows for about 20% of the total requests to be immediately (no backoff) retried
  on top of 10 retries per second". The fixed part is there "to accommodate clients that have
  just started issuing requests or clients that have a low rate of requests per second".
  Tokens have a time to live.
- **AWS SDKs, 2026 retry behaviour**: a quota of 500 tokens; a retry costs 14 tokens (5 for
  throttling); a success refunds what its retry cost, or 1 token without a retry.
- **gRPC retry throttling**: a token bucket that each failure drains and each success refills
  by a fraction; retries stop when it is below half.

## Decision 1: Finagle's shape, over a sliding time window

A budget per destination: **retries may add up to `ratio` of the requests made in the last
`window` seconds, plus `reserve_per_second` retries per second.**

    allowed retries in the window = reserve_per_second * window + ratio * requests in the window

A retry is permitted while the retries already made in the window are fewer than that.
Defaults: `ratio=0.2`, `reserve_per_second=10`, `window=10` seconds (Finagle's defaults).

Why this shape rather than the others:

- **The reserve is what makes it safe to turn on.** Most users of this library make a few
  requests a minute. A pure ratio (the SRE rule) would refuse their first retry: one request,
  zero retries allowed. With a reserve of 10 per second, a client below that rate never meets
  the budget at all; only a client sending many requests into a failing server does.
- **A window, not an unbounded bucket**, so that an hour of healthy traffic does not bank
  thousands of retries to spend on the next outage (AWS caps its bucket at 500 for the same
  reason).
- **Counts, not tokens with costs.** AWS charges a throttled retry less than a failed one. I
  do not, yet: the budget's job is to bound the load a client adds, and a retry after a 429 is
  load too. The split from 0003 makes a cost per kind a one-line change later, if evidence asks
  for it.

What it guarantees, stated so a test can check it: within any `window` whole seconds (the
buckets are one second), attempts sent are
at most `(1 + ratio) * requests + reserve_per_second * window`. In a total outage with a high
request rate, the client's load on the server is at most 1.2 times its request rate, where
today it is up to `max_retries` times.

## Decision 2: one `SlidingWindow` primitive, which the breaker will reuse

`SlidingWindow(seconds, clock)`: a ring of one-second buckets, each holding counters; adding to
the current bucket and reading the sum over the window are O(1) (subtract on evict, the
resilience4j design). The budget counts `requests` and `retries`; the breaker (0005) will count
`calls`, `failures` and `slow`. It lives in `core.py`: standard library, no I/O, the clock
injected as everywhere else.

## Decision 3: where the budget sits

- **The engine consults it, the session owns it.** `RetryEngine(..., budget=None)`. `begin()`
  records a request. Before returning a `Sleep`, `observe()` calls `budget.try_spend()`, which
  checks and records the retry in one locked step; if it refuses, the engine stops with a new
  `Reason.BUDGET`. Checking first and recording later (when the retry is made) would let many
  threads pass the check before any recorded, and break the guarantee above. A retry spent and
  then not made (the deadline stopped it after the wait) stays counted: an overcount, which
  errs on the safe side. The engine still does no I/O; the budget is a counter with a clock.
- **Policy and state are separate objects.** `RetryBudget` is a frozen policy (ratio, reserve,
  window, mode) and lives in `RetryConfig`, which several sessions may share. The counters
  (`BudgetState`, one `SlidingWindow` each) are created from it by the session. Putting the
  counters in the config would make two sessions that share a config share a budget by
  accident.
- **One budget per destination**, `(scheme, host, port)`, held by the `ResilientSession`. One
  failing host must not spend the retries of a healthy one. Module-level functions use the
  default session, so they share its budgets. A destination idle for longer than the window
  holds nothing worth keeping, so its state is dropped the next time the session looks a state
  up; a crawler touching thousands of hosts keeps only the recent ones.
- **Thread safety.** A `requests.Session` is often shared across threads, so the window takes a
  lock (`threading.Lock`, standard library). The lock covers counter updates only, never I/O.
- **What the caller gets on `BUDGET`** is what it gets on `ATTEMPTS`: the last response if there
  was one, otherwise `RetryBudgetExhaustedError`, a subclass of `MaxRetriesExceededError`.

## Decision 4: off by default until 1.0, with a shadow mode

The plan (`PLAN` M3) says "on by default", and it should be. But the versioning rule kept in
0003 applies here too: turning the budget on by default changes what an existing caller gets
during an outage. So:

- `RetryConfig(retry_budget=None)` by default: no budget, today's behaviour.
- `RetryConfig(retry_budget=RetryBudget())`: enforced, with the defaults above.
- `RetryBudget(mode="shadow")`: counts and decides, enforces nothing, and logs at WARNING once
  per window when it would have refused a retry. The way to try a budget on production
  traffic before trusting it (resilience4j's metrics-only mode). The state counts the refusals
  it did not enforce; the session, not the engine, writes the log line (the engine does no I/O).
  A refusal not enforced records no retry: shadow mode counts what an enforced budget would have
  done, so that its log says the truth about the enforced setting.
- The default becomes an enforced budget in 1.0, listed with the other held-back defaults.

## What changes for a user who changes nothing

Nothing.

## Tests that decide it is done

- `SlidingWindow`: counts within the window, eviction at the edge, a clock that jumps past the
  whole window, O(1) per operation (no per-event storage), thread safety under a pool.
- Budget arithmetic: the reserve alone permits `reserve_per_second * window` retries with no
  requests; the ratio adds `ratio` per request; old entries expire.
- Engine: `BUDGET` stops a retry, and only a retry (never a first attempt); `observe()` spends
  the retry atomically (a threaded test: never more retries than allowed); shadow mode never
  stops anything.
- **The simulation the milestone exists for**: many requests against a server that is down,
  with and without a budget: attempts per request near `max_retries` without, at most
  `1 + ratio` (plus the reserve term) with; and against a healthy server, identical behaviour.
- Session: budgets are per destination; a refusal returns the last response or raises
  `RetryBudgetExhaustedError`; the characterization suite passes unchanged.

## Not in this document

The circuit breaker (0005); costs per kind of retry; hedging.
