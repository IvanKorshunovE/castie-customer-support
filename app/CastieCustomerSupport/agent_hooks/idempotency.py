"""Overwrites the model-proposed `idempotency_key` with the call's `toolUseId`.

A model can be retried or talked into minting a fresh key, which would double-refund
despite the tool being idempotent -- so the runtime, not the model, owns the key. Note:
AgentCore Gateway renames the tool in flight (see `_bare_tool_name`), and this only makes
one decision safe to replay, not a second decision to refund twice (bounded by Cedar).
"""

import logging

from strands.hooks import BeforeToolCallEvent, HookProvider, HookRegistry

logger = logging.getLogger(__name__)

# Gateway exposes tools as `<TargetName>___<toolName>`, e.g. `RefundCustomer___refund_customer`.
GATEWAY_TOOL_SEPARATOR = "___"

MUTATING_TOOLS = frozenset({"refund_customer"})

KEY_FIELD = "idempotency_key"


def _bare_tool_name(name: object) -> str:
    """'RefundCustomer___refund_customer' -> 'refund_customer'; passes bare names through."""
    if not isinstance(name, str):
        return ""
    return name.rsplit(GATEWAY_TOOL_SEPARATOR, 1)[-1]


class IdempotencyKeyInjector(HookProvider):
    """Replaces `idempotency_key` on mutating tool calls with the call's `toolUseId`."""

    def __init__(self, tool_names: frozenset[str] = MUTATING_TOOLS) -> None:
        self._tool_names = tool_names

    def register_hooks(self, registry: HookRegistry, **kwargs) -> None:
        registry.add_callback(BeforeToolCallEvent, self._inject)

    def _inject(self, event: BeforeToolCallEvent) -> None:
        tool_use = event.tool_use
        if _bare_tool_name(tool_use.get("name")) not in self._tool_names:
            return

        tool_input = tool_use.get("input")
        if not isinstance(tool_input, dict):
            logger.warning(
                "tool=%s has no input object; idempotency key not injected",
                tool_use.get("name"),
            )
            return

        key = tool_use.get("toolUseId")
        if not isinstance(key, str) or not key:
            raise RuntimeError(
                f"tool_use for {tool_use.get('name')!r} carries no toolUseId, so no "
                "trustworthy idempotency key can be minted"
            )

        proposed = tool_input.get(KEY_FIELD)
        if proposed is not None and proposed != key:
            logger.warning(
                "overriding model-supplied %s=%r with toolUseId=%r for tool=%s",
                KEY_FIELD, proposed, key, tool_use.get("name"),
            )

        # Replace, don't mutate: the executor reads event.tool_use back after hooks run.
        event.tool_use = {**tool_use, "input": {**tool_input, KEY_FIELD: key}}
        logger.info("injected %s=%r for tool=%s", KEY_FIELD, key, tool_use.get("name"))
