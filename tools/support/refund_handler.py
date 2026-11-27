"""Gateway Lambda target for the `refund_customer` tool.

One tool, one Lambda, one gateway target: agentcore.json ->
agentCoreGateways[0].targets[] -> name "RefundCustomer". Deployed as
CastieCustomerSupport-RefundCustomer with its own CloudWatch log group.

This Lambda enforces **no refund ceiling**. The $1,000 limit lives solely in the Cedar
policy on the gateway, which rejects an over-limit call before this code runs -- so an
observed denial is proof the policy fired, not a toss-up between two layers. What this
Lambda does own is duplicate suppression: the idempotency key, so a retried call replays
the stored decision instead of issuing a second payment.

The three outcomes below are all *successful* tool calls returning a decision rather than
errors. The agent needs the reason in order to relay it, and raising would flatten any of
them into a generic failure the agent can only apologise for.
"""

import backend
import refund_store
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
    except refund_store.RefundInProgress as exc:
        # Another invocation holds this key and is still working. Deliberately *not* an
        # ALLOW and *not* a DENY: the refund may yet succeed, and telling the agent
        # either would have it report an outcome that has not happened. Telling it to
        # wait is the only honest answer, and it is what stops a double payment when two
        # deliveries of the same decision arrive at once.
        return {
            "decision": "PENDING",
            "reason_code": "REFUND_IN_PROGRESS",
            "idempotency_key": str(exc),
            "message": (
                "This refund is already being processed. Check again shortly rather "
                "than submitting it again."
            ),
        }

    # `replayed` is the evidence for "a retry did not create a second refund" -- it says
    # this response came from the ledger rather than from a fresh payment call.
    # `provider_replayed` inside `record` says the same thing one layer further out.
    return {**record, "replayed": replayed}
