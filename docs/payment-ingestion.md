# Payment ingestion: acceptance cases

These cases were written before the first milestone was implemented. Each now links to the automated PostgreSQL test that checks it. [Recorded end-to-end results](demo-v0.1.0.md).

## Contract assumptions

The simulated ERP is the only payment source. Each payment belongs to one invoice. Amounts are positive integers in Brazilian centavos. Partial payments are allowed. Refunds and corrections require different event types and are outside this contract.

Start each case with an open invoice `INV-1042` for BRL 125.00 and no payments. Let **A** be the [first notification](../examples/payment-received.json) and **B** the [second](../examples/payment-renotified.json).

| Input or failure | Expected observable result | Checked by |
| --- | --- | --- |
| Deliver A twice | One inbox event, one payment, zero outstanding balance. | [`test_retry_after_a_lost_acknowledgement_is_a_duplicate`](../tests/test_webhooks.py), [`test_concurrent_delivery[same-event]`](../tests/test_webhooks.py) |
| Deliver A and B concurrently | Two inbox events, one payment, zero outstanding balance. | [`test_concurrent_delivery[same-payment]`](../tests/test_webhooks.py), [`test_two_notifications_produce_one_payment`](../tests/test_worker.py), [`test_competing_workers_apply_each_event_once`](../tests/test_worker.py) |
| Deliver A, then B with a different amount | Preserve the original payment and flag a conflict for review. The worker compares each event with the ERP record first, so a disagreeing event is flagged before it reaches the ledger. | [`test_event_that_disagrees_with_erp_needs_review`](../tests/test_worker.py), [`test_ledger_rejection_preserves_the_original_payment`](../tests/test_worker.py) |
| Reuse A’s event ID with a changed invoice ID | Reject the conflicting payload and preserve the original event. | [`test_reused_event_id_with_changed_content_is_a_conflict`](../tests/test_webhooks.py) |
| Change A to 5,000 centavos and send a second distinct payment for 7,500 | Two payments on the same invoice, zero outstanding balance. | [`test_partial_payments_count_even_when_delivered_out_of_order`](../tests/test_worker.py), [`test_two_distinct_partial_payments_settle_one_invoice`](../tests/test_ledger.py) |
| Send a zero or fractional amount | Reject before scheduling work. | [`test_malformed_events_are_rejected_before_storage`](../tests/test_webhooks.py) |
| Lose the HTTP response after persisting A | Accept the retry without scheduling a second job. | [`test_retry_after_a_lost_acknowledgement_is_a_duplicate`](../tests/test_webhooks.py) |
| Crash after writing the payment but before committing the transaction | Roll back the payment and completion marker together. A retry can finish the job. | [`test_crash_between_payment_and_completion_commits_neither`](../tests/test_worker.py) |
| The ERP is unavailable while processing A | Retry with bounded backoff; after the limit, keep the event inspectable and replayable without a second payment. | [`test_transient_failures_are_retried_until_the_payment_applies`](../tests/test_recovery.py), [`test_exhausted_retries_dead_letter_with_a_safe_reason`](../tests/test_recovery.py), [`test_requeue_is_audited_and_applies_once`](../tests/test_recovery.py) |
| A never arrives | Reconciliation records the payment once; a late A is then a duplicate. | [`test_payment_without_a_webhook_is_recovered_once`](../tests/test_reconcile.py), [`test_late_webhook_after_reconciliation_is_a_duplicate`](../tests/test_reconcile.py) |

## How the tests verify it

The database tests run against real PostgreSQL in CI, each in a private schema. They inspect inbox rows, payment rows and invoice balances independently, because a balance clamped at zero could hide an extra payment. None of them call a real ERP or a model provider; the ERP is replaced by in-process fakes or the local simulator.
