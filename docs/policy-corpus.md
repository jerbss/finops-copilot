# Policy corpus

These finance policies are fictional and written for this project. They are not legal guidance. They exist so the assistant can cite a rule, and so a reviewer can check whether the citation is right.

## How a rule is identified

Each file in [`policies/`](../policies) is one version of one document. Metadata between `+++` lines gives its document ID, topic, version and effective dates. Every `##` heading starts a section with a stable ID.

`COL-1` is always the rule about the first payment reminder. Its wording depends on the date:

| Review date | Version in effect | First reminder |
| --- | --- | --- |
| 2026-06-30 | [v1](../policies/collections.v1.md) | 5 days after the due date |
| 2026-07-01 | [v2](../policies/collections.v2.md) | 10 days after the due date, only with ERP data synchronized in the last 24 hours |

Both ends of an effective interval are inclusive. A file without `effective_to` is still in effect. Numeric limits are repeated in the metadata so code can check them; a [test](../tests/test_policies.py) keeps them equal to the text. To change a rule, close the current file's interval and add a new version. Do not edit a version that has already been in effect: past decisions refer to it.

## Reference questions

[`evals/policy_questions.json`](../evals/policy_questions.json) lists questions with a review date and the sections that answer them. They are labels written by hand, not model output.

- `Q01` and `Q02` ask the same question one day apart and expect different versions.
- `Q05` needs two sections from different documents.
- `Q15` to `Q18` have no answer in the corpus. Each states why, so a refusal can be checked too. `Q18` uses a date before any policy existed.

## What is checked

[`policy_corpus.py`](../policy_corpus.py) refuses to load the corpus if a version repeats, two versions of a section overlap, a section is empty or misplaced, or metadata is missing. It also rejects a reference question that points to a rule not in effect on its date. [Tests](../tests/test_policies.py) require every current section to have at least one question.

## Index it

With PostgreSQL running and migrations applied:

```sh
uv run --locked python -m policy_index
```

The first run downloads a 65 MB model and reports `"added": 15`. Run it again and it reports `"unchanged": 15` without embedding anything. [Why a local model and a separate schema](adr/0007-policy-index.md).

## Ask it

```sh
uv run --locked python -m policy_search "When should the first payment reminder be sent?" --as-of 2026-06-30
uv run --locked python -m policy_search "When should the first payment reminder be sent?" --as-of 2026-07-01
```

The first call returns `COL-1` v1 and the second returns v2, each with its excerpt and source file. A rule cited by another rule comes along: a question about suspension returns `COL-3` and the formal notice rule it depends on, `NTF-2`.

The command returns evidence, not advice. Exit code `3` means no evidence, and the output says whether nothing was close enough or no policy existed on that date. An empty index is an error (`1`), because it says nothing about the policies. [Measured hits and misses](retrieval-baseline.md).
