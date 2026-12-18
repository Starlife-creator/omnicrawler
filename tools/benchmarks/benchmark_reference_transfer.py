"""Offline field-transfer comparison. Only in-memory binding and review work is timed."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
from time import perf_counter_ns
from typing import Any

from omnicrawler.services.coverage_inputs import _read
from omnicrawler.services.delivery_views import load_unique_json
from omnicrawler.services.reference_transfer import teach_reference
from omnicrawler.services.transfer_pairs import (
    _document,
    _identities,
    _infer,
    _join,
    _material,
    transfer_pairs,
)

_Row = dict[str, Any]


def _check(ok: bool) -> None:
    if not ok:
        raise ValueError("材料、字段映射或独立答案无法核验")


def _digest(path: Path) -> str:
    return hashlib.sha256(_read(str(path), 256 * 1024).encode()).hexdigest()


def score(predicted: list[int | None], expected: list[int]) -> _Row:
    """Positive slots identify the original document row. Zero means excluded, None means unknown."""
    _check(bool(expected) and len(predicted) == len(expected))
    correct = sum(a == b and b > 0 for a, b in zip(predicted, expected, strict=True))
    hits = sum(bool(v) for v in predicted)
    positives = sum(v > 0 for v in expected)
    unknown = predicted.count(None)
    wrong_parent = sum(bool(a) and b > 0 and a != b for a, b in zip(predicted, expected, strict=True))
    correct_exclusions = sum(a == b == 0 for a, b in zip(predicted, expected, strict=True))
    return {"correct_links": correct, "false_links": hits - correct, "wrong_parent": wrong_parent,
            "missed_links": positives - correct, "correct_exclusions": correct_exclusions, "unknown": unknown,
            "correct_fraction": (correct + correct_exclusions) / len(expected),
            "coverage": (len(expected) - unknown) / len(expected), "abstention": unknown / len(expected),
            "precision": correct / hits if hits else None, "recall": correct / positives if positives else None}


def _slots(reviews: list[_Row]) -> list[int | None]:
    slots: list[int | None] = []
    for row in reviews:
        if row["status"] == "candidate":
            slots.append(int(row["locators"]["original_id"].split("/")[2]) + 1)
        else:
            _check(row["status"] in {"unknown", "excluded"})
            slots.append(None if row["status"] == "unknown" else 0)
    return slots


def _mapped(binding: _Row, schema: _Row) -> bool:
    if set(binding) != {"direct", "scope", "later", "correction"} or not all(
        isinstance(v, str) for v in binding.values()
    ):
        return False
    if any(binding[k].count("/") != 1 for k in ("later", "scope")):
        return False
    left = {binding[k].split("/")[0] for k in ("later", "scope")}
    right = {v.split("/")[-1] for v in binding.values()}
    return (len(left) == 2 and len(right) == 4 and left <= schema["original"].keys()
            and right <= schema["later"].keys() and "/" not in binding["direct"] and "/" not in binding["correction"])


def compare(examples: Path, calibration: Path, holdout: Path, manual: Path, truth: Path, *, rounds: int) -> _Row:
    _check(1 <= rounds <= 501)
    paths = {"examples": examples, "calibration": calibration, "holdout": holdout, "manual": manual}
    hashes = {name: _digest(path) for name, path in paths.items()}
    source_ids: set[str] = set()
    lesson = teach_reference(str(examples), hashes["examples"], source_ids=source_ids)
    _check("method" in lesson)
    required = set(lesson["method"]["requires"])
    reference = transfer_pairs(str(examples), hashes["examples"], str(calibration), hashes["calibration"],
                               str(holdout), hashes["holdout"], auto_pair=True)
    _check(reference["status"] in {"review", "needs_binding"})
    training = _material(str(calibration), hashes["calibration"], labeled=True)
    batch = _document(str(holdout), hashes["holdout"], separate=True)
    _check(all(batch[k] == training[k] for k in ("site", "family")))
    rows = training["pairs"]
    config = load_unique_json(_read(str(manual), 16384))
    _check(isinstance(config, dict) and set(config) == {"positive", "negative", "binding"}
           and isinstance(config["binding"], dict) and _mapped(config["binding"], rows[0])
           and all(isinstance(config[k], str) and config[k] for k in ("positive", "negative"))
           and config["positive"] != config["negative"])
    copied = {"direct": lesson["teaching"]["binding"], "scope": "section/section",
              "later": "published/published", "correction": "kind"}
    _check(isinstance(batch["updates"], list))
    n = len(batch["updates"])

    def run(arm: str) -> list[int | None]:
        if arm == "manual":
            binding = config["binding"]
            codes = {config["positive"]: True, config["negative"]: False}
        elif arm == "copied":
            binding = copied
            if not _mapped(binding, rows[0]):
                return [None] * n
            codes = {"correction": True, "citation": False}
        else:
            fit = _infer(rows, required)
            if "binding" not in fit:
                return [None] * n
            binding = fit["binding"]
            codes = {r["later"][binding["correction"]]: r["label"] != "correction" for r in rows}
        ids = _identities(rows, binding["direct"])
        _check(ids.isdisjoint(source_ids))
        return _slots(_join(batch, rows[0], ids | source_ids, binding, codes, required, {}))

    names = ["manual", "copied", "inferred"]
    predictions = {k: run(k) for k in names}
    _check(predictions["inferred"] == (_slots(reference["reviews"]) if reference["status"] == "review" else [None] * n))
    samples: dict[str, list[int]] = {k: [] for k in names}
    for i in range(rounds):
        for arm in names[i % 3:] + names[:i % 3]:
            start = perf_counter_ns()
            result = run(arm)
            samples[arm].append(perf_counter_ns() - start)
            _check(result == predictions[arm])

    # No answer file is opened until all three arms have finished.
    raw = _read(str(truth), 16384)
    answers = load_unique_json(raw)
    _check(isinstance(answers, dict) and set(answers) == {"holdout_sha256", "original_slots"}
           and answers["holdout_sha256"] == hashes["holdout"])
    expected = answers["original_slots"]
    _check(isinstance(expected, list) and len(expected) == n and all(
        type(v) is int and 0 <= v <= len(batch["originals"]) for v in expected))
    _check(hashes == {name: _digest(path) for name, path in paths.items()})
    hashes["truth"] = hashlib.sha256(raw.encode()).hexdigest()
    return {"format": "reference-comparison-v1", "sha256": hashes, "updates": n, "rounds": rounds,
            "expected_links": sum(v > 0 for v in expected), "copied_schema_available": _mapped(copied, rows[0]),
            "human_setup_seconds": None, "timed": "in_memory_binding_and_review", "transfer_status": reference["status"],
            "arms": {k: {**score(predictions[k], expected), "median_ns": median(samples[k]),
                         "original_slots": predictions[k]} for k in names}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for arg, label in (("examples", "论文教学材料"), ("calibration", "标注样例"), ("holdout", "独立原件和后件"),
                       ("manual", "预先指定的目标字段映射"), ("truth", "按待核文件摘要绑定的答案")):
        parser.add_argument("--" + arg, required=True, type=Path, help=label + " JSON")
    parser.add_argument("--rounds", default=51, type=int, help="重复轮数，1 到 501")
    args = parser.parse_args()
    print(json.dumps(compare(**vars(args)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
