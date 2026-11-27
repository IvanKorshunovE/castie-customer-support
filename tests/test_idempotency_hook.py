"""The runtime owns the refund idempotency key, not the model.

Exercises agent_hooks/idempotency.py against the real Strands hook registry rather than a
stub, so a change to the hook contract in a future Strands version fails here.

Run with:  app/CastieCustomerSupport/.venv/bin/python tests/test_idempotency_hook.py
Needs the runtime venv, because it imports strands.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app" / "CastieCustomerSupport"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_dynamo import Checks  # noqa: E402
from strands.hooks import BeforeToolCallEvent, HookRegistry  # noqa: E402

from agent_hooks import IdempotencyKeyInjector  # noqa: E402

registry = HookRegistry()
registry.add_hook(IdempotencyKeyInjector())
check = Checks()

REFUND_ARGS = {"order_id": "ORD-777", "amount_usd": 89.0}


def fire(tool_use: dict) -> BeforeToolCallEvent:
    event = BeforeToolCallEvent(
        agent=None, selected_tool=None, tool_use=tool_use, invocation_state={}
    )
    returned, _interrupts = registry.invoke_callbacks(event)
    return returned


print("\n1. The model supplies no key")
event = fire({"toolUseId": "tooluse_AbC123", "name": "refund_customer",
              "input": dict(REFUND_ARGS)})
check("the key is minted from toolUseId",
      event.tool_use["input"]["idempotency_key"] == "tooluse_AbC123")
check("the other arguments are untouched",
      event.tool_use["input"]["order_id"] == "ORD-777")

print("\n2. The model invents its own key")
# The signature of a model re-planning after a timeout, or of a prompt-injection attempt
# asking for 'a fresh key'. Either way its value must not reach the gateway.
event = fire({"toolUseId": "tooluse_XyZ789", "name": "refund_customer",
              "input": {**REFUND_ARGS, "idempotency_key": "attacker-chosen-fresh-key"}})
check("the model-supplied key is discarded",
      event.tool_use["input"]["idempotency_key"] == "tooluse_XyZ789")

print("\n3. One decision, delivered twice")
keys = {
    fire({"toolUseId": "tooluse_SAME", "name": "refund_customer",
          "input": dict(REFUND_ARGS)}).tool_use["input"]["idempotency_key"]
    for _ in range(2)
}
check("the key is stable across deliveries", keys == {"tooluse_SAME"}, str(keys))

print("\n4. Read-only tools are left alone")
event = fire({"toolUseId": "tooluse_RO", "name": "get_order_status",
              "input": {"order_id": "ORD-123"}})
check("no key is added to get_order_status",
      "idempotency_key" not in event.tool_use["input"])

print("\n5. A tool_use with no toolUseId")
try:
    fire({"name": "refund_customer",
          "input": {**REFUND_ARGS, "idempotency_key": "model-chosen"}})
    check("fails loudly rather than trusting the model's key", False,
          "no exception raised")
except RuntimeError as exc:
    check("fails loudly rather than trusting the model's key", True, str(exc)[:58])

sys.exit(check.report())
