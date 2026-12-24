"""Index the policy corpus in pgvector.

Usage: python -m policy_index

Safe to repeat: only new or changed text is embedded, and chunks that left the
corpus are removed. Every version is indexed; retrieval filters by date.
"""

import argparse
import hashlib
import json
import sys
import textwrap
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

import sqlalchemy as sa
from pgvector.sqlalchemy import VECTOR
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

import ledger
from policy_corpus import PolicyError, Section, load_corpus

DEFAULT_MODEL = "BAAI/bge-small-en-v1.5"
DIMENSIONS = 384
MAX_CHARS = 1200
MODEL_CACHE = Path(__file__).resolve().parent / ".cache" / "models"

policy_chunks = sa.Table(
    "policy_chunks",
    ledger.metadata,
    sa.Column("chunk_id", sa.Text, primary_key=True),
    sa.Column("model", sa.Text, primary_key=True),
    sa.Column("section_id", sa.Text, nullable=False),
    sa.Column("version", sa.Integer, nullable=False),
    sa.Column("topic", sa.Text, nullable=False),
    sa.Column("heading", sa.Text, nullable=False),
    sa.Column("text", sa.Text, nullable=False),
    sa.Column("source", sa.Text, nullable=False),
    sa.Column("effective_from", sa.Date, nullable=False),
    sa.Column("effective_to", sa.Date),
    sa.Column("content_hash", sa.Text, nullable=False),
    sa.Column("embedding", VECTOR(DIMENSIONS), nullable=False),
    sa.Column(
        "indexed_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    ),
    sa.CheckConstraint("version > 0", name="policy_version_positive"),
    sa.CheckConstraint(
        "effective_to IS NULL OR effective_to >= effective_from",
        name="policy_interval_ordered",
    ),
)


class Embedder(Protocol):
    @property
    def model(self) -> str: ...

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class LocalEmbedder:
    """Runs on this machine. Downloads the model once, then works offline."""

    def __init__(self, model: str = DEFAULT_MODEL) -> None:
        from fastembed import TextEmbedding

        self.model = model
        self._embedding = TextEmbedding(model_name=model, cache_dir=str(MODEL_CACHE))

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [v.tolist() for v in self._embedding.passage_embed(list(texts))]

    def embed_query(self, text: str) -> list[float]:
        [vector] = [v.tolist() for v in self._embedding.query_embed(text)]
        return list(vector)


@dataclass(frozen=True)
class Report:
    model: str
    added: int
    updated: int
    unchanged: int
    removed: int


def split(text: str) -> list[str]:
    """Whole paragraphs up to MAX_CHARS. Most sections fit in a single chunk."""
    pieces = [
        piece
        for paragraph in text.split("\n\n")
        for piece in (
            [paragraph]
            if len(paragraph) <= MAX_CHARS
            else textwrap.wrap(paragraph, MAX_CHARS)
        )
    ]
    chunks: list[str] = []
    for piece in pieces:
        if chunks and len(chunks[-1]) + 2 + len(piece) <= MAX_CHARS:
            chunks[-1] += "\n\n" + piece
        else:
            chunks.append(piece)
    return chunks


def _rows(corpus: Sequence[Section]) -> dict[str, dict[str, object]]:
    rows: dict[str, dict[str, object]] = {}
    for section in corpus:
        for number, text in enumerate(split(section.text), start=1):
            row: dict[str, object] = {
                "section_id": section.section_id,
                "version": section.version,
                "topic": section.topic,
                "heading": section.heading,
                "text": text,
                "source": section.source,
                "effective_from": section.effective_from,
                "effective_to": section.effective_to,
            }
            content = json.dumps([section.document_title, row], default=str)
            row["content_hash"] = hashlib.sha256(content.encode()).hexdigest()
            chunk_id = f"{section.section_id}@v{section.version}#{number}"
            rows[chunk_id] = row
    return rows


def index(engine: sa.Engine, corpus: Sequence[Section], embedder: Embedder) -> Report:
    """Bring this model's chunks in line with the corpus, all or nothing."""
    rows = _rows(corpus)
    mine = policy_chunks.c.model == embedder.model
    with engine.connect() as conn:
        known = {
            row.chunk_id: row.content_hash
            for row in conn.execute(
                sa.select(policy_chunks.c.chunk_id, policy_chunks.c.content_hash).where(
                    mine
                )
            )
        }
    stale = [cid for cid, row in rows.items() if known.get(cid) != row["content_hash"]]
    # Embedding is slow, so it happens before the write transaction starts.
    vectors = (
        embedder.embed_documents(
            [f"{rows[cid]['heading']}\n{rows[cid]['text']}" for cid in stale]
        )
        if stale
        else []
    )
    if len(vectors) != len(stale) or any(len(v) != DIMENSIONS for v in vectors):
        raise ValueError(f"{embedder.model} must return {DIMENSIONS} values per text")
    with engine.begin() as conn:
        for chunk_id, vector in zip(stale, vectors, strict=True):
            values = {**rows[chunk_id], "embedding": vector}
            conn.execute(
                insert(policy_chunks)
                .values(chunk_id=chunk_id, model=embedder.model, **values)
                .on_conflict_do_update(
                    index_elements=["chunk_id", "model"],
                    set_={**values, "indexed_at": sa.func.now()},
                )
            )
        removed = conn.execute(
            sa.delete(policy_chunks)
            .where(mine, policy_chunks.c.chunk_id.not_in(list(rows)))
            .returning(policy_chunks.c.chunk_id)
        ).all()
    added = sum(1 for chunk_id in stale if chunk_id not in known)
    return Report(
        model=embedder.model,
        added=added,
        updated=len(stale) - added,
        unchanged=len(rows) - len(stale),
        removed=len(removed),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default=DEFAULT_MODEL, help="384-value model")
    args = parser.parse_args(argv)
    try:
        report = index(ledger.database(), load_corpus(), LocalEmbedder(args.model))
    except SQLAlchemyError:
        print(
            "Database operation failed. Check PostgreSQL and migrations.",
            file=sys.stderr,
        )
        return 1
    except (PolicyError, ValueError, RuntimeError, OSError) as exc:
        print(f"Indexing failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(asdict(report)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
