"""Policy retrieval: dated evidence, cited rules and explicit refusals."""

import json
import os
from datetime import date

import pytest
import sqlalchemy as sa
from fakes import AngleEmbedder, WordEmbedder

import eval_retrieval
import ledger
import policy_index
import policy_search
from policy_corpus import UNSEEN_QUESTIONS, Section, load_corpus, load_questions

requires_db = pytest.mark.skipif(
    os.getenv("FINOPS_TEST_DB") != "1",
    reason="Set FINOPS_TEST_DB=1 for PostgreSQL tests",
)
TODAY = date(2026, 12, 1)


def section(
    section_id: str,
    text: str,
    *,
    version: int = 1,
    start: date = date(2025, 1, 1),
    end: date | None = None,
) -> Section:
    return Section(
        section_id=section_id,
        version=version,
        topic="collections",
        document_title="Policy",
        heading=f"Rule {section_id}",
        text=text,
        effective_from=start,
        effective_to=end,
        source=f"policies/{section_id.lower()}.v{version}.md",
    )


OLD = section("COL-1", "alpha old", end=date(2026, 6, 30))
NEW = section("COL-1", "alpha new", version=2, start=date(2026, 7, 1))
ANGLES = {"alpha": 0.0, "beta": 20.0, "gamma": 90.0, "ask": 0.0, "far": 200.0}


def search(
    db: sa.Engine, corpus: list[Section], question: str = "ask", day: date = TODAY
) -> policy_search.Result:
    embedder = AngleEmbedder(ANGLES)
    policy_index.index(db, corpus, embedder)
    return policy_search.search(db, embedder, question, day, cutoff=0.7)


def found(result: policy_search.Result) -> list[tuple[str, int]]:
    return [(e.section_id, e.version) for e in result.evidence]


@requires_db
@pytest.mark.parametrize(
    ("day", "version"), [(date(2026, 6, 30), 1), (date(2026, 7, 1), 2)]
)
def test_only_the_rule_in_effect_on_the_date_is_returned(
    db: sa.Engine, day: date, version: int
) -> None:
    result = search(db, [OLD, NEW], day=day)
    assert found(result) == [("COL-1", version)]
    assert result.reason is None


@requires_db
def test_evidence_can_be_traced_to_its_source(db: sa.Engine) -> None:
    [evidence] = search(db, [OLD, NEW]).evidence
    assert evidence.source == "policies/col-1.v2.md"
    assert evidence.excerpt == "alpha new"
    assert evidence.similarity == pytest.approx(1.0, abs=1e-4)


@requires_db
def test_unrelated_rules_are_refused_with_a_reason(db: sa.Engine) -> None:
    result = search(db, [NEW], question="far")
    assert result.evidence == ()
    assert result.reason == "No policy section is close enough to this question"


@requires_db
def test_date_without_policies_is_a_different_refusal(db: sa.Engine) -> None:
    result = search(db, [OLD, NEW], day=date(2024, 12, 31))
    assert result.evidence == ()
    assert result.reason == "No policy was in effect on 2024-12-31"


@requires_db
def test_missing_index_is_an_error_and_not_a_refusal(db: sa.Engine) -> None:
    with pytest.raises(policy_search.IndexNotReady, match="policy_index"):
        policy_search.search(db, WordEmbedder(), "ask", TODAY)


@requires_db
def test_cited_rule_is_included_in_its_current_version(db: sa.Engine) -> None:
    citing = section("COL-3", "alpha only after NTF-2, never NTF-9")
    corpus = [
        citing,
        section("NTF-2", "gamma old", end=date(2026, 6, 30)),
        section("NTF-2", "gamma new", version=2, start=date(2026, 7, 1)),
    ]
    result = search(db, corpus)
    assert found(result) == [("COL-3", 1), ("NTF-2", 2)]
    assert result.evidence[1].cited_by == "COL-3"
    assert result.evidence[1].similarity is None


@requires_db
def test_closest_sections_come_first_and_each_appears_once(db: sa.Engine) -> None:
    long = "alpha " + "x" * (policy_index.MAX_CHARS - 10) + "\n\nalpha tail"
    result = search(db, [section("DSP-1", "beta"), section("RFD-1", long)])
    assert found(result) == [("RFD-1", 1), ("DSP-1", 1)]


def test_blank_question_is_rejected() -> None:
    engine = sa.create_engine("postgresql+psycopg://unused")
    with pytest.raises(ValueError, match="question"):
        policy_search.search(engine, WordEmbedder(), "  ", TODAY)


@requires_db
def test_cli_separates_evidence_from_refusal(
    db: sa.Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    embedder = AngleEmbedder(ANGLES)
    policy_index.index(db, [OLD, NEW], embedder)
    monkeypatch.setattr(ledger, "database", lambda: db)
    monkeypatch.setattr(policy_search, "LocalEmbedder", lambda: embedder)
    assert policy_search.main(["ask", "--as-of", "2026-06-30"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["evidence"][0]["version"] == 1
    assert policy_search.main(["far", "--as-of", "2026-12-01"]) == 3
    assert json.loads(capsys.readouterr().out)["evidence"] == []


def test_scores_report_misses_with_their_denominator() -> None:
    corpus = load_corpus()
    questions = load_questions(corpus)
    answerable = [q for q in questions if q.expected]
    results = {q.id: [(r.section_id, r.version) for r in q.expected] for q in questions}
    results[answerable[0].id] = [("RFD-1", 1)]
    results[next(q.id for q in questions if not q.expected)] = [("COL-1", 2)]
    ranked = {q.id: [(r.section_id, r.version) for r in q.expected] for q in questions}
    score = eval_retrieval.score(questions, results, ranked)
    assert score.top5 == len(answerable)
    assert (score.found, score.answerable) == (len(answerable) - 1, len(answerable))
    assert (score.refused, score.unanswerable) == (3, 4)
    assert len(score.misses) == 2


def test_unseen_questions_do_not_repeat_the_reference_set() -> None:
    corpus = load_corpus()
    seen = {q.question for q in load_questions(corpus)}
    unseen = load_questions(corpus, UNSEEN_QUESTIONS)
    assert len(unseen) >= 10
    assert seen.isdisjoint(q.question for q in unseen)


@requires_db
@pytest.mark.skipif(
    os.getenv("FINOPS_TEST_MODEL") != "1",
    reason="Set FINOPS_TEST_MODEL=1 to download and run the real model",
)
def test_reference_questions_pass_with_the_real_model(db: sa.Engine) -> None:
    corpus = load_corpus()
    embedder = policy_index.LocalEmbedder()
    policy_index.index(db, corpus, embedder)
    questions = load_questions(corpus)
    assert eval_retrieval.evaluate(db, embedder, questions).misses == []
