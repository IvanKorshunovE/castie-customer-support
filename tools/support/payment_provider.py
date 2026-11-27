"""Mock payment provider -- layer 2 of two, standing in for Stripe. Honours an
idempotency key: the same key twice moves money once.

refund_store.py closes the ordinary retry cases but can't survive a container dying
*after* the payment and *before* its own record is written -- at that instant only the
provider knows money moved. Pushing the key out to it (as a real integration would) means
recovery no longer depends on our bookkeeping surviving the crash. Unlike refund_store.py
this needs only one conditional write, since the side effect and the record are the same
write; in production this table is the provider's, not ours.
"""

import hashlib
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


class TransientUpstreamError(RuntimeError):
    """The provider was briefly unavailable. Retryable."""


# Fails this many times before succeeding, so the backoff path (req. 5) is reproducible.
_FLAKY_ATTEMPTS_BEFORE_SUCCESS = 2

_ATTEMPTS: dict[str, int] = {}  # test scaffolding, process-local on purpose


def _pk(key: str) -> str:
    return f"pay#{key}"


def _refund_id(order_id: str, key: str) -> str:
    """Provider-side refund id. Derived so it is stable across replays of one key."""
    digest = hashlib.sha256(f"{key}:{order_id}".encode()).hexdigest()
    return f"PAY-{digest[:12].upper()}"


def _inject_transient_failure(key: str) -> None:
    attempt = _ATTEMPTS.get(key, 0) + 1
    _ATTEMPTS[key] = attempt
    if attempt <= _FLAKY_ATTEMPTS_BEFORE_SUCCESS:
        raise TransientUpstreamError(
            f"payment provider returned 503 on attempt {attempt} (injected)"
        )


class MockPaymentProvider:
    """A payment provider that deduplicates on `idempotency_key`."""

    def create_refund(
        self,
        order_id: str,
        amount_usd: float,
        idempotency_key: str,
        *,
        flaky: bool = False,
    ) -> tuple[str, bool]:
        """Refund `amount_usd` against `order_id`. Returns `(refund_id, cached)`; `cached`
        is True when the key was already charged, so no money moved on this call. `flaky`
        comes from the order's `fault` attribute, not decided here."""
        if flaky:
            _inject_transient_failure(idempotency_key)

        now = now_epoch()
        refund_id = _refund_id(order_id, idempotency_key)
        try:
            table().put_item(
                Item={
                    "pk": _pk(idempotency_key),
                    "idempotency_key": idempotency_key,
                    "order_id": order_id,
                    "amount_usd": str(amount_usd),
                    "provider_refund_id": refund_id,
                    "charged_at": now,
                    "expires_at": ttl_at(now),
                },
                ConditionExpression="attribute_not_exists(pk)",
            )
        except ClientError as exc:
            if not is_conditional_check_failure(exc):
                raise
            return self._cached(idempotency_key)

        logger.info(json.dumps({
            "msg": "provider_refund_charged",
            "idempotency_key": idempotency_key,
            "provider_refund_id": refund_id,
            "amount_usd": amount_usd,
        }))
        return refund_id, False

    def _cached(self, idempotency_key: str) -> tuple[str, bool]:
        item = table().get_item(
            Key={"pk": _pk(idempotency_key)}, ConsistentRead=True
        ).get("Item")
        if item is None:
            # Same reasoning as refund_store._existing: report as transient rather than
            # risk a double charge off an unexplained absence.
            raise TransientUpstreamError(
                f"provider ledger entry for {idempotency_key} vanished mid-read"
            )

        logger.warning(json.dumps({
            "msg": "provider_duplicate_detected",
            "idempotency_key": idempotency_key,
            "provider_refund_id": item["provider_refund_id"],
            "charged_at": int(item["charged_at"]),
        }))
        return item["provider_refund_id"], True


PROVIDER = MockPaymentProvider()
