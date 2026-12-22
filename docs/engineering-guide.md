# Trace a payment through FinOps

**Question:** If the ERP notifies `PAY-731` twice, the ERP is briefly down, and another payment's webhook never arrives, why does every invoice still end with the right balance and no duplicate payment?

Start by running the [v0.1.0 scenario](../README.md#run-the-v010-scenario) once and keep its output next to you ([recorded copy](demo-v0.1.0.md)). Then follow one payment through the code below.

## Follow the data, in order

| Stop | Inspect | What to check |
| --- | --- | --- |
| 1. Source | [`erp.py`](../erp.py) · `get_payment`, `list_payments`, `simulate_outage` · [PR #2](https://github.com/jerbss/finops-copilot/pull/2) | The simulator owns the payment record. Amounts are integer centavos. Outages are injected on purpose. |
| 2. Notification | [`webhooks.py`](../webhooks.py) · `verify`, `inbox_store` · [ADR 0003](adr/0003-webhook-authentication.md) · [PR #31](https://github.com/jerbss/finops-copilot/pull/31) | Authentication happens on the raw bytes before parsing. The response is sent only after the inbox row commits. The event ID, not the payment ID, decides `duplicate`. |
| 3. Verification | [`erp_client.py`](../erp_client.py) · `fetch_payment` · [PR #6](https://github.com/jerbss/finops-copilot/pull/6) | A missing record (`404`) and an unreachable ERP mean different things. Neither proves a debt. |
| 4. Processing | [`worker.py`](../worker.py) · `claim_next`, `process_next`, `complete` · [ADR 0004](adr/0004-inbox-worker.md) · [PR #32](https://github.com/jerbss/finops-copilot/pull/32) | Find the lease token, the network call made with no lock held, and the single transaction that writes the payment and closes the event. |
| 5. Storage | [`ledger.py`](../ledger.py) · `record_payment` · [ADR 0002](adr/0002-ledger.md) · [PR #9](https://github.com/jerbss/finops-copilot/pull/9) | The invoice lock, the payment primary key and the comparison on conflict. The balance comes from payment rows, not a mutable counter. |
| 6. Failure | [`worker.py`](../worker.py) · `RetryPolicy`, `retry_later` · [`replay.py`](../replay.py) · [ADR 0005](adr/0005-retries-and-replay.md) · [PR #33](https://github.com/jerbss/finops-copilot/pull/33) | Which errors are retried and which go to review; where attempts are counted; why the replay audit cannot be edited. |
| 7. Safety net | [`reconcile.py`](../reconcile.py) · `run`, `apply` · [ADR 0006](adr/0006-reconciliation.md) | Reconciliation reuses the same ledger function, so it cannot double-count what the worker already applied. Missing invoices are rejected, not created. |
| 8. Evidence | [Acceptance cases](payment-ingestion.md) · [CI workflow](../.github/workflows/ci.yml) | Each case links to the PostgreSQL test that checks it. CI runs them on Python 3.13 and 3.14. |

## Change one detail at a time

With [PostgreSQL running and database tests enabled](../README.md#quality-checks), each row below names a test you can run alone, for example `uv run --locked python -m pytest tests/test_worker.py -k crash -v`.

| Change | Expected result | Test |
| --- | --- | --- |
| Deliver the identical payment concurrently | One insert, one duplicate, one stored payment | `test_concurrent_replay_applies_payment_once` |
| Same payment, two different event IDs | Two inbox events, one payment | `test_two_notifications_produce_one_payment` |
| Keep the payment ID but change the amount | Conflict; original amount preserved | `test_ledger_rejection_preserves_the_original_payment` |
| Stop a worker between the ledger write and closing the event | Neither commits; the next worker finishes once | `test_crash_between_payment_and_completion_commits_neither` |
| The ERP keeps failing | Backoff, then `dead`; an audited requeue applies once | `test_exhausted_retries_dead_letter_with_a_safe_reason`, `test_requeue_is_audited_and_applies_once` |
| The webhook never arrives | Reconciliation inserts it; a late webhook is a duplicate | `test_late_webhook_after_reconciliation_is_a_duplicate` |
| Reconciliation and the worker race on one payment | Exactly one `inserted` across both | `test_reconciliation_and_webhook_processing_race_safely` |

## Track the work

The [release roadmap](../README.md#roadmap) links to milestones and live issue filters. Use one status label on each open issue. Move it from `status:backlog` to `status:ready` after checking blockers, then to `status:in-progress` and `status:in-review` as work proceeds. The Done view uses issues closed as completed, not a second completion label. Status labels are maintained manually.

Keep prerequisites in GitHub’s **Blocked by** relationships. For each change, link the issue in the PR, include a reproducible failure case and record any non-obvious trade-off in a decision note. Never treat a planned release as published until its demo has been verified.
