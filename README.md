# CastieCustomerSupport

A production-like customer support agent on Amazon Bedrock AgentCore, built for the
"Production-Like Customer Support Agent" assessment. A Strands agent answers order,
customer and refund questions by calling business tools over MCP through an AgentCore
Gateway, with Cedar policy enforcement, durable refund idempotency, cross-session memory,
and CloudWatch/OTel traces for every call.

## Architecture

```mermaid
flowchart TB
    User["Customer (Cognito JWT)"] --> Runtime

    subgraph Runtime["AgentCore Runtime — Strands Agent (gpt-4.1)"]
        Hook["IdempotencyKeyInjector hook\nmints idempotency_key from toolUseId"]
    end

    Runtime <-->|read/write facts| Memory[("AgentCore Memory\nSEMANTIC · SUMMARIZATION\nUSER_PREFERENCE · EPISODIC")]
    Runtime -->|AgentCore Identity| OpenAI["OpenAI API key\n(no hardcoded secret)"]
    Runtime -->|MCP, bearer token forwarded| Gateway["AgentCore Gateway\n(CUSTOM_JWT)"]

    Gateway --> Policy{"Cedar Policy Engine\n(ENFORCE)"}
    Policy -->|permit| GetOrder["Lambda: GetOrderStatus"]
    Policy -->|permit| GetCustomer["Lambda: GetCustomerInfo"]
    Policy -->|"amount_usd ≤ 1000"| Refund["Lambda: RefundCustomer"]
    Policy -.->|"amount_usd greater than 1000 → DENY"| Blocked(["refund never reaches the Lambda"])

    GetOrder --> Orders[("DynamoDB\ncastie-orders")]
    Refund --> Orders
    Refund --> Ledger[("DynamoDB\ncastie-refund-idempotency\nop#… / pay#…")]
    Refund --> Provider["Mock payment provider\n(dedupes on idempotency_key)"]

    Runtime -. traces .-> CW["CloudWatch GenAI Observability"]
    Gateway -. traces .-> CW
```

Every business tool lives behind the Gateway as its own Lambda target — none are declared
inline in the agent — so a tool call can never bypass Cedar. The refund idempotency key
is minted server-side from the model's own `toolUseId` (see
`app/CastieCustomerSupport/agent_hooks/idempotency.py`), not supplied by the model, so a
prompt-injected retry cannot mint a fresh key to pay twice.

## Requirements coverage

| Requirement | Implementation |
|---|---|
| Runtime + Strands | `app/CastieCustomerSupport/main.py`, Strands `Agent` on AgentCore Runtime |
| Gateway + MCP | `agentcore/agentcore.json` → `agentCoreGateways[0]`, 3 Lambda targets, `mcp_client/client.py` |
| Memory | `CastieSharedMemory` (4 strategies) via `memory/session.py` |
| Identity / IAM | OpenAI key via AgentCore Identity (`model/load.py`); per-Lambda least-privilege IAM in `agentcore.json` |
| 2–3 business tools | `get_order_status`, `get_customer_info`, `refund_customer` |
| Observability | AgentCore Runtime + Gateway OTel (`enableOtel`, default on) → CloudWatch GenAI Observability |
| Error handling / retries | `tools/support/tool_runtime.py` — exponential backoff with jitter, bounded to the 30s Lambda timeout |
| Least privilege | `GetCustomerInfo` has no DynamoDB access; `GetOrderStatus` gets read-only; `RefundCustomer` gets the idempotency-ledger actions plus read |
| Policy + Cedar (optional) | `CastiePolicyEngine`, ENFORCE mode, attached to the gateway |

## Running it

```bash
export AWS_REGION=eu-central-1 AWS_DEFAULT_REGION=eu-central-1

# Local dev loop
agentcore dev --no-browser

# Deploy
agentcore deploy -y -v

# Seed the orders table (idempotent)
./app/CastieCustomerSupport/.venv/bin/python scripts/seed_orders.py

# Invoke
agentcore invoke "What can you do?"
```

Unit tests (no AWS credentials required, see `tests/README.md`):

```bash
python tests/test_order_lookup.py
python tests/test_refund_idempotency.py
app/CastieCustomerSupport/.venv/bin/python tests/test_idempotency_hook.py
```

