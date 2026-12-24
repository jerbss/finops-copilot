"""Measure policy retrieval on labeled questions and print every miss.

Usage: python -m eval_retrieval [--unseen]

The reference set was used to choose the similarity cutoff, so its score is
optimistic. The unseen set was written afterwards and never used for tuning.
"""

import argparse
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

import ledger
from policy_corpus import (
    QUESTIONS,
    UNSEEN_QUESTIONS,
    Question,
    load_corpus,
    load_questions,
)
from policy_index import Embedder, LocalEmbedder
from policy_search import CUTOFF, LIMIT, IndexNotReady, search

Refs = Sequence[tuple[str, int]]


@dataclass(frozen=True)
class Miss:
    question: Question
    returned: Refs


@dataclass
class Score:
    answerable: int = 0
    found: int = 0
    first: int = 0
    top5: int = 0
    unanswerable: int = 0
    refused: int = 0
    misses: list[Miss] = field(default_factory=list)


def score(
    questions: Sequence[Question],
    results: Mapping[str, Refs],
    ranked: Mapping[str, Refs] | None = None,
) -> Score:
    """Found: every expected section, in the right version, was returned.

    ranked holds the five closest sections before the cutoff. Comparing both shows
    whether a miss comes from ranking or from the cutoff.
    """
    total = Score()
    for question in questions:
        returned = results[question.id]
        expected = {(ref.section_id, ref.version) for ref in question.expected}
        if expected:
            total.answerable += 1
            passed = expected <= set(returned)
            total.found += passed
            total.first += bool(returned) and returned[0] in expected
            total.top5 += expected <= set((ranked or results)[question.id])
        else:
            total.unanswerable += 1
            passed = not returned
            total.refused += passed
        if not passed:
            total.misses.append(Miss(question, returned))
    return total


def evaluate(
    engine: sa.Engine, embedder: Embedder, questions: Sequence[Question]
) -> Score:
    def refs(question: Question, cutoff: float = CUTOFF, limit: int = LIMIT) -> Refs:
        found = search(
            engine,
            embedder,
            question.question,
            question.as_of,
            cutoff=cutoff,
            limit=limit,
        ).evidence
        return [(e.section_id, e.version) for e in found]

    return score(
        questions,
        {q.id: refs(q) for q in questions},
        {q.id: refs(q, cutoff=-1, limit=5) for q in questions},
    )


def _names(refs: Refs) -> str:
    return ", ".join(f"{section} v{version}" for section, version in refs) or "nothing"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--unseen", action="store_true", help="Use the unseen set")
    args = parser.parse_args(argv)
    path = UNSEEN_QUESTIONS if args.unseen else QUESTIONS
    try:
        embedder = LocalEmbedder()
        result = evaluate(
            ledger.database(), embedder, load_questions(load_corpus(), path)
        )
    except SQLAlchemyError:
        print(
            "Database operation failed. Check PostgreSQL and migrations.",
            file=sys.stderr,
        )
        return 1
    except (IndexNotReady, ValueError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"{path.name} | {embedder.model} | cutoff {CUTOFF}")
    print(f"Expected sections found: {result.found}/{result.answerable}")
    print(f"Expected section ranked first: {result.first}/{result.answerable}")
    print(f"In the top 5 without the cutoff: {result.top5}/{result.answerable}")
    print(f"Unsupported questions refused: {result.refused}/{result.unanswerable}")
    for miss in result.misses:
        wanted = [(ref.section_id, ref.version) for ref in miss.question.expected]
        print(
            f"MISS {miss.question.id} {miss.question.question}"
            f" | expected {_names(wanted)} | returned {_names(miss.returned)}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
