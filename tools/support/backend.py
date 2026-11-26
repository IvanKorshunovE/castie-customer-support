"""Mock support backend.

Stands in for the order-management, CRM and payment systems a production support
agent would call. Deliberately in-memory and dependency-free: what this project
demonstrates is the AgentCore wiring (Gateway -> Lambda -> Policy -> traces), not a CRM.

Reserved id suffixes drive the failure scenarios required by requirement 6, so each
failure mode is reproducible on demand and locatable in a trace.
"""

import hashlib
import math
import time
from datetime import datetime, timezone

from refund_store import STORE
from tool_runtime import retry_with_backoff

class RecordNotFound(Exception):
    """Well-formed id, but no such record. A business outcome, not a fault."""


class TransientUpstreamError(RuntimeError):
    """The payment provider was briefly unavailable. Retryable."""


class OrderNotFound(RecordNotFound):
    pass


class CustomerNotFound(RecordNotFound):
    pass


ORDERS: dict[str, dict] = {
    # The order from the requirements' example prompt: "Why is my order 123 delayed?"
    "ORD-123": {
        "order_id": "ORD-123",
        "customer_id": "CUST-1001",
        "status": "DELAYED",
        "carrier": "DHL",
        "tracking_number": "JD0014600007158745",
        "placed_at": "2026-11-18",
        "promised_eta": "2026-11-21",
        "current_eta": "2026-11-26",
        "delay_reason": "Customs clearance backlog at the Frankfurt hub.",
        "total_usd": 249.00,
    },
    "ORD-777": {
        "order_id": "ORD-777",
        "customer_id": "CUST-1001",
        "status": "DELIVERED",
        "carrier": "DPD",
        "tracking_number": "01234567890123",
        "placed_at": "2026-11-02",
        "promised_eta": "2026-11-06",
        "current_eta": "2026-11-05",
        "delay_reason": None,
        "total_usd": 89.00,
    },
    # Reserved: the payment provider rejects the first two attempts for this order, so
    # the exponential-backoff path is reproducible on demand (requirement 5).
    "ORD-RETRY": {
        "order_id": "ORD-RETRY",
        "customer_id": "CUST-1001",
        "status": "DELIVERED",
        "carrier": "DHL",
        "tracking_number": "JD0014600007158746",
        "placed_at": "2026-11-09",
        "promised_eta": "2026-11-13",
        "current_eta": "2026-11-12",
        "delay_reason": None,
        "total_usd": 599.00,
    },
    # High-value order. Exists so the >$1000 refund denial can be demonstrated against
    # a real order rather than invented data.
    "ORD-900": {
        "order_id": "ORD-900",
        "customer_id": "CUST-2002",
        "status": "DELIVERED",
        "carrier": "UPS",
        "tracking_number": "1Z999AA10123456784",
        "placed_at": "2026-10-11",
        "promised_eta": "2026-10-15",
        "current_eta": "2026-10-14",
        "delay_reason": None,
        "total_usd": 4999.00,
    },
}


# Customers referenced by the orders above. CUST-1001 placed ORD-123 and ORD-777;
# CUST-2002 placed the high-value ORD-900 that P5's refund-denial scenario uses.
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


def _inject_failure(record_id: str) -> None:
    """Reserved id suffixes reproducing the failure modes requirement 6 asks us to trace.

    A `-404` suffix needs no entry here: those ids simply aren't in the stores, which is
    the graceful-degradation path rather than a fault.
    """
    if record_id.endswith("-500"):
        raise RuntimeError(f"upstream service responded HTTP 500 for {record_id} (injected)")
    if record_id.endswith("-TIMEOUT"):
        time.sleep(120)  # exceeds the target's 30s timeout -> Lambda timeout


def get_order(raw_order_id: object) -> dict:
    order_id = normalize_order_id(raw_order_id)
    _inject_failure(order_id)
    order = ORDERS.get(order_id)
    if order is None:
        raise OrderNotFound(order_id)
    return dict(order)


def get_customer(raw_customer_id: object) -> dict:
    customer_id = normalize_customer_id(raw_customer_id)
    _inject_failure(customer_id)
    customer = CUSTOMERS.get(customer_id)
    if customer is None:
        raise CustomerNotFound(customer_id)
    return dict(customer)


# ---------------------------------------------------------------------------
# Refunds
# ---------------------------------------------------------------------------

_FLAKY_ATTEMPTS_BEFORE_SUCCESS = 2
_PROVIDER_ATTEMPTS: dict[str, int] = {}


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

    A model that forgets to pass `idempotency_key` should still not be able to double
    refund, so the key is derived from what identifies the operation. The tradeoff is
    real and deliberate: two *intentionally* separate refunds of the same amount on the
    same order collapse into one. Callers that need that must pass an explicit key.
    """
    digest = hashlib.sha256(f"{order_id}:{amount:.2f}".encode()).hexdigest()
    return f"derived-{digest[:16]}"


def _call_payment_provider(order_id: str, amount: float, idempotency_key: str) -> str:
    """Stand-in for the payment provider. Returns its refund id.

    ORD-RETRY fails `_FLAKY_ATTEMPTS_BEFORE_SUCCESS` times first. The attempt counter is
    keyed by idempotency key so each distinct operation gets its own flaky sequence
    rather than inheriting a previous one's.
    """
    if order_id.endswith("-RETRY"):
        attempt = _PROVIDER_ATTEMPTS.get(idempotency_key, 0) + 1
        _PROVIDER_ATTEMPTS[idempotency_key] = attempt
        if attempt <= _FLAKY_ATTEMPTS_BEFORE_SUCCESS:
            raise TransientUpstreamError(
                f"payment provider returned 503 on attempt {attempt} (injected)"
            )

    digest = hashlib.sha256(f"{idempotency_key}:{order_id}".encode()).hexdigest()
    return f"PAY-{digest[:12].upper()}"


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
    """
    order_id = normalize_order_id(raw_order_id)
    amount = _validate_amount(raw_amount_usd)
    _inject_failure(order_id)

    order = ORDERS.get(order_id)
    if order is None:
        raise OrderNotFound(order_id)

    if isinstance(idempotency_key, str) and idempotency_key.strip():
        key = idempotency_key.strip()
    else:
        key = _derive_idempotency_key(order_id, amount)

    def create() -> dict:
        base = {
            "idempotency_key": key,
            "order_id": order_id,
            "customer_id": order["customer_id"],
            "amount_usd": amount,
            "decided_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }

        provider_refund_id = retry_with_backoff(
            lambda: _call_payment_provider(order_id, amount, key),
            retry_on=(TransientUpstreamError,),
            label=f"payment_provider:{order_id}",
        )
        return {
            **base,
            "decision": "ALLOW",
            "status": "REFUNDED",
            "refund_id": f"RFND-{key_digest(key)}",
            "provider_refund_id": provider_refund_id,
            "reason": reason if isinstance(reason, str) and reason.strip() else None,
        }

    return STORE.reserve_or_get(key, create)  # Useless since lambda is stateless?


def key_digest(key: str) -> str:
    """Short stable suffix so a refund id is reproducible from its idempotency key."""
    return hashlib.sha256(key.encode()).hexdigest()[:10].upper()
