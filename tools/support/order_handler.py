"""Gateway Lambda target for the `get_order_status` tool.

One tool, one Lambda, one gateway target: agentcore.json ->
agentCoreGateways[0].targets[] -> name "GetOrderStatus". Deployed as
CastieCustomerSupport-GetOrderStatus with its own CloudWatch log group.
"""

import backend
from tool_runtime import tool_handler


@tool_handler("get_order_status")
def handler(args: dict) -> dict:
    try:
        return {"found": True, "order": backend.get_order(args.get("order_id"))}
    except backend.OrderNotFound as exc:
        # A business outcome, not a fault: let the agent say "no such order" politely
        # rather than surfacing an error. Faults (bad input, HTTP 500) propagate.
        return {"found": False, "order_id": str(exc), "reason": "no such order"}
