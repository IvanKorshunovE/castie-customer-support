"""Gateway Lambda target for the `refund_customer` tool.

One tool, one Lambda, one gateway target: agentcore.json ->
agentCoreGateways[0].targets[] -> name "RefundCustomer". Deployed as
CastieCustomerSupport-RefundCustomer with its own CloudWatch log group.

This Lambda enforces **no refund ceiling**. The $1,000 limit lives solely in the Cedar
policy on the gateway, which rejects an over-limit call before this code runs -- so an
observed denial is proof the policy fired, not a toss-up between two layers. What this
Lambda does own is duplicate suppression: the idempotency key, so a retried call replays
the stored decision instead of issuing a second payment.

The only DENY produced here is ORDER_NOT_FOUND, and it is a *successful* tool call
returning a refusal rather than an error -- the agent needs the reason in order to relay
it, and raising would flatten that into a generic failure.
"""

import backend
from tool_runtime import tool_handler


@tool_handler("refund_customer")
def handler(args: dict) -> dict:
    try:
        record, replayed = backend.refund_customer(
            args.get("order_id"),
            args.get("amount_usd"),
            idempotency_key=args.get("idempotency_key"),
            reason=args.get("reason"),
        )
    except backend.OrderNotFound as exc:
        return {
            "decision": "DENY",
            "reason_code": "ORDER_NOT_FOUND",
            "order_id": str(exc),
            "message": "No such order, so there is nothing to refund.",
        }

    # `replayed` is the evidence for "a retry did not create a second refund" -- it says
    # this response came from the store rather than from a fresh payment call.
    return {**record, "replayed": replayed}
