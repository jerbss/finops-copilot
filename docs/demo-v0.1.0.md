# v0.1.0 demo: recorded results

This is the unedited output of `uv run --locked python -m demo`, recorded before tagging v0.1.0.

| | |
| --- | --- |
| Commit | `9b334ba` (feat/reconciliation, merged as part of [#13](https://github.com/jerbss/finops-copilot/issues/13)) |
| Recorded | 2026-12-22 02:21 UTC, Windows 11 |
| Runtime | Python 3.14.9, PostgreSQL 17.12 (Docker Compose) |
| Database | Temporary schema created by the demo, migrated from empty, seeded and dropped afterwards |
| Data | Synthetic only. No real ERP, customer or model provider is involved. |

```text
1. Duplicate delivery of one payment (PAY-731)
   EVT-901: HTTP 202 accepted
   EVT-901: HTTP 200 duplicate
   EVT-902: HTTP 202 accepted
   worker EVT-901: processed / inserted
   worker EVT-902: processed / duplicate
2. ERP fails the next two lookups (PAY-750)
   EVT-950: HTTP 202 accepted
   attempt 1: deferred ERP returned HTTP 503
   attempt 2: deferred ERP returned HTTP 503
   attempt 3: processed inserted
3. Webhooks never sent for PAY-740 and PAY-741: reconcile, page size 2
   PAY-740: inserted
   PAY-741: inserted
   PAY-760: rejected: Unknown invoice: sync invoice data first
   summary: scanned 5, inserted 2, duplicate 2, conflict 0, rejected 1
Ledger: 4 payments; outstanding centavos {'INV-1042': 0, 'INV-1043': 0, 'INV-1044': 0}
```

The simulator gained two payments after this release ([#17](https://github.com/jerbss/finops-copilot/issues/17)). A run on the current code scans 7 payments and rejects 3.

## What each section shows

1. **Duplicate delivery.** The same event is acknowledged once and then reported as a duplicate. A second event ID for the same payment is accepted into the inbox, but the worker applies the payment only once.
2. **Temporary outage.** The ERP answers `503` twice. The event stays pending with backoff between attempts and is applied on the third attempt. Nothing is written while the ERP cannot confirm the payment.
3. **Missed webhooks.** Reconciliation reads the ERP in pages of two and inserts the two payments that never produced a notification. `PAY-731` and `PAY-750` are already in the ledger, so they count as duplicates. `PAY-760` belongs to an invoice FinOps does not know, so it is rejected rather than invented.

All three invoices end with an outstanding balance of zero and exactly four payment rows: no payment was lost or counted twice.

## What this run does not show

- Dead-lettering and audited replay are not part of the scripted demo. They are covered by [automated tests](../tests/test_recovery.py) and the [manual walkthrough](../README.md#recover-from-an-erp-outage).
- The demo runs every component in one process on one machine. It does not measure throughput or behavior across hosts.
- Each worker step runs on demand, not as a long-running service.

The same scenario runs in CI as [`test_demo_runs_end_to_end`](../tests/test_reconcile.py) on Python 3.13 and 3.14.
