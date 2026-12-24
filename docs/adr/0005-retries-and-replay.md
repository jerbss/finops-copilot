# ADR 0005: Bounded retries, dead-lettering and audited replay

**Status:** Accepted ([#12](https://github.com/jerbss/finops-copilot/issues/12))

## Problem

[ADR 0004](0004-inbox-worker.md) left a gap: an ERP outage kept an event pending forever, retried at a fixed interval, and nothing stopped an event that crashed every worker. Operators also had no safe way to retry a failure after fixing its cause: editing rows by hand leaves no record.

## Decision

**Count claims, not failures.** Each claim increments `attempts` in the same statement that takes the lease. A worker that dies mid-task still consumes an attempt, so a poisonous event reaches the limit instead of looping.

**Classify errors.** Timeouts, connection failures and unexpected HTTP responses from the ERP are transient: the event stays `pending` with `next_attempt_at` set and `last_error` recorded. Disagreements with the ERP record, a payment unknown to the ERP and ledger rejections are permanent: they go straight to `needs_review`.

**Back off with jitter.** Attempt *n* waits a random duration between half and all of `base × 2^(n−1)`, capped at five minutes. Defaults: 2-second base, 5 attempts. Jitter keeps workers that failed together from retrying together.

**Dead-letter at the limit.** When the final attempt fails, or a claim exceeds the limit, the event becomes `dead` with a message naming the attempt count and last error. Messages come from FinOps's own exception texts, not raw ERP bodies, and listings truncate them to 200 characters.

**Replay through one audited path.** `replay requeue` locks the event, checks the actor against the local `FINOPS_OPERATORS` list and only accepts `dead` or `needs_review` events. It resets attempts and writes an `inbox_replays` row with actor, reason, decision and previous state in the same transaction. Refusals are recorded too. A database trigger rejects updates and deletes on that table.

## Alternatives

- **Retry forever with a fixed delay:** hides persistent failures and hammers a recovering ERP.
- **Retry permanent errors:** a mismatch will not fix itself; retrying it only adds noise.
- **A separate dead-letter table:** moving rows complicates replay and loses the single history per event. A status value keeps one source of truth.

## Consequences and limits

The operator list is an allow-list, not authentication: anyone with shell and database access can type an allowed name or edit tables directly. The MCP path adds identity and approval ([ADR 0010](0010-human-approval.md)). This command remains for local operators. `last_error` is kept after a later success as a diagnostic trace. Retry timing relies on the database clock.
