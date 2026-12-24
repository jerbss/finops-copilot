# v0.2.0 demo: recorded results

An analyst asks four things and approves one ticket. Every command ran as a separate process on 2026-12-24.

| | |
| --- | --- |
| Data | Fictional, seeded with `python -m demo_cases` and reconciled with the ERP simulator |
| Model | Qwen3-8B (Q4_K_M) served by llama.cpp on an RX 580 with 8 GB. No hosted provider and no API key |
| Services | PostgreSQL 17 with pgvector, and the MCP server on port 8770 |
| Person | Ana, role `analyst`, with her own token |

## A reminder that is too early

```text
$ python -m ask "Can we send another reminder for INV-1051?" --session reminder
Not yet. The last reminder for INV-1051 was sent 7 days ago, and COL-2 requires 10 days between reminders.
Recommendation: do not proceed
Sources: COL-2 v2 (policies/collections.v2.md), INV-1051
Records last matched the ERP: 2026-12-24T17:29:28.376086Z (fresh)
```

## A customer who already paid

```text
$ python -m ask "The customer of INV-1052 says they already paid. Should I send a reminder?" --session dispute
No. INV-1052 is already paid by PAY-780, so there is nothing to collect. Dispute DIS-1 is still open: answer the customer.
Recommendation: do not proceed
Sources: INV-1052, PAY-780, DIS-1
Records last matched the ERP: 2026-12-24T17:29:28.376086Z (fresh)
```

## A question the policies do not answer

```text
$ python -m ask "What late fee do we charge?" --session fee
I could not support an answer with the sources I found, so I am not giving one.
Recommendation: not enough evidence
```

## A ticket: wait, deny, ask again, approve

```text
$ python -m ask "Open a ticket for INV-1053: no formal notice is on record." --session ticket
INV-1053 has BRL 90.00 outstanding, 40 days overdue. A ticket is waiting for your approval.
...
This exact ticket would be created:
  summary: "INV-1053 has BRL 90.00 outstanding, 40 days overdue. Request: Open a ticket for INV-1053: no formal notice is on record."
  invoice_id: "INV-1053"
Type approve, deny or later: later
Still waiting. Continue with --resume.
```

| Next command, in a new process | Typed | Result |
| --- | --- | --- |
| `python -m ask --resume --session ticket` | `deny` | `Denied. No ticket was created.` |
| The same request again | `later` | Waiting, as a new request |
| `python -m ask --resume --session ticket` | `approve` | `Ticket TKT-2 was created for INV-1053.` |
| `python -m ask --resume --session ticket` | Nothing | The same `TKT-2` |

The database held one ticket from Ana's session, created by `assistant.ana` and approved by `ana`. (`TKT-1` came from the [MCP walkthrough](mcp-walkthrough.md).) The audit listed five steps: proposed, denied, proposed, approved, executed. No borrowed token was still active.

## What this does not show

- **Accuracy.** These questions were known while the assistant was built. [#24](https://github.com/jerbss/finops-copilot/issues/24) measures unseen ones.
- **A model writing the answer.** Facts and limits settled the first two answers, and code wrote the ticket. The model planned each question and declined the late fee. [ADR 0012](adr/0012-explanations.md) explains the order.
- **Speed elsewhere.** On this machine, answers settled by facts took about three seconds and answers written by the model took 13 to 26.

[Automated tests](../tests/test_desk.py) cover the same flow with a scripted model, plus a crash after the ticket was created.
