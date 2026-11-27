"""Shared handle for the refund idempotency table.

One DynamoDB table backs both idempotency layers, distinguished by a key prefix:

    op#<idempotency_key>    the tool's own ledger   -- see refund_store.py
    pay#<idempotency_key>   the mocked provider's   -- see payment_provider.py

Two layers in one table rather than two tables because they share a lifecycle and a TTL,
and because the second one only exists at all as a stand-in: in production the provider's
ledger is Stripe's, not ours.

The table handle is built lazily and never at import time. Every gateway target bundles
the whole of tools/support/, so `order_handler` and `customer_handler` also import this
module through backend.py -- and neither of their execution roles has a single DynamoDB
permission. A module-level `boto3.resource(...)` would be a latent failure in two Lambdas
that must never talk to this table.
"""

import os
import time

import boto3

# Overridable so a local test run can point at a scratch table. The default is the name
# created by the deploy command documented in the README; the gateway's Lambda compute
# config has no environment block, so the constant is the real contract.
TABLE_NAME = os.environ.get("REFUND_IDEMPOTENCY_TABLE", "castie-refund-idempotency")

# Records expire a day after they are written. Long enough that any realistic retry,
# webhook redelivery or human re-approval still finds its predecessor; short enough that
# the table does not become a permanent refund archive it was never meant to be.
RECORD_TTL_SECONDS = 24 * 60 * 60

_table = None


def table():
    """The idempotency table, created on first use and reused for the container's life."""
    global _table
    if _table is None:
        _table = boto3.resource("dynamodb").Table(TABLE_NAME)
    return _table


def now_epoch() -> int:
    return int(time.time())


def ttl_at(now: int) -> int:
    return now + RECORD_TTL_SECONDS


def is_conditional_check_failure(exc: Exception) -> bool:
    """True when `exc` is DynamoDB rejecting a write because its condition did not hold.

    Matched on the error code rather than by catching the typed exception off a client:
    the resource API used here does not expose `exceptions`, and reaching through
    `.meta.client` to get it buys nothing over reading the code.
    """
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    return response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"
