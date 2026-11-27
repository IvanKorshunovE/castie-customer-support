"""Gateway Lambda target for the `refund_customer` tool (agentcore.json ->
agentCoreGateways[0].targets[] "RefundCustomer").

No refund ceiling here by design -- the $1,000 limit is enforced solely by Cedar on the
gateway, so a denial is provably that policy firing. This Lambda owns duplicate
suppression only. The three outcomes below are successful tool calls returning a
decision, not errors -- raising would flatten them into a generic failure.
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
        # Not ALLOW or DENY: the refund may yet succeed, so telling the agent to wait is
        # the only honest answer, and it's what stops a double payment on concurrent calls.
        return {
            "decision": "PENDING",
            "reason_code": "REFUND_IN_PROGRESS",
            "idempotency_key": str(exc),
            "message": (
                "This refund is already being processed. Check again shortly rather "
                "than submitting it again."
            ),
        }

    # `replayed`: came from the ledger, not a fresh payment. `provider_replayed` in
    # `record` says the same thing one layer further out.
    return {**record, "replayed": replayed}
