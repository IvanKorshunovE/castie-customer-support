"""In-process stand-in for the refund idempotency table.

Implements only what the stores actually use: `attribute_not_exists(pk)`, an equality
test on `state`, and `lock_expires_at < :now`. It is deliberately not a DynamoDB
emulator -- a faithful one would be a lot of code testing somebody else's semantics,
whereas the thing worth testing here is our *ordering*: reserve, pay, record, and the
three ways that sequence can be interrupted.

`key_attr` lets the same fake stand in for both tables: the idempotency table is keyed on
`pk`, the orders table on `order_id`.

The conditions are evaluated the same way DynamoDB evaluates them -- atomically, as part
of the write -- so a test cannot accidentally pass because of a read-then-write race the
real table would have rejected.
"""

from botocore.exceptions import ClientError


class FakeTable:
    def __init__(self, key_attr: str = "pk"):
        self.key_attr = key_attr
        self.items: dict[str, dict] = {}

    def seed(self, records) -> "FakeTable":
        """Populate directly, bypassing conditions. Returns self so it chains."""
        for record in records:
            self.items[record[self.key_attr]] = dict(record)
        return self

    @staticmethod
    def _conditional_check_failed(operation: str):
        raise ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException",
                       "Message": "The conditional request failed"}},
            operation,
        )

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeNames=None,
                 ExpressionAttributeValues=None):
        pk = Item[self.key_attr]
        existing = self.items.get(pk)
        condition = ConditionExpression or ""
        values = ExpressionAttributeValues or {}

        if existing is None:
            if "attribute_not_exists(pk)" not in condition:
                self._conditional_check_failed("PutItem")
        else:
            lock_lapsed = (
                "lock_expires_at < :now" in condition
                and existing.get("state") == values.get(":reserved")
                and existing.get("lock_expires_at", 0) < values.get(":now", 0)
            )
            if not lock_lapsed:
                self._conditional_check_failed("PutItem")

        self.items[pk] = dict(Item)

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get(Key[self.key_attr])
        return {"Item": dict(item)} if item is not None else {}

    def update_item(self, Key, UpdateExpression, ConditionExpression=None,
                    ExpressionAttributeNames=None, ExpressionAttributeValues=None):
        item = self.items.get(Key[self.key_attr])
        values = ExpressionAttributeValues or {}
        if item is None or item.get("state") != values.get(":reserved"):
            self._conditional_check_failed("UpdateItem")
        item["state"] = values[":completed"]
        item["record_json"] = values[":record"]
        item["completed_at"] = values[":now"]
        item.pop("lock_expires_at", None)

    # -- helpers the tests read, not part of the DynamoDB surface ---------------
    def operations(self) -> list[str]:
        return sorted(k for k in self.items if k.startswith("op#"))

    def payments(self) -> list[str]:
        """Distinct payments the provider has actually made. The number that matters."""
        return sorted(k for k in self.items if k.startswith("pay#"))


class Checks:
    """Tiny assertion recorder, so one failure does not hide the rest."""

    def __init__(self):
        self.failures: list[str] = []

    def __call__(self, label: str, condition: bool, detail: str = "") -> None:
        print(f"  [{'PASS' if condition else 'FAIL'}] {label}"
              + (f"  -- {detail}" if detail else ""))
        if not condition:
            self.failures.append(label)

    def report(self) -> int:
        print()
        if self.failures:
            print(f"FAILURES ({len(self.failures)}): " + "; ".join(self.failures))
            return 1
        print("ALL CHECKS PASSED")
        return 0
