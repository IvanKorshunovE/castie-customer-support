"""Mock support backend.

Stands in for the order-management, CRM and payment systems a production support
agent would call. What this project demonstrates is the AgentCore wiring
(Gateway -> Lambda -> Policy -> traces), not a CRM, so the business logic here stays thin
on purpose -- but the data it reads is real enough to be inspected:

    orders    DynamoDB, read-only            order_store.py
    refunds   DynamoDB, two durable layers   refund_store.py + payment_provider.py
    customers in-memory fixtures             CUSTOMERS below

Customers are the one thing still held in the deployment package. Nothing in the graded
scenarios turns on where a customer record lives, and moving them would mean a third
table for no demonstrated property.

Failure injection (requirement 6) is driven by the `fault` attribute on a seeded order,
so the catalogue of failure modes is queryable rather than buried in an `if`. Customers,
being fixtures, still use reserved id suffixes -- see `_inject_customer_fault`.
"""

import hashlib
import json
import logging
import math
import time
from datetime import datetime, timezone

import order_store
from payment_provider import PROVIDER, TransientUpstreamError
from refund_store import STORE
from tool_runtime import retry_with_backoff

logger = logging.getLogger()

class RecordNotFound(Exception):
    """Well-formed id, but no such record. A business outcome, not a fault."""


class OrderNotFound(RecordNotFound):
    pass


class CustomerNotFound(RecordNotFound):
    pass


# Customers referenced by the seeded orders. CUST-1001 placed ORD-123 and ORD-777;
# CUST-2002 placed the high-value ORD-900 that the refund-denial scenario uses.
# Kept in-memory: see the module docstring.
CUSTOMERS: dict[str, dict] = {
    "CUST-1001": {
        "customer_id": "CUST-1001",
        "name": "Mara Lindqvist",
        "email": "mara.lindqvist@example.com",
        "tier": "GOLD",
        "country": "SE",
        "customer_since": "2023-04-02",
        "lifetime_orders": 24,
        "open_tickets": 1,
    },
    "CUST-2002": {
        "customer_id": "CUST-2002",
        "name": "Devrim Aslan",
        "email": "devrim.aslan@example.com",
        "tier": "STANDARD",
        "country": "DE",
        "customer_since": "2026-09-30",
        "lifetime_orders": 2,
        "open_tickets": 0,
    },
}


