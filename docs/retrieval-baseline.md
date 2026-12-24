# Policy retrieval baseline

**Finding:** the search ranks the right rule well, but a similarity cutoff cannot decide whether that rule answers the question.

Measured on 2026-12-24 with `BAAI/bge-small-en-v1.5`, 12 sections in effect per date, and a cutoff of 0.71.

| Measure | Reference set | Unseen set |
| --- | ---: | ---: |
| Expected sections returned | 14/14 | 6/9 |
| Expected section ranked first | 14/14 | 6/9 |
| Expected sections in the top 5, ignoring the cutoff | 14/14 | 9/9 |
| Unsupported questions refused | 4/4 | 1/4 |

The [reference set](../evals/policy_questions.json) was used to choose the cutoff: it lies between the highest unsupported score (0.680) and the lowest supported score (0.741). A perfect score there is expected and proves little. The [unseen set](../evals/policy_questions_unseen.json) was written before its first run, with different wording and questions that resemble a policy without being covered by one. The cutoff was not changed afterwards.

These sets are small. One question moves the unseen result by 11 or 25 percentage points.

## Every miss on the unseen set

| Question | Expected | Returned |
| --- | --- | --- |
| U04 May I text a customer at 8 pm? | NTF-1 | Nothing |
| U06 A client is contesting a bill. Do we keep chasing them? | DSP-1 | Nothing |
| U08 Does the refund go back to the original card? | RFD-3 | RFD-1 |
| U10 Can the customer pay an overdue invoice in installments? | Refusal | DSP-1, DSP-2 |
| U11 How much is the late fee after the second reminder? | Refusal | COL-1, COL-2 |
| U13 Who pays the bank fee on a refund? | Refusal | RFD-2, RFD-3, RFD-1 |

In the first three, the right section was among the five closest and the cutoff removed it. In the last three, the topic matches but the policy does not answer the question. Raising the cutoff would fix the last group and worsen the first. Lowering it does the opposite.

## What this changes

[`policy_search.py`](../policy_search.py) stays a conservative lookup that always shows its source. The assistant ([#20](https://github.com/jerbss/finops-copilot/issues/20), [#21](https://github.com/jerbss/finops-copilot/issues/21)) should read the five closest sections in effect and decide whether one of them answers the question. The larger evaluation ([#23](https://github.com/jerbss/finops-copilot/issues/23), [#24](https://github.com/jerbss/finops-copilot/issues/24)) will test whether that decision is better than this baseline.

Because this unseen set has now been published and discussed, it can no longer serve as held-out data. #23 needs new questions.

## Reproduce

```sh
uv run --locked python -m policy_index
uv run --locked python -m eval_retrieval
uv run --locked python -m eval_retrieval --unseen
```

CI tests the date filter, refusals and scoring with a deterministic stand-in. It does not run the real model. Set `FINOPS_TEST_DB=1` and `FINOPS_TEST_MODEL=1` to include the reference set in the test suite.
