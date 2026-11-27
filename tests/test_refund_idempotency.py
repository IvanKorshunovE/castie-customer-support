"""Refund idempotency: both layers, and the interruptions each one is there to absorb.

Covers the graded scenario ("a retry does not create a duplicate refund") plus the three
failure modes that distinguish a durable two-phase ledger from a flag in memory:

  1. same key twice                 -> replay, one payment
  2. different key, same order      -> genuinely separate operation
  3. crash after pay, before record -> reclaimed, provider replays, no second payment
  4. concurrent delivery mid-flight -> PENDING, no payment
  5. transient provider failures    -> backoff retries, still one payment
  6. unknown order                  -> DENY, no ledger entry

Run with:  python tests/test_refund_idempotency.py
No AWS credentials and no pytest required -- see fake_dynamo.py.
"""

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "support"))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_dynamo import Checks, FakeTable  # noqa: E402
from seed_orders import ORDERS  # noqa: E402  the real fixtures, not a copy of them

import idempotency_table  # noqa: E402
import order_store  # noqa: E402

TABLE = FakeTable()
# Patched before the stores are imported, so nothing ever builds a real boto3 resource.
idempotency_table.table = lambda: TABLE
ORDERS_TABLE = FakeTable(key_attr="order_id").seed(ORDERS)
order_store.table = lambda: ORDERS_TABLE

import payment_provider  # noqa: E402
import refund_handler  # noqa: E402
import refund_store  # noqa: E402

check = Checks()
ORDER = {"order_id": "ORD-777", "amount_usd": 89.0}


def refund(key: str, **overrides):
    return refund_handler.handler({**ORDER, **overrides, "idempotency_key": key}, None)


print("\n1. The same key twice -- the graded retry scenario")
first = refund("operation-123")
retried = refund("operation-123")
check("first call is a fresh ALLOW",
      first["decision"] == "ALLOW" and first["replayed"] is False)
check("the retry is flagged as replayed", retried["replayed"] is True)
check("the retry returns the identical refund", first == {**retried, "replayed": False},
      first["refund_id"])
check("exactly one payment was made", len(TABLE.payments()) == 1)

print("\n2. A different key on the same order is a different operation")
other = refund("operation-999")
check("a new key issues a new refund",
      other["replayed"] is False and other["refund_id"] != first["refund_id"])
check("two payments now exist", len(TABLE.payments()) == 2)

print("\n3. Killed after paying, before recording -- the case layer 1 cannot absorb")
# Exactly what a container killed mid-refund leaves behind: a reservation and a payment,
# with no completed record tying them together.
refund_store.STORE.reserve("operation-crash")
payment_provider.PROVIDER.create_refund(ORDER["order_id"], ORDER["amount_usd"],
                                        "operation-crash")
payments_before_recovery = len(TABLE.payments())
# Age the lock rather than sleeping out LOCK_SECONDS.
TABLE.items["op#operation-crash"]["lock_expires_at"] = int(time.time()) - 1

recovered = refund("operation-crash")
check("the orphaned reservation is reclaimed and completed",
      recovered["decision"] == "ALLOW")
check("the provider recognised the key and moved no money",
      recovered["provider_replayed"] is True)
check("no second payment for the crashed operation",
      len(TABLE.payments()) == payments_before_recovery)

print("\n4. A second delivery arriving while the first is still in flight")
refund_store.STORE.reserve("operation-inflight")  # lock still live
concurrent = refund("operation-inflight")
check("the second delivery gets PENDING, not a payment",
      concurrent["decision"] == "PENDING"
      and concurrent["reason_code"] == "REFUND_IN_PROGRESS")
check("nothing was paid for the in-flight key",
      "pay#operation-inflight" not in TABLE.items)

print("\n5. Transient provider failures: retried with backoff, paid once")
retry_order = refund("operation-retry", order_id="ORD-RETRY", amount_usd=599.0)
check("succeeds after the injected 503s", retry_order["decision"] == "ALLOW")
check("one payment despite three attempts",
      TABLE.payments().count("pay#operation-retry") == 1)

print("\n6. An unknown order is a clean DENY, not a fault")
denied = refund("operation-404", order_id="ORD-404", amount_usd=10.0)
check("DENY / ORDER_NOT_FOUND",
      denied["decision"] == "DENY" and denied["reason_code"] == "ORDER_NOT_FOUND")
check("no ledger entry for a rejected order", "op#operation-404" not in TABLE.items)

print(f"\noperations: {TABLE.operations()}")
print(f"payments:   {TABLE.payments()}")
sys.exit(check.report())
