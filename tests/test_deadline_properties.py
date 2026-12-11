"""Property-based laws for the deadline (design 0002), on a simulated clock.

The simulation drives the engine as an adapter does. Each attempt takes any time up to the
timeout the engine gave it, and each sleep takes exactly what was asked. Under those
conditions the engine promises:

* D1: no ``Sleep`` ends less than ``min_attempt_seconds`` before the deadline;
* D2: no attempt is given a timeout longer than what is left, and every retry gets at least
  ``min_attempt_seconds``;
* D3: so the clock never passes the deadline;
* D4: and attempts never exceed ``max_retries``.
"""

from __future__ import annotations

from dataclasses import dataclass

from hypothesis import given, settings
from hypothesis import strategies as st

from requests_resilient.core import ErrorKind, Outcome, Proceed, RetryEngine, Sleep, Stop
from requests_resilient.retry import RetryConfig

EPS = 1e-9


@dataclass
class Attempt:
    error: bool
    retryable: bool
    retry_after: int | None
    share: float  # the fraction of its timeout the attempt takes


st_attempt = st.builds(
    Attempt,
    error=st.booleans(),
    retryable=st.booleans(),
    retry_after=st.one_of(st.none(), st.integers(min_value=0, max_value=200)),
    share=st.floats(min_value=0.0, max_value=1.0),
)

st_config = st.builds(
    RetryConfig,
    max_retries=st.integers(min_value=1, max_value=20),
    backoff_base=st.floats(min_value=0.0, max_value=10.0),
    backoff_factor=st.floats(min_value=1.0, max_value=3.0),
    backoff_max=st.floats(min_value=0.0, max_value=60.0),
    jitter=st.booleans(),
    retry_after_max=st.floats(min_value=0.0, max_value=300.0),
    deadline=st.floats(min_value=0.01, max_value=100.0),
    min_attempt_seconds=st.floats(min_value=0.0, max_value=2.0),
)


@given(config=st_config, method=st.sampled_from(["GET", "POST", "PUT"]), has_key=st.booleans(), script=st.lists(st_attempt, min_size=1, max_size=25))
@settings(derandomize=True, max_examples=400, deadline=None, database=None)
def test_D1_to_D4_the_deadline_holds_whatever_the_server_does(config: RetryConfig, method: str, has_key: bool, script: list[Attempt]) -> None:
    now = [1000.0]
    assert config.deadline is not None
    deadline_at = now[0] + config.deadline
    engine = RetryEngine(config, method, has_idempotency_key=has_key, clock=lambda: now[0])

    attempts = 0
    decision = engine.begin()
    steps = iter(script)
    while not isinstance(decision, Stop):
        if isinstance(decision, Sleep):
            # D1
            assert now[0] + decision.seconds <= deadline_at - config.min_attempt_seconds + EPS
            now[0] += decision.seconds
            decision = engine.resume()
            continue
        assert isinstance(decision, Proceed)
        assert decision.timeout is not None
        # D2
        assert decision.timeout <= deadline_at - now[0] + EPS
        if attempts > 0:
            assert decision.timeout >= config.min_attempt_seconds - EPS
        step = next(steps, None)
        if step is None:
            return  # the script ran out before the engine stopped; nothing more to check
        attempts += 1
        now[0] += step.share * decision.timeout
        # D3
        assert now[0] <= deadline_at + EPS
        if step.error:
            outcome = Outcome(error=ErrorKind.TIMEOUT)
        else:
            outcome = Outcome(status=503, retryable=step.retryable, retry_after=None if step.retry_after is None else str(step.retry_after))
        decision = engine.observe(outcome)
    # D4
    assert attempts <= config.max_retries
