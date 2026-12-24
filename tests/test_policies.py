"""Policy corpus: structure, effective intervals and reference questions."""

import json
import re
from collections import defaultdict
from datetime import date
from pathlib import Path

import pytest

import policy_corpus as policies

LAST_DAY_V1 = date(2026, 6, 30)
FIRST_DAY_V2 = date(2026, 7, 1)
BODY = "## COL-1 First reminder\n\nWait ten days.\n"


def write(
    folder: Path,
    name: str,
    *,
    version: int = 1,
    start: str = "2026-01-01",
    end: str | None = None,
    body: str = BODY,
) -> None:
    meta = [
        'document_id = "COL"',
        'topic = "collections"',
        'title = "Collections"',
        f"version = {version}",
        f"effective_from = {start}",
    ]
    if end:
        meta.append(f"effective_to = {end}")
    text = "+++\n" + "\n".join(meta) + "\n+++\n\n" + body
    (folder / name).write_text(text, encoding="utf-8")


def test_corpus_covers_every_required_topic() -> None:
    topics = {section.topic for section in policies.load_corpus()}
    assert topics == {"collections", "notifications", "disputes", "refunds"}


def test_rule_changes_on_the_day_the_new_version_takes_effect() -> None:
    corpus = policies.load_corpus()
    before = policies.in_effect(corpus, LAST_DAY_V1)["COL-1"]
    after = policies.in_effect(corpus, FIRST_DAY_V2)["COL-1"]
    assert (before.version, after.version) == (1, 2)
    assert "5 calendar days" in before.text
    assert "10 calendar days" in after.text


def test_no_rule_applies_before_the_first_version() -> None:
    assert policies.in_effect(policies.load_corpus(), date(2024, 12, 31)) == {}


def test_section_records_where_it_came_from() -> None:
    section = policies.in_effect(policies.load_corpus(), FIRST_DAY_V2)["COL-1"]
    assert section.source == "policies/collections.v2.md"
    assert section.heading == "First payment reminder"


def test_overlapping_versions_are_rejected(tmp_path: Path) -> None:
    write(tmp_path, "a.md", version=1, end="2026-07-01")
    write(tmp_path, "b.md", version=2, start="2026-07-01")
    with pytest.raises(policies.PolicyError, match="COL-1.*overlap"):
        policies.load_corpus(tmp_path)


def test_repeated_version_is_rejected(tmp_path: Path) -> None:
    write(tmp_path, "a.md", end="2026-03-31")
    write(tmp_path, "b.md", start="2026-04-01")
    with pytest.raises(policies.PolicyError, match="COL-1.*version 1"):
        policies.load_corpus(tmp_path)


@pytest.mark.parametrize(
    ("body", "end", "message"),
    [
        ("", None, "no sections"),
        ("Loose text\n\n" + BODY, None, "outside a section"),
        ("## COL-1 Empty\n", None, "empty"),
        ("## RFD-1 Wrong document\n\nText.\n", None, "RFD-1"),
        (BODY + "\n" + BODY, None, "COL-1"),
        (BODY, "2025-12-31", "ends before"),
    ],
    ids=["no-section", "loose-text", "empty", "wrong-prefix", "repeated", "interval"],
)
def test_malformed_documents_are_rejected(
    tmp_path: Path, body: str, end: str | None, message: str
) -> None:
    write(tmp_path, "a.md", body=body, end=end)
    with pytest.raises(policies.PolicyError, match=message):
        policies.load_corpus(tmp_path)


def test_missing_metadata_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text(BODY, encoding="utf-8")
    with pytest.raises(policies.PolicyError, match="metadata"):
        policies.load_corpus(tmp_path)


def test_reference_questions_cover_every_section_in_effect() -> None:
    corpus = policies.load_corpus()
    questions = policies.load_questions(corpus)
    expected = {(r.section_id, r.version) for q in questions for r in q.expected}
    current = policies.in_effect(corpus, date(2026, 12, 1)).values()
    assert {(s.section_id, s.version) for s in current} <= expected


def test_reference_questions_include_a_policy_change() -> None:
    answers = defaultdict(set)
    for question in policies.load_questions(policies.load_corpus()):
        answers[question.question].add(question.expected)
    assert any(len(versions) > 1 for versions in answers.values())


def test_unanswerable_questions_explain_the_expected_refusal() -> None:
    questions = policies.load_questions(policies.load_corpus())
    unanswerable = [q for q in questions if not q.expected]
    assert len(unanswerable) >= 3
    assert all(q.no_answer_reason for q in unanswerable)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"expected": [{"section_id": "COL-1", "version": 1}]}, "not in effect"),
        ({"expected": [], "no_answer_reason": None}, "reason"),
    ],
    ids=["expired-rule", "unexplained-refusal"],
)
def test_inconsistent_questions_are_rejected(
    tmp_path: Path, changes: dict[str, object], message: str
) -> None:
    question = {
        "id": "Q01",
        "question": "When is the first reminder?",
        "as_of": "2026-07-01",
        "expected": [{"section_id": "COL-1", "version": 2}],
        "no_answer_reason": None,
    }
    path = tmp_path / "questions.json"
    path.write_text(json.dumps([question | changes]), encoding="utf-8")
    with pytest.raises(policies.PolicyError, match=message):
        policies.load_questions(policies.load_corpus(), path)


def test_checked_limits_match_the_numbers_in_the_text() -> None:
    checked = 0
    for section in policies.load_corpus():
        for name, value in section.limits.model_dump(exclude_defaults=True).items():
            checked += 1
            if isinstance(value, bool):
                assert "formal notice" in section.text, (section.section_id, name)
                continue
            words = {3: "three", 4: "four"}
            assert re.search(
                rf"\b({value}|{words.get(value, value)})\b", section.text
            ), (section.section_id, section.version, name)
    assert checked == 9


def test_limits_for_a_missing_section_are_rejected(tmp_path: Path) -> None:
    write(tmp_path, "a.md")
    path = tmp_path / "a.md"
    text = path.read_text(encoding="utf-8")
    broken = text.replace(
        "\n+++\n\n", "\n[parameters.COL-9]\nmax_reminders = 1\n+++\n\n"
    )
    path.write_text(broken, encoding="utf-8")
    with pytest.raises(policies.PolicyError, match="COL-9"):
        policies.load_corpus(tmp_path)
