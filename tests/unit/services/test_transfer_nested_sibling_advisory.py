import hashlib
import json
from copy import deepcopy
from pathlib import Path

from omnicrawler.services.transfer_nested import transfer_nested

_EXAMPLES = Path(__file__).resolve().parents[3] / "docs" / "examples"


def test_nested_warns_about_distinct_direct_siblings_not_unrelated_reviews(tmp_path):
    holdout = json.loads((_EXAMPLES / "nested-holdout.json").read_bytes())
    patch = holdout["updates"][0]
    sibling, separate, ordinary = (deepcopy(patch) for _ in range(3))
    sibling["ident"]["number"] += "-branch"
    sibling["time"] = "2025-02-09"
    separate["ident"]["number"] += "-other-lot"
    separate["section"][0] = "LOT-ALT"
    alt = deepcopy(holdout["originals"][-1])
    alt["areas"][1] = "LOT-ALT"
    holdout["originals"].append(alt)
    ordinary["ident"]["number"] += "-ordinary"
    ordinary["events"][0]["kind"] = holdout["updates"][1]["events"][0]["kind"]
    holdout["updates"].extend([separate, ordinary, sibling])

    args = []
    exact = {}
    for name in ("paper-reference.json", "nested-calibration.json"):
        path = tmp_path / name
        raw = (_EXAMPLES / name).read_bytes()
        path.write_bytes(raw)
        exact[path] = raw
        args.extend((str(path), hashlib.sha256(raw).hexdigest()))
    index = tmp_path / "invented-holdout.json"

    def review(rows):
        raw = json.dumps({**holdout, "updates": rows}).encode()
        index.write_bytes(raw)
        report = transfer_nested(*args, str(index), hashlib.sha256(raw).hexdigest())
        assert index.read_bytes() == raw and all(path.read_bytes() == data for path, data in exact.items())
        assert report["status"] == "review"
        assert report["applied"] is report["published"] is report["source_identity_authenticated"] is False
        assert report["counts"] == {"candidate": 3, "excluded": 2, "unknown": 2}
        packed = json.dumps(report)
        assert all(value not in packed for value in ("doc-101", "LOT-ALT", "2025-02-09", "change-101-branch"))
        return report

    rows = holdout["updates"]
    forward = review(rows)
    rotated = review(rows[2:] + rows[:2])
    assert {item["pair_sha256"] for item in forward["reviews"] if item["status"] == "candidate"} == {
        item["pair_sha256"] for item in rotated["reviews"] if item["status"] == "candidate"
    }
    assert [forward.get("competing_successor_groups"), rotated.get("competing_successor_groups")] == [
        [{"review_slots": [1, 7]}], [{"review_slots": [5, 6]}],
    ]
