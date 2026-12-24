# ADR 0008: Report an unconfirmed balance instead of guessing a debt

**Status:** Accepted ([#17](https://github.com/jerbss/finops-copilot/issues/17))

## Problem

An invoice with no recorded payment may be unpaid. It may also be paid, with the notification lost, waiting or failed. A screen or an assistant that shows both as "overdue" can lead an analyst to charge a customer who already paid.

## Decision

`invoice_case.get_case` returns two balances:

- `recorded_outstanding_minor`: the invoice total minus the payments in the ledger.
- `confirmed_outstanding_minor`: the same amount, or `null` when it cannot be trusted.

| Status | Meaning |
| --- | --- |
| `paid` | The recorded payments cover the total. Old synchronization data does not change this. |
| `open` | A balance remains, it is confirmed and the due date has not passed. |
| `overdue` | A balance remains, it is confirmed and the due date has passed. |
| `unconfirmed` | A balance is recorded, but at least one reason below applies. |

The reasons are explicit: `never_synced`, `sync_stale` (the last complete reconciliation is more than 24 hours old), `unapplied_notification` (a webhook for this invoice is pending, in review or dead) and `due_date_unknown`. The 24-hour limit matches section `COL-1` v2 of the collections policy. A failed reconciliation does not refresh the clock.

All parts of the case come from one read-only, repeatable-read transaction, so a payment recorded halfway through cannot produce a mixed picture. Days overdue follow the Brazilian calendar date, not UTC.

## Alternatives

- **A single balance with a warning next to it.** A consumer can ignore the warning. A `null` amount has to be handled.
- **Ask the ERP on every read.** Fresher, but every view would depend on ERP availability, and the ledger would no longer be the record being explained.

## Limits

Freshness covers the whole ledger, not one invoice. A reconciliation conflict is reported by the run but not linked to the invoice yet. Contacts and disputes are seeded; there is no screen to edit them.
