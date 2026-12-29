import json
from types import SimpleNamespace

from src.evaluation import EvaluationConfig, evaluate_concatenated_response


def test_grading_details_follow_key_and_keep_pages_separate(tmp_path):
    key = tmp_path / "evaluation.json"
    key.write_text(json.dumps({
        "source_type": "custom",
        "options": {
            "questions_in_order": ["q1..3"],
            "answers_in_order": ["A", ["B", "C"], [["A", 1], ["D", 2]]],
        },
        "marking_schemes": {
            "DEFAULT": {"correct": 1, "incorrect": "-1/4", "unmarked": 0},
        },
    }))
    details = {}
    config = EvaluationConfig(
        tmp_path,
        key,
        SimpleNamespace(global_empty_val="-"),
        SimpleNamespace(outputs=SimpleNamespace(filter_out_multimarked_files=False)),
        grading_details=details,
    )
    first = {"q1": "-", "q2": "D", "q3": "D", "q4": "A"}
    second = {"q1": "A", "q2": "C", "q3": "C", "q4": "-"}
    assert evaluate_concatenated_response(first, config, tmp_path / "a.jpg", tmp_path) == 1.75
    assert evaluate_concatenated_response(second, config, tmp_path / "b.jpg", tmp_path) == 1.75
    page = details["a.jpg"]
    assert list(page) == ["q1", "q2", "q3"]
    assert page["q1"]["status"] == "unmarked"
    assert page["q2"] == {
        "status": "incorrect",
        "marked": "D",
        "accepted": ["B", "C"],
        "marks": -0.25,
    }
    assert page["q3"]["status"] == "correct"
    assert page["q3"]["marks"] == 2
    assert details["b.jpg"]["q2"]["status"] == "correct"
    assert details["b.jpg"]["q3"]["accepted"] == ["A", "D"]
