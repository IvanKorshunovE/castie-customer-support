"""Mock payment provider -- layer 2 of two, and the one that actually guarantees once.

Stands in for Stripe. The only behaviour modelled in any depth is the one that matters
here: a provider that honours an idempotency key. Send the same key twice and the second
call does not move money, it returns the first call's result.

Why this layer is the decisive one
----------------------------------
refund_store.py closes the ordinary cases -- a double-click, a redelivered call, two
concurrent containers. What it cannot close on its own is a container dying *after* the
payment and *before* its own record is written. At that instant the only system that
knows money moved is the provider. So the key is pushed out to it, and recovery stops
depending on our bookkeeping surviving the crash:

    attempt 1: reserve -> POST /refunds (key K) -> money moves -> <container killed>
    attempt 2: reclaim  -> POST /refunds (key K) -> provider replies "already done"

A real integration gets this by passing `idempotency_key` to the provider's API. There is
no real API here, so the mock has to own a ledger to have the property worth modelling --
and that ledger is durable for the same reason: a process-local set would forget across
the very cold start this layer exists to survive. In production this table does not exist
on our side at all; it is the provider's.

Note the asymmetry with refund_store.py: the provider needs only *one* conditional write,
not two, because its side effect and its record are the same write. Ours cannot be,
because our side effect is a network call to somebody else.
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


# A flaky operation fails this many times before succeeding, so the exponential-backoff
# path in tool_runtime.retry_with_backoff is reproducible on demand (requirement 5).
# Which operations are flaky is decided by the caller, not here -- see `create_refund`.
_FLAKY_ATTEMPTS_BEFORE_SUCCESS = 2

# Attempt counter for the injected flakiness only. Deliberately process-local: it is test
# scaffolding, not state, and all the retries it drives happen inside one invocation.
_ATTEMPTS: dict[str, int] = {}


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
        """Refund `amount_usd` against `order_id`. Returns `(refund_id, cached)`.

        `cached` is True when this key had already been charged, meaning no money moved
        on this call. It is the evidence that the backstop fired, and it is carried all
        the way out to the tool response rather than being swallowed here.

        `flaky` asks for the injected 503s that exercise the backoff path. The caller
        passes it from the order's `fault` attribute: a provider has no business knowing
        which order ids are reserved for testing, and keeping that knowledge out of here
        is what lets the fault live in the orders table instead of in this module.
        """
        if flaky:
            _inject_transient_failure(idempotency_key)

        now = now_epoch()
        refund_id = _refund_id(order_id, idempotency_key)
        try:
            # The charge and its record are one atomic write, so there is no window in
            # which money has moved and the provider does not know it.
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
            # Same reasoning as refund_store._existing: the condition failed, so the key
            # was charged; a missing item can only be TTL expiry landing in the gap.
            # Reporting it as transient gets the caller a retry rather than a double
            # charge off an unexplained absence.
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
