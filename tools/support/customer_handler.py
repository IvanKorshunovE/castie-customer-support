"""Gateway Lambda target for the `get_customer_info` tool.

One tool, one Lambda, one gateway target: agentcore.json ->
agentCoreGateways[0].targets[] -> name "GetCustomerInfo". Deployed as
CastieCustomerSupport-GetCustomerInfo with its own CloudWatch log group.
"""

import backend
from tool_runtime import tool_handler


@tool_handler("get_customer_info")
def handler(args: dict) -> dict:
    try:
        return {"found": True, "customer": backend.get_customer(args.get("customer_id"))}
    except backend.CustomerNotFound as exc:
        # A business outcome, not a fault: let the agent say "no such customer" politely.
        # Faults (bad input, HTTP 500) propagate so the span is marked failed.
        return {"found": False, "customer_id": str(exc), "reason": "no such customer"}
