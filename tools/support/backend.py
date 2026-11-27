"""Mock support backend: orders (DynamoDB, order_store.py), refunds (DynamoDB, two
layers: refund_store.py + payment_provider.py), customers (in-memory, CUSTOMERS below).
Failure injection (req. 6) is driven by each order's `fault` attribute."""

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


# CUST-1001 placed ORD-123/ORD-777; CUST-2002 placed the high-value ORD-900 (refund-denial scenario).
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
    """'123', ' ord-123 ' -> 'ORD-123'. Raises ValueError on anything unusable."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{field} must be a non-empty string")
    candidate = raw.strip().upper()
    return candidate if candidate.startswith(prefix) else f"{prefix}{candidate}"


def normalize_order_id(raw: object) -> str:
    return _normalize_id(raw, "ORD-", "order_id")


def normalize_customer_id(raw: object) -> str:
    return _normalize_id(raw, "CUST-", "customer_id")


def _apply_order_fault(order_id: str, fault: object) -> None:
    """Reproduce the failure mode the seeded order declares, if any. `transient_payment`
    is handled by the payment provider instead, not here."""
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
    """Reserved id suffixes for the customer lookup: `-500` raises, `-TIMEOUT` hangs."""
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
    """Reject anything that is not a positive finite number (bool excluded: True==1)."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("amount_usd must be a number")
    amount = float(raw)
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("amount_usd must be a positive, finite number")
    return round(amount, 2)


def _derive_idempotency_key(order_id: str, amount: float) -> str:
    """Fallback key for direct gateway callers that omit one (the agent never does --
    see agent_hooks/idempotency.py). Collapses two intentionally-separate same-amount
    refunds into one; callers needing that must pass an explicit key."""
    digest = hashlib.sha256(f"{order_id}:{amount:.2f}".encode()).hexdigest()
    return f"derived-{digest[:16]}"


def refund_customer(
    raw_order_id: object,
    raw_amount_usd: object,
    idempotency_key: object = None,
    reason: object = None,
) -> tuple[dict, bool]:
    """Refund `amount_usd` against `order_id`. Returns `(decision_record, replayed)`.

    No amount ceiling here by design -- the $1,000 limit is enforced solely by the Cedar
    policy on the gateway, so a denial is provably that policy firing. Duplicate
    suppression *is* enforced here: reserve the key, pay, record the decision.
    `RefundInProgress` means another invocation holds the key -- a state, not a failure.
    """
    order_id = normalize_order_id(raw_order_id)
    amount = _validate_amount(raw_amount_usd)
    order = _load_order(order_id)

    if isinstance(idempotency_key, str) and idempotency_key.strip():
        key = idempotency_key.strip()
    else:
        key = _derive_idempotency_key(order_id, amount)
        # Loud on purpose: reaching this branch outside a direct gateway call means the
        # IdempotencyKeyInjector hook has stopped firing.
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

    # Layer 1: claim the key before any money moves.
    replayed_record = STORE.reserve(key)
    if replayed_record is not None:
        return replayed_record, True

    # Layer 2: the provider deduplicates on the same key too.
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
        "provider_replayed": provider_replayed,  # provider recognised the key; distinct from `replayed`
        "reason": reason if isinstance(reason, str) and reason.strip() else None,
    }

    STORE.complete(key, record)
    return record, False


def key_digest(key: str) -> str:
    """Short stable suffix so a refund id is reproducible from its idempotency key."""
    return hashlib.sha256(key.encode()).hexdigest()[:10].upper()
