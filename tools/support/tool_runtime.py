"""Shared plumbing for the gateway's Lambda tool targets.

Each business tool is its own Lambda behind its own gateway target, so anything the
handlers have in common -- structured logging, timing, the error contract -- lives here
instead of being repeated once per tool.

Error contract, which is what makes failures legible in traces:
  - business outcomes (no such order) -> normal return; the agent relays them politely
  - bad input or backend faults        -> raise; the span is marked a fault

Because one Lambda serves exactly one tool, there is no tool-name dispatch: the gateway
delivers the tool input as the event and the target's handler is the only possible
destination.
"""

import functools
import json
import logging
import random
import time
from typing import Callable, Sequence, TypeVar

logger = logging.getLogger()
logger.setLevel(logging.INFO)

T = TypeVar("T")


def retry_with_backoff(
    operation: Callable[[], T],
    *,
    retry_on: Sequence[type[BaseException]],
    attempts: int = 3,
    base_delay: float = 0.2,
    label: str = "operation",
) -> T:
    """Run `operation`, retrying listed exceptions with exponential backoff and jitter.

    Only the caller knows which failures are worth retrying, so `retry_on` is required
    rather than defaulting to `Exception` -- retrying a validation error would just burn
    the Lambda's budget and bury the real cause.

    Full jitter (`random.uniform(0, delay)`) rather than a fixed sleep, so concurrent
    containers recovering from the same upstream blip do not resynchronise onto it.

    Delays stay far inside the 30s target timeout: 3 attempts at base 0.2 sleeps <0.6s
    total. Raising `attempts` much further needs the target's `timeout` raised with it.
    """
    retry_on = tuple(retry_on)
    last_exc: BaseException | None = None

    for attempt in range(1, attempts + 1):
        try:
            return operation()
        except retry_on as exc:
            last_exc = exc
            if attempt == attempts:
                break
            delay = random.uniform(0, base_delay * (2 ** (attempt - 1)))
            logger.warning(json.dumps({
                "msg": "retrying",
                "label": label,
                "attempt": attempt,
                "of": attempts,
                "sleep_s": round(delay, 3),
                "error": f"{type(exc).__name__}: {exc}",
            }))
            time.sleep(delay)

    logger.error(json.dumps({
        "msg": "retries_exhausted",
        "label": label,
        "attempts": attempts,
        "error": f"{type(last_exc).__name__}: {last_exc}",
    }))
    raise last_exc


def tool_handler(tool_name: str):
    """Adapt `fn(args: dict) -> dict` into a Lambda `handler(event, context)`.

    Args:
        tool_name: the MCP tool this Lambda serves. Must match the `toolDefinitions`
            entry on the corresponding gateway target in agentcore.json; it is used for
            log correlation only, never for routing.
    """

    def decorate(fn):
        @functools.wraps(fn)
        def lambda_handler(event, context):
            started = time.monotonic()
            # The entry log is the only record of how the gateway actually shapes an
            # invocation. Safe to log wholesale here because all data is mock -- narrow
            # it before this handler ever sees real customer data.
            logger.info(json.dumps(
                {"msg": "tool_invoked", "tool": tool_name, "event": event},
                default=str,
            ))
            outcome = "ok"
            try:
                return fn(event if isinstance(event, dict) else {})
            except Exception as exc:
                outcome = type(exc).__name__
                raise
            finally:
                logger.info(json.dumps({
                    "msg": "tool_completed",
                    "tool": tool_name,
                    "outcome": outcome,
                    "duration_ms": round((time.monotonic() - started) * 1000, 1),
                }))

        return lambda_handler

    return decorate
