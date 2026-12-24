# ADR 0011: The model chooses sources and code enforces the limits

**Status:** Accepted ([#20](https://github.com/jerbss/finops-copilot/issues/20))

## Problem

Questions need different evidence. "How often can we send reminders?" needs a policy. "Is `INV-1053` paid?" needs a record. "Can we send a reminder for `INV-1053`?" needs the invoice, what was already sent and the rule. A model is good at telling these apart. It is less reliable at copying IDs, remembering every step or stopping.

## Decision

The assistant is a [LangGraph](https://docs.langchain.com/oss/python/langgraph/overview) graph with four steps: plan, resolve, gather and conclude.

| The model decides | Code decides |
| --- | --- |
| Whether the question is in scope | Which invoice or customer, using only IDs written in the question or kept from the same session |
| Which kinds of evidence it needs, from a list of six | Which tool each kind maps to |
| Whether it asks for permission to act on an invoice | That a permission question always checks the invoice, the contacts and the policy |
| How to phrase the policy question | Six lookups at most, one retry when there is no answer, none after a refusal |

The plan has no field for an ID, so the model cannot invent one. Two invoices in one question are not guessed; the assistant asks about one at a time.

**Records come through MCP** with an agent token, as for any outside client. The assistant gets no special access.

**Any model.** [`llm.py`](../../llm.py) uses the OpenAI-compatible API that hosted providers and local servers share. Replies must match a JSON schema, with one retry. Three settings change the model. An API key is never sent over plain HTTP to another machine.

## Alternatives

- **An agent loop where the model picks the next tool until it is done.** More flexible for open-ended work. Here the kinds of question are known, and a fixed plan is easier to test and to bound.
- **Keywords instead of a model.** Cheap, but "should we keep chasing them?" contains none of the expected words.

## What the first run showed

With Qwen3-8B on a consumer GPU (RX 580, 8 GB), planning takes two to three seconds. The first prompt chose the right sources in 10 of 14 trial questions. It wrote a policy question but forgot to request the policy in several permission questions. Moving that rule into code and describing the policies better brought it to 13 of 14. These questions were used for tuning, so this is not an accuracy claim. [#24](https://github.com/jerbss/finops-copilot/issues/24) measures it on unseen cases.

## Limits

The assistant works in English, like its embedding model. It remembers only the last invoice and customer of a session. A hosted model would receive the question and the evidence, which is acceptable only because the data is fictional.
