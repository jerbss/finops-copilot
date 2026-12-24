# ADR 0010: A model can ask for a write, but only a person can approve it

**Status:** Accepted ([#19](https://github.com/jerbss/finops-copilot/issues/19))

## Problem

Creating a ticket and retrying a failed notification have consequences. A model can misread a request, or follow an instruction hidden in a document. A confirmation it writes itself ("the user agreed") proves nothing.

## Decision

Every write takes three steps:

1. **Propose.** The caller sends the action and its exact arguments. Nothing happens except a pending request, valid for one hour.
2. **Decide.** A person sees those arguments and approves or denies them. An approval lasts ten minutes.
3. **Execute.** The caller repeats the arguments with the request ID. The effect and the used approval are committed in one transaction.

Tokens have a kind, `person` or `agent`. Only a person token can decide. The MCP server has no approval tool, and an agent token is refused by the approval command as well.

An approval is bound to the token that asked, the action and a hash of the arguments. It fails if any of them differs, if it expired or if it was used. A row lock and a unique key on `tickets.request_id` keep simultaneous attempts from creating two tickets.

Retrying a notification needs an admin to ask and an admin to approve. It reuses the [replay rules](0005-retries-and-replay.md), and the approver becomes the operator in that audit.

`action_audit` records each step, including refusals, and cannot be updated or deleted. It stores a hash of the arguments rather than their text, plus the request ID that links the steps.

## Alternatives

- **Let the client ask "are you sure?".** MCP clients may do this, but the server cannot tell whether a person answered.
- **Approve a type of action for a period.** Fewer interruptions. It would also approve arguments nobody saw.
- **Require two different people.** Stronger. Here an analyst may approve a request made with their own person token, which is still an explicit human act.

## Limits

A person token is a secret on that person's machine. Any program that can read it can approve as them, so never configure one in an agent. A stolen approval is limited to one known action. If the approver's token is revoked after approving, the approval still works until it expires. Triggers protect the audit from the application, not from a database administrator.
