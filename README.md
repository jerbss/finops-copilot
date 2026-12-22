# FinOps Copilot

[![CI](https://github.com/jerbss/finops-copilot/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/jerbss/finops-copilot/actions/workflows/ci.yml)

An accounts receivable assistant for finance teams investigating overdue invoices.

**Working today:** a simulated ERP sends signed payment webhooks; FinOps stores each one durably, verifies it against the ERP and applies it to a PostgreSQL ledger without double-counting. [Send a signed notification](#receive-a-signed-payment-notification), then [apply it](#apply-pending-events-to-the-ledger). Automatic retries with backoff, dead-letter replay, reconciliation and the AI assistant are not implemented yet.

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

Then start a local PostgreSQL 17 database with Docker Compose:

```sh
docker compose up -d --wait db
uv run --locked alembic upgrade head
uv run --locked python -m sync_payment seed-demo
uv run --locked python -m sync_payment import PAY-731
uv run --locked python -m sync_payment import PAY-731
```

On a fresh database the seed creates a customer and an open invoice, not a payment. The first import reports `inserted`, the next `duplicate`. Both report `balance_minor: 0`. Verify the actual number of rows, not just the balance:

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
| ERP unavailable or timing out | Stays `pending`, retried after the lease | Unchanged |

Events marked `needs_review` are not retried. Bounded retries and audited manual replay are [planned](https://github.com/jerbss/finops-copilot/issues/12).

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

These are **release targets**, not shipped versions. Each milestone links to its live GitHub issues. A release requires the evidence below, not just a closed task list.

| Target | Milestone | What a reviewer should be able to verify |
| --- | --- | --- |
| `v0.1.0` | [M1 — Reliable ERP Integration](https://github.com/jerbss/finops-copilot/milestone/1) | Replay two notifications for one payment, recover from an outage and reconcile a missed webhook without double counting. |
| `v0.2.0` | [M2 — Policy retrieval with citations](https://github.com/jerbss/finops-copilot/milestone/2) | Verify an answer against a dated policy section, or see an explicit refusal when no evidence applies. |
| `v0.2.0` | [M3 — Permissioned MCP tools](https://github.com/jerbss/finops-copilot/milestone/3) | Query a disputed invoice from a separate MCP client. Confirm that unauthorized writes are denied. |
| `v0.2.0` | [M4 — Analyst assistant with LangGraph](https://github.com/jerbss/finops-copilot/milestone/4) | Trace a reminder decision to the ledger and policy. Cancel or approve a ticket without creating duplicates. |
| `v1.0.0` | [M5 — Evaluation and observability](https://github.com/jerbss/finops-copilot/milestone/5) | Reproduce a 50-case evaluation and inspect redacted traces for failed cases. |
| `v1.0.0` | [M6 — Analyst workspace](https://github.com/jerbss/finops-copilot/milestone/6) | Investigate the invoice, check sync health and approve a ticket in the browser. |
| `v1.0.0` | [M7 — Reproducible portfolio release](https://github.com/jerbss/finops-copilot/milestone/7) | Run the demo from a clean checkout and inspect the architecture, evaluation report and limitations. |

**Issue views:** [Backlog](https://github.com/jerbss/finops-copilot/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22status%3Abacklog%22) · [Ready](https://github.com/jerbss/finops-copilot/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22status%3Aready%22) · [In progress](https://github.com/jerbss/finops-copilot/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22status%3Ain-progress%22) · [In review](https://github.com/jerbss/finops-copilot/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22status%3Ain-review%22) · [Done](https://github.com/jerbss/finops-copilot/issues?q=is%3Aissue%20is%3Aclosed%20reason%3Acompleted)

[Trace a payment through the code](docs/engineering-guide.md) · [Browse milestones](https://github.com/jerbss/finops-copilot/milestones)

**Scope:** simulated ERP, synthetic customer records and fictional policies. No money movement, live customer data or automated collections.