Scenario requests against the deployed agent are in `requests.http` (Cognito login +
per-session invocations).

## Scenarios & evidence

Full evidence (REST requests, streamed responses, CloudWatch traces, DynamoDB console) is
in [`docs/evidence/CastieCustomerSupport_Key_Scenarios.pdf`](docs/evidence/CastieCustomerSupport_Key_Scenarios.pdf),
captured against the deployed agent on 2026-11-27, 18:03–18:24 UTC.

| # | Scenario | Result | Trace ID |
|---|---|---|---|
| 1 | Memory recalls a user fact in a brand-new session | PASS | `6b09c6d1…` / `6b09c807…` (sessions `…0f53` → `…0f54`) |
| 2 | Refund > $1,000 denied by Cedar before the Lambda runs | PASS | `6b09c6d10517ab8a632fa90b587343c2` |
| 3 | Refund ≤ $1,000 approved; idempotency key = tool-call ID, recorded in DynamoDB | PASS | `6b09c807162d976776e55c763db0f691` |
| 4 | Order status answered from DynamoDB via the Gateway → Lambda path | PASS | `6b09caaa2afba3e90909a9d33a6cd23a` |
| 5 | Downstream HTTP 500 contained — no internal detail reaches the user | PASS | `6b09cae44b8e58c71c19e37268ac9103` |

Case 2's trace shows the Cedar engine reporting "no policy applies to the request (denied
by default)" rather than an explicit amount check — see the note on that case in the PDF:
`ORD-900` also belongs to a different customer than the caller, so this run alone doesn't
isolate amount vs. ownership as the deciding condition. Case 3 (a permitted refund on the
caller's own order, under the limit) is what isolates the amount rule.

### Policy / security evidence

- Cedar policies (`AllowOrderLookup`, `AllowCustomerLookup`, `AllowRefundLimit`) are
  default-deny: a call that matches no `permit` statement is rejected before the Lambda
  is invoked (Case 2).
- Prompt injection cannot bypass the limit: the system prompt tells the model the limit
  is enforced externally, but the actual enforcement is Cedar's `amount_usd <= 1000`
  condition on the gateway — a crafted message can change what the model asks for, not
  what the policy allows.
- Retry does not duplicate a refund: `agent_hooks/idempotency.py` overwrites any
  model-supplied `idempotency_key` with the immutable `toolUseId`, and
  `tools/support/refund_store.py` + `payment_provider.py` give that key two independent
  durable dedup layers (tool-side ledger, provider-side ledger) so a replay is caught even
  if a container crashes between the payment and the ledger write.

### No secrets

`.env.local` (local OpenAI key for `agentcore dev`) is gitignored. The deployed OpenAI key
is fetched at runtime via AgentCore Identity (`requires_api_key`) — nothing is hardcoded.

## Known limitations

Scoped out deliberately given the assessment's timeline:

1. **Each Lambda target packages the whole `tools/support/` directory.** All three
   handlers (`order_handler.py`, `customer_handler.py`, `refund_handler.py`) ship with
   code none of them need — e.g. `GetCustomerInfo` carries the refund/idempotency modules
   it never imports. A cleaner split would package each target's own dependency subset
   (or split into separate top-level packages) so a Lambda's deployed code matches its
   actual IAM grant 1:1.
2. **Retry/backoff lives in the Lambda (`tool_runtime.retry_with_backoff`), not in the
   agent.** It works for the graded scenario, but an agent-side retry would let the model
   react to a tool failure (e.g. choose to re-check order state before retrying a refund)
   instead of the retry being opaque to it. Left in the Lambda because moving it changes
   where `agent_hooks/idempotency.py` needs to intercept.
3. **The customer store is a flat in-memory dict** (`backend.CUSTOMERS`) with no
   customer-to-order index — `get_order_status` and `get_customer_info` are both looked
   up by their own id, and nothing enforces that an order's `customer_id` actually
   resolves to a seeded customer. A real implementation would hold customers in their own
   table with orders as a foreign-keyed index, not a parallel fixture.

None of these affect the required scenarios — they're structural debt, not missing
behavior.
