# FinOps Copilot

[![CI](https://github.com/jerbss/finops-copilot/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/jerbss/finops-copilot/actions/workflows/ci.yml)

An accounts receivable assistant for finance teams investigating overdue invoices.

**v0.2.0 — an assistant that shows its evidence.** Ask whether a reminder is justified. FinOps checks the invoice, the payments, what was already sent and the policy in effect, then answers with its sources or declines. It can prepare a ticket, but only a person can approve it. **[See a recorded session](docs/demo-v0.2.0.md)** · [run the ledger demo in one command](#run-the-v010-scenario).

Underneath is a PostgreSQL ledger that survives duplicate, late and missing payment notifications from a simulated ERP ([v0.1.0](docs/demo-v0.1.0.md)). All data is fictional.

## Ask the assistant

After the [first setup](#import-the-same-payment-twice), load the cases and policies:

```sh
uv run --locked alembic upgrade head
uv run --locked python -m demo_cases
uv run --locked python -m policy_index
```

[Choose a model](docs/model-setup.md); a local one needs no API key. With the ERP simulator running, run `python -m reconcile` once. Then start the tools server and leave it open:

```sh
uv run --locked uvicorn mcp_server:app_from_env --factory --host 127.0.0.1 --port 8770
```

In another terminal, create your token (shown once) and ask:

```sh
uv run --locked python -m access issue --name your-name --role analyst --kind person
uv run --locked python -m ask "Can we send another reminder for INV-1051?"
uv run --locked python -m ask "Open a ticket for INV-1053: no formal notice is on record." --session ticket
```

How an answer is built, in this order:

1. The model chooses which kinds of evidence the question needs. [IDs and limits stay in code](docs/adr/0011-assistant.md).
2. Lookups go through the [MCP server](#let-an-ai-agent-look-things-up) with your own role and customers.
3. [Facts and numeric limits decide first](docs/adr/0012-explanations.md). The model can be more careful than they are, never less.
4. An answer that names anything outside the evidence is withheld.
5. A ticket [waits for your approval](docs/adr/0013-pause-and-borrowed-access.md), even across restarts.

## Run the v0.1.0 scenario

With Docker running and [`uv`](https://docs.astral.sh/uv/) installed, from the repository root:

```sh
uv run --locked python -m init_env
docker compose up -d --wait db
uv run --locked python -m demo
```

The demo creates a temporary PostgreSQL schema, starts the ERP simulator and webhook receiver on free local ports, and runs three situations: the same payment notified twice, an ERP outage during processing, and two payments whose webhooks were never sent. It prints each observed result and drops the schema. [Output recorded for v0.1.0](docs/demo-v0.1.0.md). The sections below run each piece by hand.

## Run the simulator

With `uv` installed, run from the repository root:

```sh
uv run --locked uvicorn erp:app --host 127.0.0.1 --port 8765
```

Open [interactive API docs](http://127.0.0.1:8765/docs) and try `GET /payments/{payment_id}`. `PAY-731` returns 12,500 centavos for invoice `INV-1042`. Try `PAY-999` for a missing record (404) or `731` for an invalid ID (422). Data is read-only and held in memory.

## Look up a payment from FinOps

Leave the simulator running. In a second terminal, run:

```sh
uv run --locked python -m erp_client PAY-731
```

The [client](erp_client.py) makes one HTTP request to the simulator on `127.0.0.1:8765` (override with `--port`). It validates the returned ID, invoice, integer amount and currency before printing JSON. Network operations have a five-second timeout per phase. There are no automatic retries.

| Try | Result | Exit code |
| --- | --- | --- |
| `PAY-731` | Payment for `INV-1042`, 12,500 centavos | `0` |
| `PAY-999` | No matching payment (HTTP 404) | `3` |
| `731` | Invalid ID, rejected before any request | `2` |
| Stop the simulator and repeat `PAY-731` | ERP unavailable | `1` |

Only successful lookups write to stdout. Timeouts, unexpected HTTP responses and invalid payment data also exit with `1` and report the problem on stderr. A failed lookup does not establish that an invoice is unpaid.

## Import the same payment twice

Keep the ERP running. From a second terminal at the repository root, create the local secrets once. The command writes missing values to the ignored `.env` file and never overwrites existing ones; keep the database password for the lifetime of the volume.

```sh
uv run --locked python -m init_env
```

Then start a local PostgreSQL 17 database with Docker Compose. If you already ran v0.1.0, [move its data first](docs/adr/0007-policy-index.md#moving-a-v010-database); the new image uses a new volume.

```sh
docker compose up -d --wait db
uv run --locked alembic upgrade head
uv run --locked python -m sync_payment seed-demo
uv run --locked python -m sync_payment import PAY-731
uv run --locked python -m sync_payment import PAY-731
```

On a fresh database the seed creates a customer and three open invoices (`INV-1042`, `INV-1043`, `INV-1044`), not payments. The first import reports `inserted`, the next `duplicate`. Both report `balance_minor: 0`. Verify the actual number of rows, not just the balance:

```sh
docker compose exec -T db psql -U finops -d finops -c "SELECT payment_id, count(*), sum(amount_minor) FROM payments WHERE payment_id = 'PAY-731' GROUP BY payment_id;"
```

Expect one row for `PAY-731` totaling 12,500 centavos. `docker compose stop db` stops PostgreSQL without deleting the volume. Start it again with `docker compose up -d --wait db` and repeat the query to check persistence. The database listens only on `127.0.0.1:55432`.

A repeated payment ID with different data is a conflict, not a correction. The import also rejects missing invoices and overpayments. [How the ledger handles concurrent writes](docs/adr/0002-ledger.md).

## Receive a signed payment notification

With PostgreSQL running and migrations applied, start the webhook receiver:

```sh
uv run --locked uvicorn webhooks:app_from_env --factory --host 127.0.0.1 --port 8766
```

In another terminal, deliver the [first notification](examples/payment-received.json) twice, then the [second notification](examples/payment-renotified.json) for the same payment:

```sh
uv run --locked python -m send_webhook examples/payment-received.json
uv run --locked python -m send_webhook examples/payment-received.json
uv run --locked python -m send_webhook examples/payment-renotified.json
```

Expect `202 accepted`, `200 duplicate`, then `202 accepted`. Two events are now pending in the inbox, both for `PAY-731`; the ledger is unchanged until the [worker applies them](#apply-pending-events-to-the-ledger).

```sh
docker compose exec -T db psql -U finops -d finops -c "SELECT event_id, payment_id, received_at FROM inbox_events ORDER BY event_id;"
```

The [receiver](webhooks.py) authenticates before parsing and commits before acknowledging. [Why HMAC over the raw body](docs/adr/0003-webhook-authentication.md).

| Request | Response | Stored |
| --- | --- | --- |
| New, correctly signed event | `202 accepted` | One pending event |
| Same event ID and content again | `200 duplicate` | Nothing new |
| Same event ID, different content | `409` | Original preserved |
| Missing or wrong signature, or timestamp more than 5 minutes off | `401` | Nothing |
| Signed but invalid event (amount, currency, extra fields) | `422` | Nothing |
| Body over 16 KiB | `413` | Nothing |
| Database unavailable | `503` with `Retry-After` | Nothing; the sender should retry |

## Apply pending events to the ledger

With the ERP simulator still running, process the inbox:

```sh
uv run --locked python -m worker
```

On a fresh database seeded with `seed-demo`, the two notifications above print:

```json
{"event_id": "EVT-901", "status": "processed", "outcome": "inserted", "detail": null}
{"event_id": "EVT-902", "status": "processed", "outcome": "duplicate", "detail": null}
```

Running the worker again prints nothing. `PAY-731` has one row of 12,500 centavos. Add `--watch` to keep polling. The [worker](worker.py) claims one event at a time and re-fetches the payment from the ERP before writing. A worker that stops mid-task leaves a lease that expires after 30 seconds. [Claiming, verification and atomic completion](docs/adr/0004-inbox-worker.md).

| Situation | Event status | Ledger |
| --- | --- | --- |
| ERP confirms the event | `processed` · `inserted` or `duplicate` | One row per `payment_id` |
| ERP has different invoice, amount or currency | `needs_review` | Unchanged |
| ERP has no record of the payment | `needs_review` | Unchanged |
| Ledger rejects it (unknown invoice, overpayment, payment ID conflict) | `needs_review` | Unchanged |
| ERP unavailable, timing out or returning `5xx` | Stays `pending`; retried with backoff, then `dead` after 5 attempts | Unchanged |

`needs_review` and `dead` events are not retried automatically. An operator can [requeue them](#recover-from-an-erp-outage).

## Recover from an ERP outage

Allow yourself to requeue failed events (once; the name is stored in `.env`), then keep a worker running with a short backoff so the demo is quick:

```sh
uv run --locked python -m init_env --operator your-name
uv run --locked python -m worker --watch --backoff 1
```

In another terminal, make the ERP fail the next two lookups (`"mode": "timeout"` delays them past the client timeout instead), then deliver a notification for an unprocessed event:

```sh
curl -X POST http://127.0.0.1:8765/simulate/outage -H "Content-Type: application/json" -d '{"remaining": 2}'
uv run --locked python -m send_webhook examples/payment-received.json
```

On a fresh database the worker prints `deferred` for attempts 1 and 2 (`ERP returned HTTP 503`), then `processed` · `inserted` on attempt 3. Each retry waits between half and all of 1, 2, 4… times the base backoff, capped at 5 minutes. State lives in PostgreSQL, so stopping and restarting the worker between attempts changes nothing.

Use `--max-attempts 2` with a two-lookup outage to see an event dead-letter. Then:

```sh
uv run --locked python -m replay list
uv run --locked python -m replay requeue EVT-902 --actor your-name --reason "ERP restored after the outage"
```

`list` shows `dead` and `needs_review` events with their last error. `requeue` returns one of them to `pending` and resets its attempts. Every request, granted or refused, is written to the append-only `inbox_replays` table with the actor, reason and previous state. Names not in `FINOPS_OPERATORS` are refused (exit code `2`), and processed events cannot be requeued. Replaying an event for a payment already in the ledger yields `duplicate`, not a second payment. [Retry policy and replay trade-offs](docs/adr/0005-retries-and-replay.md).

## Reconcile against the ERP

Webhooks can be lost entirely. With the ERP simulator running and the demo invoices seeded:

```sh
uv run --locked python -m reconcile
```

The [reconciler](reconcile.py) reads every ERP payment page by page (`GET /payments?after=…&limit=…`) and applies each one through the same idempotent ledger. It prints one line per finding that is not a duplicate, then a summary. With only the v0.1.0 invoices seeded and `PAY-731` already in the ledger, the observed output was:

```json
{"payment_id": "PAY-740", "result": "inserted", "detail": null}
{"payment_id": "PAY-741", "result": "inserted", "detail": null}
{"payment_id": "PAY-750", "result": "inserted", "detail": null}
{"payment_id": "PAY-760", "result": "rejected", "detail": "Unknown invoice: sync invoice data first"}
{"payment_id": "PAY-770", "result": "rejected", "detail": "Unknown invoice: sync invoice data first"}
{"payment_id": "PAY-780", "result": "rejected", "detail": "Unknown invoice: sync invoice data first"}
{"run_id": 1, "status": "completed", "scanned": 7, "inserted": 3, "duplicate": 1, "conflict": 0, "rejected": 3, "unknown_to_erp": [], "error": null}
```

A second run reports `inserted: 0, duplicate: 4`. The last three payments belong to invoices FinOps does not have yet, so they are rejected instead of creating them. The [next section](#investigate-a-disputed-invoice) adds two of those invoices; `PAY-760` stays unknown. Conflicting payment IDs are reported, never overwritten. Local payments the ERP does not list appear in `unknown_to_erp` (only after a complete scan). If the ERP fails mid-scan, the run is recorded as `failed` with exit code `1`; payments already applied stay applied, and the next run picks up the rest. Every run is stored in `reconciliation_runs`, so scheduling it periodically (cron, Task Scheduler) leaves an audit of when the ledger last matched the ERP. [Why a full idempotent scan](docs/adr/0006-reconciliation.md).

## Investigate a disputed invoice

Seed three more invoices, then look at one whose customer says it was already paid:

```sh
uv run --locked python -m demo_cases
uv run --locked python -m invoice_case INV-1052
```

If the last reconciliation is more than 24 hours old, the case is `unconfirmed`: BRL 180.00 is recorded as outstanding, but `confirmed_outstanding_minor` is `null`. Run `python -m reconcile` with the simulator on and look again. The ERP had the payment all along, and the invoice is now `paid`. After the same run, `INV-1051` shows a partial payment and `INV-1053` a confirmed overdue balance. [Why the balance can be unknown](docs/adr/0008-invoice-status.md).

## Let an AI agent look things up

[`mcp_server.py`](mcp_server.py) offers tools over the Model Context Protocol to read customers, invoices, payments, contacts and synchronization health. Every call checks the token, its role and the customers it covers. An agent never touches the database.

An agent can also propose a ticket or the retry of a failed notification. A person approves the exact request outside MCP, and the approval works once. [Follow a recorded session](docs/mcp-walkthrough.md), including the refused calls.

## How well does it work?

On 30 unseen questions, the assistant passed every check in 25 and gave no unsafe result. The five failures were cautious ones. The same run without the numeric checks approved a reminder that the policy forbids. [Every failure, the comparison and how to reproduce it](docs/evaluation-results.md).

## Quality checks

[CI](.github/workflows/ci.yml) runs on every pull request and push to `main` with Python 3.13 and 3.14. To run the same checks locally with your selected Python version:

```sh
uv sync --locked
uv run --locked ruff format --check .
uv run --locked ruff check .
uv run --locked mypy --strict .
uv run --locked python -m pytest -q
```

Without `FINOPS_TEST_DB=1`, the PostgreSQL tests are skipped; signature and validation tests still run. For the full suite, start the database as above, then set `export FINOPS_TEST_DB=1` (Bash) or `$env:FINOPS_TEST_DB = '1'` (PowerShell) and run `uv run --locked python -m pytest -q`. Each database test migrates and removes a private schema. CI also runs `uv run --locked alembic check` to detect schema drift.

## Should we send a reminder?

An analyst sees invoice `INV-1042` on the overdue list. The customer says they paid yesterday. The ERP sent a payment notification twice, but the local dashboard still shows an open balance.

The assistant should answer three separate questions:

| Question | Source of evidence | If evidence is missing |
| --- | --- | --- |
| Was the invoice paid? | ERP payment record and synchronization status | Flag the discrepancy and request reconciliation. |
| Is a reminder allowed? | Applicable policy, version and section | Show which rule could not be verified. |
| What can I do next? | Analyst permissions and explicit approval | Keep the session read-only. |

The first engineering problem is making one payment count once, even when delivery is repeated. A language model should never decide whether to post a payment.

## Read the policies

The [policy corpus](docs/policy-corpus.md) holds fictional collection, notification, dispute and refund rules with versions and effective dates, plus [reference questions](evals/policy_questions.json) labeled with the sections that answer them. Some questions have no answer on purpose. `python -m policy_index` [indexes every version](docs/policy-corpus.md#index-it) in pgvector with a local model, so it needs no API key. `python -m policy_search "question" --as-of 2026-07-01` returns the rule in effect on that date with its source, or says that none applies.

On questions it had never seen, the search placed the right rule in the top five 9 times out of 9, but its similarity cutoff refused only 1 of 4 unsupported questions. [Every miss is listed](docs/retrieval-baseline.md).

## Inspect the first contract

Compare the [original event](examples/payment-received.json) with a [second notification](examples/payment-renotified.json). The event IDs differ, but both describe payment `PAY-731`. Filtering only by event ID would miss this duplicate.

- [Payment event schema](contracts/payment-received.v1.schema.json) — required fields, identifiers and monetary units.
- [Acceptance cases](docs/payment-ingestion.md) — expected behavior under replay, conflicts and crashes.
- [Architecture decision](docs/adr/0001-payment-identity.md) — why delivery and payment need separate identities.

To check the example payloads locally with `uv` installed, run from the repository root:

```sh
uvx check-jsonschema --schemafile contracts/payment-received.v1.schema.json examples/payment-received.json examples/payment-renotified.json
```

This checks the shape of each message. It does not test database behavior or prove that a payment is applied only once.

## Roadmap

Each milestone links to its GitHub issues. A release requires the evidence below, not just a closed task list. **[v0.2.0 is released](https://github.com/jerbss/finops-copilot/releases/tag/v0.2.0)**; v1.0.0 rows are targets.

| Target | Milestone | What a reviewer should be able to verify |
| --- | --- | --- |
| [`v0.1.0`](https://github.com/jerbss/finops-copilot/releases/tag/v0.1.0) ✓ | [M1 — Reliable ERP Integration](https://github.com/jerbss/finops-copilot/milestone/1?closed=1) | Replay two notifications for one payment, recover from an outage and reconcile a missed webhook without double counting. |
| [`v0.2.0`](https://github.com/jerbss/finops-copilot/releases/tag/v0.2.0) ✓ | [M2 — Policy retrieval with citations](https://github.com/jerbss/finops-copilot/milestone/2?closed=1) | Verify an answer against a dated policy section, or see an explicit refusal when no evidence applies. |
| [`v0.2.0`](https://github.com/jerbss/finops-copilot/releases/tag/v0.2.0) ✓ | [M3 — Permissioned MCP tools](https://github.com/jerbss/finops-copilot/milestone/3?closed=1) | Query a disputed invoice from a separate MCP client. Confirm that unauthorized writes are denied. |
| [`v0.2.0`](https://github.com/jerbss/finops-copilot/releases/tag/v0.2.0) ✓ | [M4 — Analyst assistant with LangGraph](https://github.com/jerbss/finops-copilot/milestone/4?closed=1) | Trace a reminder decision to the ledger and policy. Cancel or approve a ticket without creating duplicates. |
| `v1.0.0` | [M5 — Evaluation and observability](https://github.com/jerbss/finops-copilot/milestone/5) | Reproduce a 50-case evaluation and inspect redacted traces for failed cases. |
| `v1.0.0` | [M6 — Analyst workspace](https://github.com/jerbss/finops-copilot/milestone/6) | Investigate the invoice, check sync health and approve a ticket in the browser. |
| `v1.0.0` | [M7 — Reproducible portfolio release](https://github.com/jerbss/finops-copilot/milestone/7) | Run the demo from a clean checkout and inspect the architecture, evaluation report and limitations. |

**Issue views:** [Backlog](https://github.com/jerbss/finops-copilot/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22status%3Abacklog%22) · [Ready](https://github.com/jerbss/finops-copilot/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22status%3Aready%22) · [In progress](https://github.com/jerbss/finops-copilot/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22status%3Ain-progress%22) · [In review](https://github.com/jerbss/finops-copilot/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22status%3Ain-review%22) · [Done](https://github.com/jerbss/finops-copilot/issues?q=is%3Aissue%20is%3Aclosed%20reason%3Acompleted)

[Trace a payment through the code](docs/engineering-guide.md) · [Browse milestones](https://github.com/jerbss/finops-copilot/milestones)

**Scope:** simulated ERP, synthetic customer records and fictional policies. No money movement, live customer data or automated collections.
