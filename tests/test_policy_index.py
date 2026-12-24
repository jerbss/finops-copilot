"""Policy index: repeatable ingestion that never touches the ledger."""

import hashlib
import os
import re
from collections.abc import Sequence
from datetime import date

import pytest
import sqlalchemy as sa
from alembic import command
from conftest import MigrationConfig

import ledger
import policy_index
from erp_client import Payment
from policy_corpus import Section, load_corpus

pytestmark = pytest.mark.skipif(
    os.getenv("FINOPS_TEST_DB") != "1",
    reason="Set FINOPS_TEST_DB=1 for PostgreSQL tests",
)
chunks = policy_index.policy_chunks


class WordEmbedder:
    """Deterministic stand-in: shared words give similar vectors. No download."""

    def __init__(self, model: str = "test-words") -> None:
        self.model = model
        self.embedded: list[str] = []

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * policy_index.DIMENSIONS
        for word in re.findall(r"[a-z]+", text.lower()):
            digest = hashlib.sha256(word.encode()).digest()
            vector[int.from_bytes(digest[:4]) % policy_index.DIMENSIONS] += 1.0
        return vector

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.embedded += texts
        return [self._vector(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


def section(text: str = "Wait ten days.", version: int = 1) -> Section:
    return Section(
        section_id="COL-1",
        version=version,
        topic="collections",
        document_title="Collections policy",
        heading="First reminder",
        text=text,
        effective_from=date(2026, 1, 1),
        effective_to=None,
        source=f"policies/collections.v{version}.md",
    )


def rows(db: sa.Engine) -> list[tuple[str, str, int, str]]:
    query = sa.select(
        chunks.c.chunk_id, chunks.c.section_id, chunks.c.version, chunks.c.model
    ).order_by(chunks.c.model, chunks.c.chunk_id)
    with db.connect() as conn:
        return [tuple(row) for row in conn.execute(query)]


def test_every_version_is_indexed_with_its_metadata(db: sa.Engine) -> None:
    corpus = load_corpus()
    report = policy_index.index(db, corpus, WordEmbedder())
    assert report.added == len(corpus)
    stored = {(section_id, version) for _, section_id, version, _ in rows(db)}
    assert stored == {(s.section_id, s.version) for s in corpus}
    assert {("COL-1", 1), ("COL-1", 2)} <= stored


def test_indexing_the_same_corpus_twice_changes_nothing(db: sa.Engine) -> None:
    corpus = load_corpus()
    policy_index.index(db, corpus, WordEmbedder())
    before = rows(db)
    embedder = WordEmbedder()
    report = policy_index.index(db, corpus, embedder)
    assert (report.added, report.updated, report.removed) == (0, 0, 0)
    assert report.unchanged == len(corpus)
    assert embedder.embedded == []
    assert rows(db) == before


def test_edited_text_is_reembedded_in_place(db: sa.Engine) -> None:
    policy_index.index(db, [section()], WordEmbedder())
    report = policy_index.index(db, [section("Wait five days.")], WordEmbedder())
    assert (report.added, report.updated) == (0, 1)
    with db.connect() as conn:
        assert conn.scalars(sa.select(chunks.c.text)).all() == ["Wait five days."]


def test_section_removed_from_the_corpus_leaves_the_index(db: sa.Engine) -> None:
    policy_index.index(db, [section(), section(version=2)], WordEmbedder())
    report = policy_index.index(db, [section(version=2)], WordEmbedder())
    assert report.removed == 1
    assert [row[2] for row in rows(db)] == [2]


def test_another_model_is_indexed_separately(db: sa.Engine) -> None:
    policy_index.index(db, [section()], WordEmbedder("model-a"))
    report = policy_index.index(db, [section()], WordEmbedder("model-b"))
    assert (report.added, report.removed) == (1, 0)
    assert [row[3] for row in rows(db)] == ["model-a", "model-b"]


def test_embedding_failure_keeps_the_previous_index(db: sa.Engine) -> None:
    class Broken(WordEmbedder):
        def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
            raise RuntimeError("model unavailable")

    policy_index.index(db, [section()], WordEmbedder())
    before = rows(db)
    with pytest.raises(RuntimeError, match="model unavailable"):
        policy_index.index(db, [section("New text.")], Broken())
    assert rows(db) == before


def test_wrong_vector_size_is_rejected(db: sa.Engine) -> None:
    class Short(WordEmbedder):
        def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
            return [[1.0, 2.0] for _ in texts]

    with pytest.raises(ValueError, match="384"):
        policy_index.index(db, [section()], Short())
    assert rows(db) == []


def test_long_section_is_split_without_losing_text() -> None:
    paragraphs = [f"Paragraph {n}. " + "word " * 60 for n in range(12)]
    parts = policy_index.split("\n\n".join(paragraphs))
    assert len(parts) > 1
    assert all(len(part) <= policy_index.MAX_CHARS for part in parts)
    assert "\n\n".join(parts).split() == "\n\n".join(paragraphs).split()


def test_migration_keeps_existing_payments(
    db: sa.Engine, migration_config: MigrationConfig
) -> None:
    payment = Payment(
        payment_id="PAY-731", invoice_id="INV-1042", amount_minor=12500, currency="BRL"
    )
    with db.begin() as conn:
        command.downgrade(migration_config(conn), "0005")
        assert "policy_chunks" not in sa.inspect(conn).get_table_names()
        ledger.seed_demo(conn)
        ledger.record_payment(conn, payment)
        command.upgrade(migration_config(conn), "head")
        assert ledger.record_payment(conn, payment).status == "duplicate"
        assert ledger.record_payment(conn, payment).balance_minor == 0


def test_dropping_a_schema_does_not_remove_the_vector_extension(db: sa.Engine) -> None:
    with db.connect() as conn:
        schema = conn.scalar(
            sa.text(
                "SELECT nspname FROM pg_extension e"
                " JOIN pg_namespace n ON n.oid = e.extnamespace"
                " WHERE extname = 'vector'"
            )
        )
    assert schema == ledger.EXTENSION_SCHEMA
