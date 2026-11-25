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
import time

logger = logging.getLogger()
logger.setLevel(logging.INFO)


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
