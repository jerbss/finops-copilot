"""Judging written answers, and comparing the model judge with a person."""

import json
from pathlib import Path

import pytest
from fakes import ScriptedModel

import eval_judge
from eval_judge import Verdict, compare, load_reviews

ROWS = [
    {
        "case_id": "C01",
        "question": "How often?",
        "message": "Every 10 days (COL-2).",
        "written_by_model": True,
        "shown_to_model": "{}",
    },
    {
        "case_id": "C02",
        "question": "Paid?",
        "message": "Decided by code.",
        "written_by_model": False,
        "shown_to_model": None,
    },
]


def test_only_answers_written_by_a_model_are_judged() -> None:
    verdict = Verdict(problem="none", supported=True, answers_question=True)
    judged = eval_judge.judge_rows(ROWS, ScriptedModel({"How often?": verdict}))
    assert judged == {"C01": verdict}


def test_judge_sees_the_evidence_and_the_answer_but_not_the_expected_result() -> None:
    verdict = Verdict(problem="none", supported=True, answers_question=True)
    model = ScriptedModel({"How often?": verdict})
    eval_judge.judge_rows([ROWS[0] | {"expected": {"rules": ["SECRET"]}}], model)
    [prompt] = model.prompts
    assert "Every 10 days (COL-2)." in prompt
    assert "SECRET" not in prompt


def test_comparison_lists_every_disagreement() -> None:
    model = {"C01": True, "C02": True, "C03": False, "C04": False}
    person = {"C01": True, "C02": False, "C03": False, "C04": True}
    result = compare(model, person)
    assert (result.agreed, result.compared) == (2, 4)
    assert result.model_too_lenient == ["C02"]
    assert result.model_too_strict == ["C04"]


def test_comparison_uses_only_cases_both_judged() -> None:
    result = compare({"C01": True, "C09": True}, {"C01": True, "C05": False})
    assert (result.agreed, result.compared) == (1, 1)


def test_review_file_names_the_person_and_rejects_unknown_answers(
    tmp_path: Path,
) -> None:
    path = tmp_path / "review.json"
    review = {
        "reviewer": "ana",
        "reviewed_on": "2026-12-26",
        "supported": {"C01": True},
    }
    path.write_text(json.dumps(review), encoding="utf-8")
    assert load_reviews(path, known={"C01"}).supported == {"C01": True}
    with pytest.raises(ValueError, match="C01"):
        load_reviews(path, known={"C02"})
