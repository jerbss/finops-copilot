# ADR 0004: Claim inbox events with leases; apply and complete in one transaction

**Status:** Accepted ([#11](https://github.com/jerbss/finops-copilot/issues/11))

## Problem

Several workers may run at once, and any of them can stop mid-task. Each inbox event must update the ledger at most once, and an abandoned event must not stay stuck. Workers also need to ask the ERP for the authoritative payment, which can be slow or unavailable.

## Decision

1. **Claim.** In a short transaction, select the oldest `pending` event whose lease is empty or expired using `FOR UPDATE SKIP LOCKED`. Write a random `claim_token` and `claimed_until = now() + 30 s`, then commit. Concurrent workers skip rows another worker is claiming.
2. **Verify outside a transaction.** Fetch the payment from the ERP. No row or invoice lock is held while waiting on the network ([ADR 0002](0002-ledger.md)).
3. **Complete atomically.** In one transaction, lock the event only if it is still `pending` with our token. Apply the ERP record through the ledger inside a savepoint, then mark the event `processed` (with outcome) or `needs_review` (with reason). The ledger row and completion commit together or not at all.

A stale worker whose lease was taken over finds a different token and stops (`lost_claim`). An unavailable ERP leaves the event `pending` and unclaimable until the lease delay passes.

## Alternatives

- **One long transaction holding the row lock** while calling the ERP: simpler crash recovery, but a slow ERP holds database connections and locks.
- **`status = 'processing'` without a lease:** a crashed worker leaves the event stuck until manual intervention.
- **A separate message broker:** adds infrastructure without removing the need for database idempotency.

## Consequences

ERP lookups are at least once: after a crash, another worker may fetch the same payment again. Writes remain at most once because the ledger enforces payment uniqueness and completion checks the token. Leases depend on the database clock only. Retry counts, backoff and dead-lettering are left to [#12](https://github.com/jerbss/finops-copilot/issues/12).
