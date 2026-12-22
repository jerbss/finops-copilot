# ADR 0006: Reconcile with a full, idempotent scan of ERP payments

**Status:** Accepted ([#13](https://github.com/jerbss/finops-copilot/issues/13))

## Problem

Retries ([ADR 0005](0005-retries-and-replay.md)) cover events that reached the inbox. A webhook that never arrived leaves no trace in FinOps, so the ledger can silently miss a payment. Conversely, a local payment the ERP does not know is a discrepancy worth surfacing.

## Decision

`python -m reconcile` pages through `GET /payments` with a keyset cursor (`after` = last payment ID, `limit` ≤ 100) and applies every ERP payment through `ledger.record_payment`, each in its own short transaction.

- The client rejects pages that do not advance or whose cursor does not match the last item, so a faulty ERP cannot cause an endless loop.
- Results are classified with typed ledger errors: `inserted`, `duplicate`, `conflict` (same payment ID, different data: original preserved) and `rejected` (unknown invoice or overpayment: nothing created).
- After a complete scan, local payment IDs absent from the ERP are listed as `unknown_to_erp`. After a failed scan this check is skipped, because absence would be meaningless.
- Each run writes a `reconciliation_runs` row with counts, status and error.

Webhook processing and reconciliation may apply the same payment concurrently. Both go through the invoice lock and the unique payment ID, so one reports `inserted` and the other `duplicate`.

## Alternatives

- **Incremental scan from a stored watermark:** cheaper for large ERPs, but correctness then depends on the ERP's ordering guarantees and on the checkpoint itself. A full scan is simple and self-healing at this scale; a watermark can be added later without changing the ledger.
- **Polling instead of webhooks:** adds latency to every payment. Webhooks stay the fast path; reconciliation is the safety net.

## Consequences

Each run reads every ERP payment, so cost grows with ERP history. A payment for an invoice FinOps has not synced is rejected rather than queued; invoice synchronization is out of scope for v0.1.0. Runs are not mutually exclusive; two concurrent scans are safe but wasteful.
