"""Mock support backend.

Stands in for the order-management, CRM and payment systems a production support
agent would call. Deliberately in-memory and dependency-free: what this project
demonstrates is the AgentCore wiring (Gateway -> Lambda -> Policy -> traces), not a CRM.

Reserved order ids drive the failure scenarios required by requirement 6, so each
failure mode is reproducible on demand and locatable in a trace.
"""

import time

MAX_REFUND_USD = 1000


class OrderNotFound(Exception):
    """Well-formed order id, but no such order. A business outcome, not a fault."""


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
    # High-value order. Exists now so P5 has something to attempt a >$1000 refund
    # against without inventing data later.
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


def normalize_order_id(raw: object) -> str:
    """'123', ' ord-123 ' -> 'ORD-123'. Raises ValueError on anything unusable."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("order_id must be a non-empty string")
    candidate = raw.strip().upper()
    return candidate if candidate.startswith("ORD-") else f"ORD-{candidate}"


def _inject_failure(order_id: str) -> None:
    """Reserved ids that reproduce the failure modes requirement 6 asks us to trace.

    ORD-404 needs no entry here -- it simply isn't in ORDERS, which is the
    graceful-degradation path rather than a fault.
    """
    if order_id == "ORD-500":
        raise RuntimeError("order-service responded HTTP 500 (injected)")
    if order_id == "ORD-TIMEOUT":
        time.sleep(120)  # exceeds the target's 30s timeout -> Lambda timeout


def get_order(raw_order_id: object) -> dict:
    order_id = normalize_order_id(raw_order_id)
    _inject_failure(order_id)
    order = ORDERS.get(order_id)
    if order is None:
        raise OrderNotFound(order_id)
    return dict(order)
