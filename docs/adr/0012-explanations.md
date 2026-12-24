# ADR 0012: Facts and limits decide first, and the model can only be more careful

**Status:** Accepted ([#21](https://github.com/jerbss/finops-copilot/issues/21))

## Problem

"Can we send another reminder for `INV-1051`?" depends on facts (is it paid, disputed, confirmed?), on numbers (how many reminders, how long ago) and on the wording of a rule. In the first run with a real model, it cited the wrong section and approved a reminder seven days after the last one. The policy requires ten. The answer read well and was wrong.

## Decision

The conclusion has three layers, in this order:

1. **Facts.** An unconfirmed balance leads to `reconcile_first`. A paid invoice or an open dispute leads to `do_not_proceed`. If the invoice, the contact history or the policy could not be checked, nothing is recommended. No model is asked.
2. **Limits.** Waiting periods, maximum counts and the formal notice are checked in code. The numbers sit next to the rule in the policy file, one set per version, and a test compares them with the text. The rules needed for an action are always loaded, whatever the search returns.
3. **Wording.** Only if nothing above blocks the action does the model read the rules. It may still say no or "unclear". It cannot turn a block into a yes.

Then the reply is checked. Every record ID, section ID and amount in it must appear in the evidence or in the question, and an answer about a rule must cite one. If the check fails, the text is withheld, not corrected.

The model never works out dates or amounts. It receives "days since the last reminder: 18" and "BRL 90.00".

The answer lists its sources: record IDs, and policy sections with version and file. It also carries the time the records last matched the ERP.

## Alternatives

- **A better prompt or a larger model.** Both may reduce the error. Neither lets a reviewer verify that it cannot happen.
- **Only code, no model.** Enough for the two actions with numeric limits. It would not answer "may I text a customer at 8 pm?" from the text of a rule.

## What was observed

With Qwen3-8B on local hardware, 16 trial questions covered permissions, general rules, records and unsupported topics. The first version gave the expected result in 12. With limits in code and general answers for questions without an ID, it gave 15. The last one was also a refusal, reached by another path. These questions shaped the design, so they show progress and not accuracy.

Answers that need the model take 13 to 26 seconds on that machine. Answers settled by facts or limits take about three.

## Limits

The check covers IDs, amounts and citations. It does not prove that a sentence follows from the rule it cites. Counts and dates in the text are not compared. Numeric limits exist for reminders and suspension only; other actions depend on the model after the fact checks. Changing a policy number means changing it in two places, which the test enforces.