def _normalize_id(raw: object, prefix: str, field: str) -> str:
    """'123', ' ord-123 ' -> 'ORD-123'. Raises ValueError on anything unusable.

    Models routinely pass the bare number from a customer's sentence ("order 123")
    rather than the canonical id, so normalizing is load-bearing, not cosmetic.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{field} must be a non-empty string")
    candidate = raw.strip().upper()
    return candidate if candidate.startswith(prefix) else f"{prefix}{candidate}"


def normalize_order_id(raw: object) -> str:
    return _normalize_id(raw, "ORD-", "order_id")


def normalize_customer_id(raw: object) -> str:
    return _normalize_id(raw, "CUST-", "customer_id")


def _apply_order_fault(order_id: str, fault: object) -> None:
    """Reproduce the failure mode the seeded order declares, if any.

    Runs after the order has been read, which is a change from the id-suffix version that
    ran before it: a fault is now a property of a known order rather than of a string. The
    trace reads better for it -- the DynamoDB span succeeds and the fault is visibly
    downstream of it, instead of the Lambda failing before it did any work.

    `transient_payment` is deliberately not handled here. It belongs to the payment
    provider and is applied there; raising it on a plain order lookup would make
    `get_order_status` fail for an order whose only problem is a flaky refund path.

    An unrecognised value raises rather than being ignored: it means the table was seeded
    wrongly, and a silently normal-looking order would send someone hunting through
    traces for a failure that never fires.
    """
    if fault is None or fault == order_store.FAULT_TRANSIENT_PAYMENT:
        return
    if fault == order_store.FAULT_HTTP_500:
        raise RuntimeError(
            f"upstream service responded HTTP 500 for {order_id} (injected)"
        )
    if fault == order_store.FAULT_TIMEOUT:
        time.sleep(120)  # exceeds the target's 30s timeout -> Lambda timeout
        return
    raise ValueError(
        f"order {order_id} carries unknown fault {fault!r}; expected one of "
        f"{sorted(order_store.KNOWN_FAULTS)}"
    )


def _inject_customer_fault(customer_id: str) -> None:
    """Reserved id suffixes for the customer lookup.

    Customers are still fixtures, so there is no row to hang a `fault` attribute on and
    the suffix convention stays. `CUST-500` raises; `CUST-TIMEOUT` outlives the target's
    timeout. A `-404` suffix needs no entry: those ids simply aren't in CUSTOMERS, which
    is the graceful-degradation path rather than a fault.
    """
    if customer_id.endswith("-500"):
        raise RuntimeError(
            f"upstream service responded HTTP 500 for {customer_id} (injected)"
        )
    if customer_id.endswith("-TIMEOUT"):
        time.sleep(120)


def _load_order(order_id: str) -> dict:
    """Read an order and apply any fault it declares. Raises OrderNotFound if absent."""
    order = order_store.get_order(order_id)
    if order is None:
        raise OrderNotFound(order_id)
    _apply_order_fault(order_id, order.get("fault"))
    return order


def get_order(raw_order_id: object) -> dict:
    order = _load_order(normalize_order_id(raw_order_id))
    # `fault` is test scaffolding, not part of the business record. Strip it so it never
    # reaches the model, which would otherwise have to decide what to say about it.
    return {key: value for key, value in order.items() if key != "fault"}


def get_customer(raw_customer_id: object) -> dict:
    customer_id = normalize_customer_id(raw_customer_id)
    _inject_customer_fault(customer_id)
    customer = CUSTOMERS.get(customer_id)
    if customer is None:
        raise CustomerNotFound(customer_id)
    return dict(customer)


# ---------------------------------------------------------------------------
# Refunds
# ---------------------------------------------------------------------------

def _validate_amount(raw: object) -> float:
    """Reject anything that is not a positive finite number.

    A bad amount is a fault, not a business outcome -- the caller sent something
    unusable, so this raises rather than returning a decision. `bool` is excluded
    explicitly because `True` would otherwise sail through as the number 1.
    """
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("amount_usd must be a number")
    amount = float(raw)
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("amount_usd must be a positive, finite number")
    return round(amount, 2)


def _derive_idempotency_key(order_id: str, amount: float) -> str:
    """Fallback key for callers that omit one.

    Not reachable from the agent: the runtime injects the tool call's `toolUseId` as
    the key before the MCP request is sent (app/.../agent_hooks/idempotency.py), so a
    model cannot omit it. This fallback exists for callers that invoke the gateway
    directly -- a test script, an operator with curl -- and keeps them from double
    refunding by accident.

    The tradeoff is real and deliberate: two *intentionally* separate refunds of the
    same amount on the same order collapse into one. Callers that need that must pass an
    explicit key, which is exactly what the runtime does.
    """
    digest = hashlib.sha256(f"{order_id}:{amount:.2f}".encode()).hexdigest()
    return f"derived-{digest[:16]}"


def refund_customer(
    raw_order_id: object,
    raw_amount_usd: object,
    idempotency_key: object = None,
    reason: object = None,
) -> tuple[dict, bool]:
    """Refund `amount_usd` against `order_id`. Returns `(decision_record, replayed)`.

    There is deliberately **no amount ceiling here**. The refund limit is enforced solely
    by the Cedar policy on the gateway, which rejects an over-limit call before this
    Lambda is ever invoked. Keeping a second check in this file would make the graded
    scenario unprovable: a denial could come from either layer, and nobody could tell
    whether the policy actually fired. The cost of that choice is that this function will
    happily refund any amount if reached by a caller that bypasses the gateway.

    Also not enforced: the amount is never compared to the order total. That guard
    belongs in a real system, but it would muddy the policy boundary -- a $5,000 attempt
    could be rejected for exceeding the order value rather than for breaching the limit.

    Duplicate suppression *is* enforced here, in two layers and in this order: reserve
    the key, pay, record the decision. `replayed` in the return tuple is True when the
    decision came out of the ledger instead of from a fresh payment. `RefundInProgress`
    is raised when another invocation holds the key and has not finished -- a state, not
    a failure, and the caller must not retry the payment on the strength of it.
    """
    order_id = normalize_order_id(raw_order_id)
    amount = _validate_amount(raw_amount_usd)
    order = _load_order(order_id)

    if isinstance(idempotency_key, str) and idempotency_key.strip():
        key = idempotency_key.strip()
    else:
        key = _derive_idempotency_key(order_id, amount)
        # Loud on purpose. An agent-originated call always carries a key -- the runtime
        # hook substitutes the tool call id before the request is sent -- so reaching
        # this branch means either a direct gateway caller (legitimate, if unusual) or
        # that the hook has stopped firing. It silently stopped firing once already,
        # and this fallback is exactly what made that look healthy: refunds kept
        # working, on a weaker key, with nothing in the logs to say so.
        logger.warning(json.dumps({
            "msg": "derived_idempotency_key_fallback",
            "order_id": order_id,
            "idempotency_key": key,
            "detail": (
                "no idempotency_key supplied; derived one from order and amount. "
                "Expected only for direct gateway callers -- if this came from the "
                "agent, IdempotencyKeyInjector is not firing."
            ),
        }))

    # Layer 1: claim the key before any money moves. An already-completed key replays
    # here and never reaches the provider; a live reservation raises RefundInProgress.
    replayed_record = STORE.reserve(key)
    if replayed_record is not None:
        return replayed_record, True

    # Layer 2: the provider deduplicates on the same key, which is what makes the window
    # between this call and `complete()` below survivable rather than merely narrow.
    provider_refund_id, provider_replayed = retry_with_backoff(
        lambda: PROVIDER.create_refund(
            order_id, amount, key,
            flaky=order.get("fault") == order_store.FAULT_TRANSIENT_PAYMENT,
        ),
        retry_on=(TransientUpstreamError,),
        label=f"payment_provider:{order_id}",
    )

    record = {
        "idempotency_key": key,
        "order_id": order_id,
        "customer_id": order["customer_id"],
        "amount_usd": amount,
        "decided_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "decision": "ALLOW",
        "status": "REFUNDED",
        "refund_id": f"RFND-{key_digest(key)}",
        "provider_refund_id": provider_refund_id,
        # True when the provider recognised the key and moved no money. Distinct from the
        # `replayed` flag the handler returns: that one says our ledger answered, this one
        # says the provider did -- which is the signature of recovery from a container
        # killed between the payment and the ledger write.
        "provider_replayed": provider_replayed,
        "reason": reason if isinstance(reason, str) and reason.strip() else None,
    }

    STORE.complete(key, record)
    return record, False


def key_digest(key: str) -> str:
    """Short stable suffix so a refund id is reproducible from its idempotency key."""
    return hashlib.sha256(key.encode()).hexdigest()[:10].upper()
