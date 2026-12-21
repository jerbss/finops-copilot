# FinOps Copilot

[![CI](https://github.com/jerbss/finops-copilot/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/jerbss/finops-copilot/actions/workflows/ci.yml)

An accounts receivable assistant for finance teams investigating overdue invoices.

**Working today:** fetch a payment from a simulated ERP and import it into PostgreSQL without double-counting it. [Try the replay demo](#import-the-same-payment-twice) or inspect the [concurrency test](tests/test_ledger.py). Imports are manual. Webhooks, background synchronization and the AI assistant are not implemented yet.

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

Keep the ERP running. From a second terminal at the repository root, start a local PostgreSQL 17 database with Docker Compose. On first setup only, generate a password for this demo in the ignored `.env` file. The command refuses to overwrite an existing file. Keep it for the lifetime of the volume.

```sh
uv run --locked python -c "from pathlib import Path; import secrets; Path('.env').open('x').write('FINOPS_DB_PASSWORD='+secrets.token_hex(24)+chr(10))"
```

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

## Quality checks

[CI](.github/workflows/ci.yml) runs on every pull request and push to `main` with Python 3.13 and 3.14. To run the same checks locally with your selected Python version:

```sh
uv sync --locked
uv run --locked ruff format --check .
uv run --locked ruff check .
uv run --locked mypy --strict .
uv run --locked python -m pytest -q
```

Without `FINOPS_TEST_DB=1`, the PostgreSQL tests are skipped. For the full suite, start the database as above, then set `export FINOPS_TEST_DB=1` (Bash) or `$env:FINOPS_TEST_DB = '1'` (PowerShell) and run `uv run --locked python -m pytest -q`. Each database test migrates and removes a private schema. CI also runs `uv run --locked alembic check` to detect schema drift.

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

## Planned milestones

| Milestone | Evidence required before marking it complete |
| --- | --- |
| 1. Reliable ingestion · Python, FastAPI, PostgreSQL | Replay both examples concurrently and verify one payment in a database integration test. |
| 2. Failure recovery | Stop a worker mid-job, restore it and demonstrate recovery, bounded retries and manual replay. |
| 3. Policy retrieval · pgvector | Publish a labeled question set, retrieval results and examples of unsupported questions. |
| 4. Analyst assistant · LangGraph and MCP | Trace a disputed invoice from source records to a cited answer. Test denied actions and approval before ticket creation. |

**Scope:** simulated ERP, synthetic customer records and fictional policies. No money movement, live customer data or automated collections.
