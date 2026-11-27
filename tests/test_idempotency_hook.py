"""The runtime owns the refund idempotency key, not the model.

Exercises agent_hooks/idempotency.py against the real Strands hook registry rather than a
stub, so a change to the hook contract in a future Strands version fails here.

The tool names come out of agentcore.json rather than being written down again. That is
not tidiness: an earlier version of this suite asserted against the bare name
`refund_customer`, which the gateway never sends -- it exposes
`RefundCustomer___refund_customer` -- so the suite passed while the hook silently matched
nothing in production. Composing the name from the config means renaming a target breaks
this test instead of the deployed system.

Run with:  app/CastieCustomerSupport/.venv/bin/python tests/test_idempotency_hook.py
Needs the runtime venv, because it imports strands.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app" / "CastieCustomerSupport"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_dynamo import Checks  # noqa: E402
from strands.hooks import BeforeToolCallEvent, HookRegistry  # noqa: E402

from agent_hooks import IdempotencyKeyInjector  # noqa: E402
from agent_hooks.idempotency import GATEWAY_TOOL_SEPARATOR  # noqa: E402


def gateway_tool_names() -> dict[str, str]:
    """{bare tool name: the name the gateway actually exposes it under}."""
    config = json.loads((ROOT / "agentcore" / "agentcore.json").read_text())
    exposed = {}
    for target in config["agentCoreGateways"][0]["targets"]:
        for tool in target["toolDefinitions"]:
            exposed[tool["name"]] = (
                f"{target['name']}{GATEWAY_TOOL_SEPARATOR}{tool['name']}"
            )
    return exposed


EXPOSED = gateway_tool_names()
REFUND_TOOL = EXPOSED["refund_customer"]
ORDER_TOOL = EXPOSED["get_order_status"]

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


print(f"\n0. The names under test come from agentcore.json")
check("the refund tool is gateway-prefixed, not bare",
      GATEWAY_TOOL_SEPARATOR in REFUND_TOOL, REFUND_TOOL)

print("\n1. The model supplies no key")
event = fire({"toolUseId": "call_AbC123", "name": REFUND_TOOL,
              "input": dict(REFUND_ARGS)})
check("the key is minted from toolUseId",
      event.tool_use["input"].get("idempotency_key") == "call_AbC123",
      repr(event.tool_use["input"].get("idempotency_key")))
check("the other arguments are untouched",
      event.tool_use["input"]["order_id"] == "ORD-777")

print("\n2. The model invents its own key")
# The signature of a model re-planning after a timeout, or of a prompt-injection attempt
# asking for 'a fresh key'. Either way its value must not reach the gateway.
event = fire({"toolUseId": "call_XyZ789", "name": REFUND_TOOL,
              "input": {**REFUND_ARGS, "idempotency_key": "attacker-chosen-fresh-key"}})
check("the model-supplied key is discarded",
      event.tool_use["input"]["idempotency_key"] == "call_XyZ789",
      repr(event.tool_use["input"]["idempotency_key"]))

print("\n3. One decision, delivered twice")
keys = {
    fire({"toolUseId": "call_SAME", "name": REFUND_TOOL,
          "input": dict(REFUND_ARGS)}).tool_use["input"].get("idempotency_key")
    for _ in range(2)
}
check("the key is stable across deliveries", keys == {"call_SAME"}, str(keys))

print("\n4. An unprefixed tool name still matches")
# A tool reached without the gateway in front of it -- a local @tool, or a differently
# configured MCP client -- must not lose the injection.
event = fire({"toolUseId": "call_BARE", "name": "refund_customer",
              "input": dict(REFUND_ARGS)})
check("the bare name is handled too",
      event.tool_use["input"].get("idempotency_key") == "call_BARE",
      repr(event.tool_use["input"].get("idempotency_key")))

print("\n5. Read-only tools are left alone")
event = fire({"toolUseId": "call_RO", "name": ORDER_TOOL,
              "input": {"order_id": "ORD-123"}})
check(f"no key is added to {ORDER_TOOL}",
      "idempotency_key" not in event.tool_use["input"])

print("\n6. A tool_use with no toolUseId")
try:
    fire({"name": REFUND_TOOL,
          "input": {**REFUND_ARGS, "idempotency_key": "model-chosen"}})
    check("fails loudly rather than trusting the model's key", False,
          "no exception raised")
except RuntimeError as exc:
    check("fails loudly rather than trusting the model's key", True, str(exc)[:58])

sys.exit(check.report())
