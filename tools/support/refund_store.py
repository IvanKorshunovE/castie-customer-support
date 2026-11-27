"""Durable idempotency ledger for refunds -- layer 1 of two (see payment_provider.py).

Two phases, not one: the decision can't be written until after the payment call, so a
crash in between would leave money moved with no record. The key is claimed (RESERVED)
before paying and filled in (COMPLETED) after; a second caller mid-flight gets
RefundInProgress, one after COMPLETED gets the stored record, and an owner that died is
reclaimable once its lock expires (safe because the provider is itself idempotent on the
same key). Both writes are conditional expressions, not read-then-write, to close the
same race. The record is stored as a JSON string so it round-trips byte-identical rather
than through Decimal.
"""

import json
import logging

from botocore.exceptions import ClientError

from idempotency_table import (
    is_conditional_check_failure,
    now_epoch,
    table,
    ttl_at,
)

logger = logging.getLogger()

# Longer than the gateway target's 30s timeout, short enough not to wedge a dead container's key.
LOCK_SECONDS = 120

RESERVED = "RESERVED"
COMPLETED = "COMPLETED"


class RefundInProgress(Exception):
    """Another live invocation holds this key's reservation. A state, not a fault."""


def _pk(key: str) -> str:
    return f"op#{key}"


class DynamoRefundStore:
    """Two-phase idempotency ledger over DynamoDB."""

    def reserve(self, key: str) -> dict | None:
        """Claim `key`. Returns None if claimed (caller must call provider then
        `complete`), the stored record if already COMPLETED, or raises
        RefundInProgress if another invocation holds it."""
        now = now_epoch()
        try:
            table().put_item(
                Item={
                    "pk": _pk(key),
                    "idempotency_key": key,
                    "state": RESERVED,
                    "reserved_at": now,
                    "lock_expires_at": now + LOCK_SECONDS,
                    "expires_at": ttl_at(now),
                },
                ConditionExpression=(
                    "attribute_not_exists(pk) OR "
                    "(#state = :reserved AND lock_expires_at < :now)"
                ),
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={":reserved": RESERVED, ":now": now},
            )
        except ClientError as exc:
            if not is_conditional_check_failure(exc):
                raise
            return self._existing(key)

        logger.info(json.dumps({"msg": "refund_reserved", "idempotency_key": key}))
        return None

    def _existing(self, key: str) -> dict:
        """Resolve a lost reservation race into either a replay or RefundInProgress."""
        item = table().get_item(Key={"pk": _pk(key)}, ConsistentRead=True).get("Item")

        if item is None:
            # Condition failed so an item existed a moment ago; treat the gap as in-flight.
            logger.warning(json.dumps({
                "msg": "refund_reservation_vanished", "idempotency_key": key,
            }))
            raise RefundInProgress(key)

        if item.get("state") == COMPLETED:
            logger.info(json.dumps({"msg": "refund_replayed", "idempotency_key": key}))
            return json.loads(item["record_json"])

        logger.warning(json.dumps({
            "msg": "refund_in_progress",
            "idempotency_key": key,
            "lock_expires_at": int(item.get("lock_expires_at", 0)),
        }))
        raise RefundInProgress(key)

    def complete(self, key: str, record: dict) -> None:
        """Record the finished decision. Conditional on still being RESERVED, so a
        lapsed-lock container can't overwrite the new owner's result."""
        try:
            table().update_item(
                Key={"pk": _pk(key)},
                UpdateExpression=(
                    "SET #state = :completed, record_json = :record, completed_at = :now "
                    "REMOVE lock_expires_at"
                ),
                ConditionExpression="#state = :reserved",
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={
                    ":completed": COMPLETED,
                    ":reserved": RESERVED,
                    ":record": json.dumps(record),
                    ":now": now_epoch(),
                },
            )
        except ClientError as exc:
            if not is_conditional_check_failure(exc):
                raise
            # Payment went through but this invocation no longer owns the record; the new
            # owner will replay the same provider refund off the same key.
            logger.error(json.dumps({
                "msg": "refund_complete_lost_reservation", "idempotency_key": key,
            }))
            raise RefundInProgress(key) from exc

        logger.info(json.dumps({"msg": "refund_completed", "idempotency_key": key}))


STORE = DynamoRefundStore()
