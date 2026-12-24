"""Find the policy sections that answer a question on a given date, or refuse.

Usage: python -m policy_search "When do we send the first reminder?" [--as-of DATE]

Returns evidence, not an answer: section ID, version, excerpt and source file.
Exit code 0 means evidence was found, 3 means no policy applies.
"""

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from datetime import date

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

import ledger
from policy_index import Embedder, LocalEmbedder, policy_chunks

# Between the highest unsupported (0.680) and lowest supported (0.741) scores in
# evals/policy_questions.json for the default model. Another model needs its own.
CUTOFF = 0.71
LIMIT = 3
SECTION_ID = re.compile(r"\b[A-Z]{3}-[0-9]+\b")


class IndexNotReady(RuntimeError):
    """Nothing is indexed for this model, so absence of evidence means nothing."""


@dataclass(frozen=True)
class Evidence:
    section_id: str
    version: int
    heading: str
    excerpt: str
    source: str
    effective_from: date
    effective_to: date | None
    similarity: float | None
    cited_by: str | None = None


@dataclass(frozen=True)
class Result:
    question: str
    as_of: date
    evidence: tuple[Evidence, ...]
    reason: str | None


def _evidence(row: sa.Row[tuple[object, ...]], cited_by: str | None = None) -> Evidence:
    return Evidence(
        section_id=row.section_id,
        version=row.version,
        heading=row.heading,
        excerpt=row.text,
        source=row.source,
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        similarity=None if cited_by else round(float(row.similarity), 4),
        cited_by=cited_by,
    )


def search(
    engine: sa.Engine,
    embedder: Embedder,
    question: str,
    as_of: date,
    *,
    cutoff: float = CUTOFF,
    limit: int = LIMIT,
) -> Result:
    """Rank sections in effect on the date, then add any rule they cite by ID."""
    if not question.strip():
        raise ValueError("Ask a question")
    table = policy_chunks.c
    mine = table.model == embedder.model
    in_effect = sa.and_(
        table.effective_from <= as_of,
        sa.or_(table.effective_to.is_(None), table.effective_to >= as_of),
    )
    distance = table.embedding.cosine_distance(embedder.embed_query(question))
    with engine.connect() as conn:
        if not conn.scalar(sa.select(sa.exists().where(mine))):
            raise IndexNotReady(
                f"No policies indexed for {embedder.model}: run python -m policy_index"
            )
        rows = conn.execute(
            sa.select(policy_chunks, (1 - distance).label("similarity"))
            .where(mine, in_effect)
            .order_by(distance, table.chunk_id)
        ).all()
    if not rows:
        return Result(question, as_of, (), f"No policy was in effect on {as_of}")
    matches: dict[str, Evidence] = {}
    for row in rows:
        if row.similarity < cutoff or len(matches) == limit:
            break
        matches.setdefault(row.section_id, _evidence(row))
    if not matches:
        reason = "No policy section is close enough to this question"
        return Result(question, as_of, (), reason)
    first_chunk = {row.section_id: row for row in reversed(rows)}
    for match in list(matches.values()):
        for cited in SECTION_ID.findall(match.excerpt):
            if cited in first_chunk and cited not in matches:
                matches[cited] = _evidence(first_chunk[cited], match.section_id)
    return Result(question, as_of, tuple(matches.values()), None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("question")
    parser.add_argument("--as-of", type=date.fromisoformat, default=None)
    args = parser.parse_args(argv)
    try:
        result = search(
            ledger.database(),
            LocalEmbedder(),
            args.question,
            args.as_of or date.today(),
        )
    except SQLAlchemyError:
        print(
            "Database operation failed. Check PostgreSQL and migrations.",
            file=sys.stderr,
        )
        return 1
    except (ValueError, RuntimeError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(json.dumps(asdict(result), default=str, indent=2))
    return 0 if result.evidence else 3


if __name__ == "__main__":
    raise SystemExit(main())
