"""Shared handle for the refund idempotency table. One DynamoDB table backs both layers,
distinguished by key prefix: `op#<key>` (refund_store.py) and `pay#<key>`
(payment_provider.py) -- they share a lifecycle/TTL, and the second is only a stand-in
for what's Stripe's ledger in production.

Built lazily, never at import time: order_handler and customer_handler also import this
module via backend.py, and their execution roles have no DynamoDB permission.
"""

import os
import time

import boto3

# Default matches the table created by the deploy command (README); no env block on the
# Lambda's compute config, so this constant is the real contract.
TABLE_NAME = os.environ.get("REFUND_IDEMPOTENCY_TABLE", "castie-refund-idempotency")

RECORD_TTL_SECONDS = 24 * 60 * 60  # long enough for a realistic retry, not a permanent archive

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
    """True when `exc` is DynamoDB rejecting a write because its condition did not hold."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    return response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"
