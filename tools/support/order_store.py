"""Order records on DynamoDB.

Orders moved out of a module-level dict for the same reason refunds did: a fixture that
lives in the deployment package is not a system of record, and an assessment that claims
to look orders up should be able to show the lookup happening. A reviewer can now point
`aws dynamodb scan` at this table and see exactly what the agent is reading.

Read-only on purpose. Nothing in this project writes an order, so no target is granted
anything beyond `dynamodb:GetItem` -- seeding is an operator job, done out of band by
scripts/seed_orders.py.

Fault injection is data, not a naming convention
------------------------------------------------
The failure scenarios required by requirement 6 used to be driven by reserved id
suffixes: anything ending `-500` raised, anything ending `-TIMEOUT` slept. That worked,
but the catalogue of failure modes existed only inside an `if` statement. Now an order
carries an optional `fault` attribute and the reserved orders are seeded rows, so the
failure catalogue is queryable:

    aws dynamodb scan --table-name castie-orders \\
      --filter-expression "attribute_exists(fault)" --region eu-central-1

The behavioural difference, stated plainly: a fault now requires a seeded order. `ORD-500`
raises because the row says so, where before *any* id ending in `-500` would have. That
is a deliberate narrowing -- a declared fault is worth more than a magic string, and
"order not found" already covers the unseeded case.

The table handle is built lazily and never at import time, because every gateway target
bundles the whole of tools/support/ and `customer_handler` has no DynamoDB permission at
all. See idempotency_table.py, which does the same thing for the same reason.
"""

import os
from decimal import Decimal

import boto3

TABLE_NAME = os.environ.get("ORDERS_TABLE", "castie-orders")

# Values the `fault` attribute may take. An order with no `fault` behaves normally.
FAULT_HTTP_500 = "http_500"
FAULT_TIMEOUT = "timeout"
FAULT_TRANSIENT_PAYMENT = "transient_payment"

KNOWN_FAULTS = frozenset({FAULT_HTTP_500, FAULT_TIMEOUT, FAULT_TRANSIENT_PAYMENT})

_table = None


def table():
    """The orders table, created on first use and reused for the container's life."""
    global _table
    if _table is None:
        _table = boto3.resource("dynamodb").Table(TABLE_NAME)
    return _table


def _plain(value):
    """Convert DynamoDB's `Decimal` numbers back into JSON-serialisable Python numbers.

    The resource API hands every number back as `Decimal`, which `json.dumps` refuses --
    and these records go straight out as a tool response. Integral values become `int`
    so a count does not come back as `24.0`.
    """
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    return value


def get_order(order_id: str) -> dict | None:
    """The order record, or None when there is no such order.

    None rather than an exception: "no such order" is a business outcome the agent has to
    relay, and this module should not decide how that is spelled. backend.get_order owns
    that translation.
    """
    item = table().get_item(Key={"order_id": order_id}).get("Item")
    return _plain(item) if item is not None else None
