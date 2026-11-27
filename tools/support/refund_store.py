"""Durable idempotency ledger for refunds -- layer 1 of two.

A retried refund must return the *existing* decision rather than issue a second payment.
This module is what remembers the decision. It is deliberately not the only thing
standing between a retry and a double payment: see payment_provider.py for layer 2, and
the README for why one layer is provably not enough.

Why two phases
--------------
The obvious design is a single conditional write of the finished decision. It does not
work, because the decision cannot be written until the payment call has already happened:

    call provider  ->  <crash>  ->  write record

A container that dies in that window leaves money moved and no record of it, and the
retry starts from a clean slate. So the key is claimed *before* the payment call and the
result is filled in after:

    reserve (RESERVED)  ->  call provider  ->  complete (COMPLETED)

A second caller arriving mid-flight finds RESERVED and is told the refund is in progress
instead of being allowed to pay again. A caller arriving after COMPLETED gets the stored
record back. And a reservation whose owner died is reclaimable once its lock expires --
which is safe only because the provider is itself idempotent on the same key, so the
reclaiming attempt replays the original payment rather than making a new one.

Both writes are conditional expressions, not read-then-write. A `get` followed by a `put`
would leave exactly the race this module exists to close: two containers both reading
"absent" and both proceeding to pay.

The decision record is stored as a JSON string, not a DynamoDB map. Nothing queries
inside it, and a map would round-trip every number through `Decimal` -- which then has to
be unpicked again before the handler can return it as JSON. A string keeps the record
byte-identical to what the caller first received.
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

# How long a reservation stays the exclusive property of the container that took it.
# Comfortably longer than the gateway target's 30s timeout, so a Lambda that is merely
# slow never has its reservation stolen while it is still running; short enough that a
# container killed mid-refund does not wedge the key for an operator to clean up.
LOCK_SECONDS = 120

RESERVED = "RESERVED"
COMPLETED = "COMPLETED"


class RefundInProgress(Exception):
    """Another live invocation holds this key's reservation and has not finished yet.

    A real state, not a fault: the right answer is "wait and ask again", which is very
    different from "the refund failed" and must not be flattened into it.
    """


def _pk(key: str) -> str:
    return f"op#{key}"


class DynamoRefundStore:
    """Two-phase idempotency ledger over DynamoDB."""

    def reserve(self, key: str) -> dict | None:
        """Claim `key` for this invocation.

        Returns None when the claim succeeded and the caller now owns the operation --
        it must go on to call the provider and then `complete`. Returns the stored
        decision record when this key has already been completed, which is the replay
        the requirement asks for. Raises `RefundInProgress` when another invocation
        holds a live reservation.
        """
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
                # Claim the key if nobody holds it, or if the previous holder's lock has
                # lapsed. A COMPLETED item satisfies neither branch, so a finished refund
                # can never be overwritten by a retry.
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
        # Strongly consistent: the write we just lost to may be newer than an eventually
        # consistent read would show, and reading a stale "absent" here would send us
        # back round the loop for no reason.
        item = table().get_item(Key={"pk": _pk(key)}, ConsistentRead=True).get("Item")

        if item is None:
            # The condition failed, so an item existed a moment ago; it can only have
            # gone away by TTL expiry landing in between. Treat it as in-flight rather
            # than paying again on the strength of a gap we cannot explain.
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
        """Record the finished decision for a reservation this invocation owns.

        Conditional on the item still being RESERVED, so a container whose lock lapsed
        and was taken over cannot stamp its stale result over the new owner's.
        """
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
            # The payment went through but this invocation no longer owns the record.
            # Nothing is lost -- whoever owns it now will replay the same provider refund
            # off the same key -- but it is worth being loud, because it means a lock
            # lapsed while a refund was genuinely still running.
            logger.error(json.dumps({
                "msg": "refund_complete_lost_reservation", "idempotency_key": key,
            }))
            raise RefundInProgress(key) from exc

        logger.info(json.dumps({"msg": "refund_completed", "idempotency_key": key}))


STORE = DynamoRefundStore()
