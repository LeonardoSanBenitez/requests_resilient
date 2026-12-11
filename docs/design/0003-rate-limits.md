# 0003: Rate limits: the `RateLimit` field, and throttling apart from failure

Status: accepted, 2026-12-11 (drafted and revised the same day after a second reading: the
throttled rule moved from the adapter into the engine; the parser reads every bare item type).
Targets the M2 release, after 0002. Builds on 0001 (the engine
does no I/O) and 0002 (one deadline).

## The problem

Two kinds of retryable response look alike to today's engine and are not alike:

- **Throttling** (429, or any response saying the client's quota is spent): the server is
  healthy and has said *this client* must slow down. Retrying soon is pointless; the useful
  question is when the quota comes back.
- **Failure** (500, 502, 503, 504, a reset connection): the server, or something in front of
  it, is unwell. Retrying soon may succeed; retrying many clients at once may make it worse.

Today both get the same exponential backoff, and a server that says when the quota returns,
other than with `Retry-After`, is not heard.

## What others do (checked 2026-12-11)

- **AWS SDKs, the retry behaviour of 2026**: errors are classified as transient, throttling or
  non-retryable. Throttling gets a base delay of 1000 ms where transient errors get 50 ms, and
  costs 5 tokens of the retry quota where a transient retry costs 14, because "transient errors
  like 500s and connection failures often indicate a service-wide problem" while "throttling
  errors signal that the service needs more time". Source: the AWS SDKs and Tools reference
  guide, "Retry behavior".
- **The IETF `RateLimit` fields** (draft-ietf-httpapi-ratelimit-headers-12, 2026-11-20, not yet
  an RFC). `RateLimit: "default";a=0;w=30` says the available quota under policy `default` is 0
  and the effective window is 30 seconds. The draft says: `Retry-After` takes precedence when
  both are present; malformed fields must be ignored; a client "SHOULD NOT exceed the available
  quota within the time expressed in the effective window"; a positive quota is no promise.
- **The draft is not stable.** Its syntax changed twice: draft 07 used
  `limit=100, remaining=50, reset=5`; drafts 08 to 11 used `"default";r=50;t=30`; draft 12
  renamed `r` to `a` (available) and `t` to `w` (window). Large public APIs use vendor fields
  instead, with meanings of their own: GitHub's `x-ratelimit-reset` is a time "in UTC epoch
  seconds"; OpenAI's `x-ratelimit-reset-requests` is a duration such as `1s` or `6m0s`.
- **GitHub's guidance to its clients** for secondary rate limits: honour `retry-after`; without
  it, wait until `x-ratelimit-reset` when the remaining count is 0; with neither, "wait at least
  one minute", then back off exponentially. Another vote for throttling having its own, longer,
  base wait.

## Decision 1: the engine knows a throttled response from a failed one

- **The engine decides, from what the adapter reports.** A response is throttled when its
  status is 429, or when its `RateLimit` field shows a spent quota (below). That is HTTP
  semantics, the same for every client, so it lives in the engine; the adapter only passes the
  raw `RateLimit` value in `Outcome.ratelimit`, as it passes `Retry-After`. (`retryable` stays
  the adapter's: it is the caller's callback on the client's own response object.)
- `RetryConfig.throttle_backoff_base: float | None = None`. `None` uses `backoff_base`, so
  nothing changes for a user who changes nothing. Setting it gives throttling its own base, the
  AWS split: for example `backoff_base=0.05, throttle_backoff_base=1.0`.
- The `Sleep` reason says which it was: `Reason.BACKOFF` stays for failures, a new
  `Reason.THROTTLED` for a throttled response waiting on the backoff.
- M3 uses the same flag: the retry budget can charge a throttled retry less than a failed one,
  and the circuit breaker counts failures only, since a 429 says nothing about a host's health.

## Decision 2: a spent `RateLimit` quota is a server hint, like `Retry-After`

- The engine parses `Outcome.ratelimit` with a small parser for the structured-field List
  syntax of RFC 9651, standard library only. It reads every bare item type (integers,
  decimals, strings, tokens, byte sequences, booleans), because draft 12's own examples carry
  a byte-sequence partition key (`pk=:R0VUH2FsaWNl:`), and a parser that rejected it would
  ignore valid fields. Several `RateLimit` lines arrive joined with ", " (`requests` does this),
  which is exactly how structured-field lists concatenate.
- Both item spellings are read: `a` or `r` for the available quota, `w` or `t` for the window,
  so that drafts 08 to 12 all work. Draft 07's dictionary form fails to parse as a List and is
  ignored, as any malformed value is.
- **The hint**: among the items whose available quota is 0 and which carry a window, the
  longest window. A spent item without a window (`w` is optional) still makes the response
  throttled, but names no wait. An item with quota left is not a hint (the draft: a positive quota is no
  promise, and a 429 with quota left means some other limit applied), so the backoff is used.
- **Precedence**: a usable `Retry-After` first (the draft requires it), then the `RateLimit`
  hint, then the backoff.
- **Caps**: the hint is a server-named wait, so the rules for `Retry-After` apply unchanged: no
  jitter, and above `retry_after_max` the response is handed back (`RETRY_AFTER_TOO_LONG`;
  the name stays, documented as covering both); then the deadline of 0002.
- `RetryConfig.respect_ratelimit: bool = False` until 1.0, then `True`. Hearing the window by
  default would change what an existing caller gets from a server that sends a spent
  `RateLimit` on a retryable response without `Retry-After` (today the backoff, then the window),
  and the published versioning rule says a minor release adds without changing what exists. The
  rule is kept even for an edge case: a promise with exceptions is not one. (An earlier version
  of this design chose `True`, arguing that a server's answer being heard is a fix; it is
  also a change, and the rule does not distinguish.) The flip is listed for 1.0.
- Vendor `X-RateLimit-*` fields are not read. Their meanings differ by vendor and a wrong guess
  is a wait of fifty years or zero seconds. Reading them belongs to a user hook, if anyone asks.

## What changes for a user who changes nothing

Nothing: `respect_ratelimit=False` and `throttle_backoff_base=None` reproduce today's waits.
The engine reports `Reason.THROTTLED` instead of `BACKOFF` for a 429, which changes no wait and
lives in the provisional `core` module. Every characterization test passes unchanged.

## Tests that decide it is done

- Parser: the examples of drafts 08 to 12 parse; malformed values (draft 07 form, bad
  integers, negative numbers, unterminated strings, a trailing comma) give no hint and never
  raise; a hypothesis law that any text never raises.
- Engine: precedence (Retry-After over RateLimit over backoff); the longest spent window wins;
  quota left means backoff; `retry_after_max` and the deadline cap the hint; `throttled` picks
  the throttle base and the `THROTTLED` reason; with `throttle_backoff_base=None` the waits are
  today's.
- Engine: 429 is throttled; a 503 with a spent quota is too; a 503 without one is not. Adapter:
  the `RateLimit` value
  reaches the engine from a real `requests.Response`.

## Not in this document

Pacing requests before they fail (reading a low quota on a 200 and slowing down): that is a
rate limiter shared across requests, M3 territory, not a per-request retry decision.
