"""Orders come from DynamoDB, and each seeded fault reproduces its failure mode.

The failure scenarios requirement 6 asks to be traceable used to be driven by reserved id
suffixes. They are now declared in the `fault` attribute of a seeded order, so this suite
also pins the behavioural difference: a fault fires because a row says so, and an
unseeded id is simply not found.

Run with:  python tests/test_order_lookup.py
"""

import json
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "support"))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_dynamo import Checks, FakeTable  # noqa: E402
from seed_orders import ORDERS  # noqa: E402  the real fixtures, not a copy of them

import order_store  # noqa: E402

ORDERS_TABLE = FakeTable(key_attr="order_id").seed(ORDERS)
order_store.table = lambda: ORDERS_TABLE

import backend  # noqa: E402

check = Checks()

# `timeout` would otherwise sleep out the Lambda's budget for real. Recording the call
# instead of sleeping is the whole assertion: that the fault reaches `time.sleep` with a
# duration exceeding the target's 30s timeout.
slept: list[float] = []
backend.time.sleep = slept.append


print("\n1. A healthy order")
order = backend.get_order("ORD-123")
check("the delayed order comes back", order["status"] == "DELAYED")
check("the delay reason is carried", "Frankfurt" in order["delay_reason"])
check("Decimal is decoded to a JSON-serialisable number of the right value",
      type(order["total_usd"]) in (int, float) and order["total_usd"] == 249.0,
      f"{order['total_usd']!r}")
# The whole record has to survive json.dumps: it goes straight out as a tool response,
# and a stray Decimal anywhere in it is a 500 the agent can only apologise for.
check("the whole order round-trips through json.dumps",
      json.dumps(order) and json.loads(json.dumps(order))["order_id"] == "ORD-123")
check("the fault attribute never reaches the model", "fault" not in order)

print("\n2. Bare ids from a customer's sentence still resolve")
check("'123' normalizes to ORD-123", backend.get_order("123")["order_id"] == "ORD-123")
check("' ord-777 ' normalizes too",
      backend.get_order(" ord-777 ")["order_id"] == "ORD-777")

print("\n3. An unseeded order is not found")
try:
    backend.get_order("ORD-404")
    check("ORD-404 raises OrderNotFound", False, "no exception")
except backend.OrderNotFound as exc:
    check("ORD-404 raises OrderNotFound", str(exc) == "ORD-404")
# The narrowing introduced by moving faults into data: a suffix alone no longer injects.
try:
    backend.get_order("ORD-NOPE-500")
    check("an unseeded -500 id is merely not found", False, "no exception")
except backend.OrderNotFound:
    check("an unseeded -500 id is merely not found", True)
except RuntimeError:
    check("an unseeded -500 id is merely not found", False,
          "raised HTTP 500 -- suffix matching is still live somewhere")

print("\n4. fault=http_500")
try:
    backend.get_order("ORD-500")
    check("ORD-500 raises", False, "no exception")
except RuntimeError as exc:
    check("ORD-500 raises a fault, not a business outcome", "HTTP 500" in str(exc),
          str(exc))

print("\n5. fault=timeout")
slept.clear()
backend.get_order("ORD-TIMEOUT")
check("ORD-TIMEOUT sleeps past the 30s target timeout",
      slept == [120], f"slept={slept}")

print("\n6. fault=transient_payment is not applied on a plain lookup")
slept.clear()
retry_order = backend.get_order("ORD-RETRY")
check("ORD-RETRY looks up cleanly", retry_order["status"] == "DELIVERED")
check("and does not sleep", slept == [])

print("\n7. A mis-seeded fault fails loudly")
ORDERS_TABLE.seed([{
    "order_id": "ORD-BOGUS", "customer_id": "CUST-1001", "status": "DELIVERED",
    "total_usd": Decimal("1.00"), "fault": "not_a_real_fault",
}])
try:
    backend.get_order("ORD-BOGUS")
    check("an unknown fault value raises ValueError", False, "no exception")
except ValueError as exc:
    check("an unknown fault value raises ValueError", "unknown fault" in str(exc))

print("\n8. Customers are still fixtures, with suffix-driven faults")
check("CUST-1001 resolves", backend.get_customer("1001")["tier"] == "GOLD")
try:
    backend.get_customer("CUST-404")
    check("CUST-404 raises CustomerNotFound", False, "no exception")
except backend.CustomerNotFound:
    check("CUST-404 raises CustomerNotFound", True)
try:
    backend.get_customer("CUST-500")
    check("CUST-500 still injects an HTTP 500", False, "no exception")
except RuntimeError as exc:
    check("CUST-500 still injects an HTTP 500", "HTTP 500" in str(exc))

sys.exit(check.report())
