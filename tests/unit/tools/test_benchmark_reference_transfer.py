"""Score correct associations, abstentions, wrong parents and contaminated answers separately."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tools.benchmarks import benchmark_reference_transfer as bench


def _files(tmp_path):
    samples = Path("docs/examples")
    target = samples / "transfer-unpaired.json"
    manual = tmp_path / "manual.json"
    manual.write_text(json.dumps({
        "binding": {"direct": "前件", "scope": "标段/标段号", "later": "公布日/发布日期", "correction": "事项"},
        "positive": "延期", "negative": "引用",
    }), encoding="utf8")
    truth = tmp_path / "truth.json"
    truth.write_text(json.dumps({"holdout_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                                 "original_slots": [3, 0, 0, 0]}), encoding="utf8")
    return samples / "paper-reference.json", samples / "transfer-calibration.json", target, manual, truth


def test_three_arms_score_missing_fields_as_abstention(tmp_path):
    report = bench.compare(*_files(tmp_path), rounds=3)
    manual, copied, inferred = [report["arms"][k] for k in ("manual", "copied", "inferred")]
    assert manual["correct_links"] == inferred["correct_links"] == 1
    assert inferred["coverage"] == 0.5 and inferred["recall"] == 1
    assert inferred["unknown"] == 2 and inferred["median_ns"] > 0
    assert copied["unknown"] == 4 and copied["recall"] == 0 and copied["precision"] is None
    assert report["human_setup_seconds"] is None


def test_wrong_original_is_false_link_even_when_status_matches():
    result = bench.score([1, None, 2, 0], [2, 1, 0, 0])
    assert result["false_links"] == 2 and result["correct_links"] == 0
    assert result["wrong_parent"] == 1 and result["missed_links"] == 2
    assert result["correct_fraction"] == 0.25 and result["correct_exclusions"] == 1
    assert result["precision"] == result["recall"] == 0 and result["coverage"] == 0.75


@pytest.mark.parametrize("error", ["swapped", "bool", "invalid_slot", "short", "empty", "unknown_field"])
def test_invalid_evaluation_inputs_are_rejected(tmp_path, error):
    paths = _files(tmp_path)
    target = paths[-2] if error == "unknown_field" else paths[-1]
    data = json.loads(target.read_bytes())
    if error == "swapped":
        data["holdout_sha256"] = "0" * 64
    elif error == "unknown_field":
        data["binding"]["direct"] = "missing"
    else:
        data["original_slots"] = {"bool": [True, 0, 0, 0], "invalid_slot": [4, 0, 0, 0],
                                  "short": [3, 0], "empty": []}[error]
    target.write_text(json.dumps(data), encoding="utf8")
    with pytest.raises(ValueError):
        bench.compare(*paths, rounds=1)


def test_ambiguous_calibration_still_scores_all_abstentions(tmp_path):
    lesson, calibration, holdout, manual, truth = _files(tmp_path)
    data = json.loads(calibration.read_bytes())
    for row in data["pairs"]:
        row["later"]["关联公告"] = row["later"]["前件"]
    changed = tmp_path / "tie.json"
    changed.write_text(json.dumps(data), encoding="utf8")
    report = bench.compare(lesson, changed, holdout, manual, truth, rounds=1)
    assert report["transfer_status"] == "needs_binding"
    assert report["arms"]["inferred"]["unknown"] == 4
    assert report["arms"]["inferred"]["correct_fraction"] == 0
    assert report["arms"]["manual"]["correct_links"] == 1
