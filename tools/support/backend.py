"""Mock support backend.

Stands in for the order-management, CRM and payment systems a production support
agent would call. Deliberately in-memory and dependency-free: what this project
demonstrates is the AgentCore wiring (Gateway -> Lambda -> Policy -> traces), not a CRM.

Reserved id suffixes drive the failure scenarios required by requirement 6, so each
failure mode is reproducible on demand and locatable in a trace.
"""

import time

MAX_REFUND_USD = 1000


class RecordNotFound(Exception):
    """Well-formed id, but no such record. A business outcome, not a fault."""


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
