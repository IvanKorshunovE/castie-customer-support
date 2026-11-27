# Tests

Self-contained scripts, no pytest and no AWS credentials. Each prints its checks and
exits non-zero on the first failure, so they work as both a local check and as the
evidence artefact for the graded scenarios.

| Script | Covers | Run with |
|---|---|---|
| `test_refund_idempotency.py` | Both idempotency layers and the four interruptions they absorb: replayed key, separate key, crash-after-payment, concurrent delivery. Plus backoff retries and the not-found DENY. | `python tests/test_refund_idempotency.py` |
| `test_order_lookup.py` | Order reads from DynamoDB, `Decimal` decoding, and each seeded `fault` reproducing its failure mode — including that an *unseeded* `-500` id is now merely not-found. | `python tests/test_order_lookup.py` |
| `test_idempotency_hook.py` | That the runtime — not the model — owns the refund idempotency key, against the real Strands hook registry. | `app/CastieCustomerSupport/.venv/bin/python tests/test_idempotency_hook.py` |

Both DynamoDB-backed suites run against `fake_dynamo.FakeTable`, which implements only
the conditional-write semantics the stores use, evaluated atomically as part of the write.
It is not a DynamoDB emulator: what is worth testing here is our ordering — reserve, pay,
record — not somebody else's query engine. The deployed path is exercised separately
against the real tables; see the retry scenario in `requests.http`.

Both import their order fixtures from `scripts/seed_orders.py` rather than restating them,
so a test can never pass against data the table does not actually hold.

`test_idempotency_hook.py` needs the runtime venv because it imports `strands`. It
deliberately uses the real `HookRegistry` rather than calling the hook directly, so a
change to the hook contract in a future Strands version fails here rather than in
production.
