"""Runtime-side minting of the refund idempotency key.

The key that makes `refund_customer` safe to retry must not come from the model. A model
that re-plans after a timeout -- or one talked into "just try again with a new key" --
would mint a fresh key and issue a second payment. The tool would be perfectly
idempotent and the system would still double-refund, because idempotency is only worth
as much as the stability of the key.

So the runtime overwrites whatever the model proposed. `BeforeToolCallEvent` fires after
the model has chosen a tool but before the MCP request leaves this process, and its
`tool_use` is writable there (strands/hooks/events.py), so the key is substituted in
flight and the model never has a say.

One trap, recorded because it already cost a deploy: the tool does *not* arrive under the
name it declares. AgentCore Gateway prefixes it with the target name, so `refund_customer`
is seen here as `RefundCustomer___refund_customer`. Matching the declared name directly
means matching nothing, silently, on every call -- and the Lambda's fallback key then
hides it. See `_bare_tool_name`.

The value used is `toolUseId`: the id the model provider assigns to this specific tool
call. It is immutable, it is already persisted in the message history before the call is
made, and every re-delivery of *this* decision carries it -- which is precisely the
property an idempotency key needs. Deriving one locally instead (say, hashing order id
and amount) would collapse two intentionally separate refunds into one.

Scope, stated plainly: this makes one decision safe to deliver any number of times. It
does not stop the model from *deciding* to refund twice, because a second decision is a
different tool call with a different id -- and arguably a different operation. That risk
is bounded by the Cedar refund limit on the gateway, not by this hook.
"""

import logging

from strands.hooks import BeforeToolCallEvent, HookProvider, HookRegistry

logger = logging.getLogger(__name__)

# AgentCore Gateway exposes each tool as `<TargetName>___<toolName>`, so the refund tool
# arrives as `RefundCustomer___refund_customer` rather than `refund_customer`. The same
# composed form appears in the Cedar policy actions in agentcore.json. Matching the bare
# name after this separator -- rather than hardcoding the composed string -- means
# renaming a gateway target cannot silently switch the injection off.
GATEWAY_TOOL_SEPARATOR = "___"

# Tools whose key the runtime owns, named as the tool defines itself rather than as the
# gateway exposes it. Only mutating tools need this; the two read-only lookups take no
# key, and injecting one would just be noise in their traces.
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
            # Nothing safe to do: a malformed tool_use is the executor's to reject, and
            # fabricating an input dict here would mask it.
            logger.warning(
                "tool=%s has no input object; idempotency key not injected",
                tool_use.get("name"),
            )
            return

        key = tool_use.get("toolUseId")
        if not isinstance(key, str) or not key:
            # Every provider we support assigns one. If that ever stops being true, fail
            # loudly rather than letting the model's value through unchecked.
            raise RuntimeError(
                f"tool_use for {tool_use.get('name')!r} carries no toolUseId, so no "
                "trustworthy idempotency key can be minted"
            )

        proposed = tool_input.get(KEY_FIELD)
        if proposed is not None and proposed != key:
            # Worth a log line rather than a silent swap: a model inventing its own key
            # is the signature of a retry loop or a prompt-injection attempt, and this is
            # the only place that is observable.
            logger.warning(
                "overriding model-supplied %s=%r with toolUseId=%r for tool=%s",
                KEY_FIELD, proposed, key, tool_use.get("name"),
            )

        # Replace rather than mutate in place: the original tool_use is what stays in the
        # conversation history, and the executor reads `event.tool_use` back after hooks
        # run (strands/tools/executors/_executor.py).
        event.tool_use = {**tool_use, "input": {**tool_input, KEY_FIELD: key}}
        logger.info("injected %s=%r for tool=%s", KEY_FIELD, key, tool_use.get("name"))
