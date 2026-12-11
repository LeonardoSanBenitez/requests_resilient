"""Hooks: what receives the engine's events (design 0007).

A hook is any callable taking one event (``AttemptEvent`` or ``RequestEvent``). Hooks are given
in ``RetryConfig(hooks=(...))``, called synchronously on the request's thread or event loop, in
order; a hook that raises is reported once at WARNING and never breaks the request. Slow work
belongs in a queue the hook feeds, not in the hook.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

from requests_resilient.core import AttemptEvent, Event, RequestEvent

__all__ = ["Hook", "LoggingHook", "fan_out"]

Hook = Callable[[Event], None]

logger = logging.getLogger(__name__)

# Hooks already reported as failing, by id: once per hook for the life of the process, not
# once per request (fan_out runs for every request).
_reported: set[int] = set()


def fan_out(hooks: Sequence[Hook]) -> Callable[[Event], None] | None:
    """One callable that calls every hook, isolating failures; ``None`` when there are none.

    ``None`` matters: with no hooks the engine builds no event at all.
    """
    if not hooks:
        return None
    hooks = tuple(hooks)

    def call_all(event: Event) -> None:
        for hook in hooks:
            try:
                hook(event)
            except Exception:
                if id(hook) not in _reported:  # once per hook, or a broken hook floods the log
                    _reported.add(id(hook))
                    logger.warning("Hook %r raised; the request goes on (reported once)", hook, exc_info=True)

    return call_all


def _where(event: Event) -> str:
    port = f":{event.server_port}" if event.server_port is not None else ""
    return f"{event.method} {event.scheme}://{event.server_address}{port}"


def _result(status_code: int | None, error: object) -> str:
    if status_code is not None:
        return f"status={status_code}"
    if error is not None:
        return f"error={getattr(error, 'value', error)}"
    return "status=none"


class LoggingHook:
    """Writes one ``key=value`` line per event to a logger (``requests_resilient.events``).

    ``attempt`` lines say what one attempt produced and what was decided next; ``request`` lines
    say how the whole request ended. Together they answer why a request took as long as it did.
    """

    def __init__(self, logger: logging.Logger | None = None, level: int = logging.INFO) -> None:
        self.logger = logger if logger is not None else logging.getLogger("requests_resilient.events")
        self.level = level

    def __call__(self, event: Event) -> None:
        if not self.logger.isEnabledFor(self.level):
            return
        self.logger.log(self.level, "%s", self.format(event))

    @staticmethod
    def format(event: Event) -> str:
        rid = event.request_id[:8]
        if isinstance(event, AttemptEvent):
            wait = f" wait={event.wait:.3f}s" if event.wait is not None else ""
            return f"attempt request={rid} n={event.attempt} {_where(event)} {_result(event.status_code, event.error)} duration={event.duration:.3f}s decision={event.decision.value}{wait}"
        assert isinstance(event, RequestEvent)
        return f"request request={rid} {_where(event)} attempts={event.attempts} duration={event.duration:.3f}s reason={event.reason.value} {_result(event.status_code, event.error)}"
