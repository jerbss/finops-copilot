# Trace a payment through FinOps

**Question:** If the ERP says `PAY-731` was received twice, why is there only one payment on `INV-1042`?

Start with the [replay demo](../README.md#import-the-same-payment-twice). It imports the same payment twice **manually**. It does not simulate webhook delivery. Use a fresh local database for the first-import case; an existing payment should already return `duplicate`.

## Follow the data, in order

| Stop | Inspect | What to check |
| --- | --- | --- |
| 1. Source | [`erp.py` · `get_payment`](../erp.py) · [PR #2](https://github.com/jerbss/finops-copilot/pull/2) | The simulator has a payment, not the local invoice balance. Amounts are integer centavos. |
| 2. Network boundary | [`erp_client.py` · `fetch_payment`](../erp_client.py) · [PR #6](https://github.com/jerbss/finops-copilot/pull/6) | Compare `PAY-999` with an unavailable ERP. A missing record and a failed lookup mean different things. Neither proves a debt. |
| 3. Transaction | [`sync_payment.py` · `main`](../sync_payment.py) · [PR #9](https://github.com/jerbss/finops-copilot/pull/9) | The HTTP request finishes before the database transaction begins. An unavailable server must not leave an invoice locked. |
| 4. Storage | [`ledger.py` · `record_payment`](../ledger.py) · [initial migration](../migrations/versions/0001_create_receivables_ledger.py) | Locate the invoice lock, the payment primary key and the comparison on conflict. The balance comes from payment rows, not a second mutable counter. |
| 5. Evidence | [Integration tests](../tests/test_ledger.py) · [CI workflow](../.github/workflows/ci.yml) | Check the actual row count and amount after concurrent imports, not just the displayed balance. |

## Change one detail at a time

With [PostgreSQL running and database tests enabled](../README.md#quality-checks), run:

```sh
uv run --locked python -m pytest tests/test_ledger.py -v
```

| Change | Expected result | Test |
| --- | --- | --- |
| Deliver the identical payment concurrently | One insert, one duplicate, one stored payment | `test_concurrent_replay_applies_payment_once` |
| Keep the ID but change the amount | Conflict; original amount preserved | `test_conflicting_replay_is_not_a_duplicate` |
| Use different IDs for two partial payments | Both count toward the same invoice | `test_two_distinct_partial_payments_settle_one_invoice` |
| Roll back the first transaction | No payment survives the rollback; a subsequent import can succeed | `test_import_is_durable_and_caller_controls_rollback` |

Read [ADR 0002](adr/0002-ledger.md) for why the balance is derived. Then compare [ADR 0001](adr/0001-payment-identity.md): a notification ID identifies an event, not necessarily a new payment. The [webhook acceptance cases](payment-ingestion.md) describe the next boundary, not completed tests.

## Track the work

The [release roadmap](../README.md#roadmap) links to milestones and live issue filters. Use one status label on each open issue. Move it from `status:backlog` to `status:ready` after checking blockers, then to `status:in-progress` and `status:in-review` as work proceeds. The Done view uses issues closed as completed, not a second completion label. Status labels are maintained manually.

Keep prerequisites in GitHub’s **Blocked by** relationships. For each change, link the issue in the PR, include a reproducible failure case and record any non-obvious trade-off in a decision note. Never treat a planned release as published until its demo has been verified.
