# ADR 0013: Pause for approval in a saved session, with access borrowed from the person

**Status:** Accepted ([#22](https://github.com/jerbss/finops-copilot/issues/22))

## Problem

A ticket waits for a person, who may answer in ten seconds or after lunch. The process may stop in between. The assistant also needs credentials to read records and create the ticket. If it had its own broad access, an analyst limited to one customer could reach the others by asking it.

## Decision

**Saved sessions.** The graph stops at a LangGraph interrupt and its state is saved in PostgreSQL. Any later process can resume it. Resuming carries no decision: the assistant asks the server what was decided. That makes every resume safe to repeat:

| State when resumed | Result |
| --- | --- |
| No decision yet | Keeps waiting |
| Denied | Ends, nothing created |
| Approved | Creates the ticket, once |
| Ticket already created, but the process stopped before saving that | Reports the existing ticket |
| Already finished | Shows the same answer |

**Borrowed access.** When a person opens a session, FinOps issues a temporary agent token with the same role and customers. It cannot approve, it cannot lend access again, and it ends with the person's token, when the program closes, or after eight hours. Approvals are tied to the person behind the token, so a new borrowed token can finish what an earlier one proposed.

**The decision never passes through the assistant.** The program records it with the person's own token.

**The ticket text is written by code**: one sentence of facts plus the analyst's own request. The person approves that exact text.

## Alternatives

- **Keep the process open while waiting.** Simpler, and a restart would lose the request.
- **Send "approved" with the resume.** Common in examples. Then whoever can resume a session can approve.
- **One service account for the assistant.** Fewer tokens, but it would need its own copy of every access rule.

## Limits

Saved sessions contain questions and evidence in clear text, without tokens. `python -m ask --forget` deletes one; nothing deletes old ones automatically. Sessions are separated by the person's name, so names must be unique. If the program is killed, its borrowed token stays valid until it expires or the person's token is revoked.
