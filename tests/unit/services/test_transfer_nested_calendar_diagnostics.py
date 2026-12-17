import hashlib
import json

from omnicrawler.services.transfer_nested import transfer_nested


def _pair(i, label):
    parent = f"invented-doc-{i}"
    later = f"invented-update-{i}"
    return {
        "original_id": parent,
        "later_id": later,
        "original": {"doc": {"id": parent, "date": "2032-03-01"}, "partition": [f"part-{i}", "both"]},
        "later": {
            "record": {"id": later}, "posted": "2032-03-01" if label == "later" else "2032-03-02",
            "scope": ["both", "wrong" if label == "scope" else f"part-{i}"],
            "change": [{"parent": "other" if label == "direct" else parent,
                        "kind": "reference" if label == "correction" else "correction"}],
        },
    }


def test_nested_calendar_diagnostic_points_to_existing_unusable_values(tmp_path):
    base = {"doi": "10.9876/invented", "section": "exhibit-1", "published": "2029-03-01"}
    next_row = {"kind": "correction", "section": "exhibit-1", "published": "2029-03-02",
                "links": {"prior": "10.9876/invented", "related": "10.9876/invented"}}
    examples = {"version": 1, "examples": [
        {"original": base, "later": {**next_row, **changes, "doi": f"10.9876/example-{i}"}, "applies": i == 0}
        for i, changes in enumerate(({}, {"kind": "citation"}, {"section": "exhibit-2"},
                                     {"published": "2029-03-01"},
                                     {"links": {"prior": "10.9876/other", "related": "10.9876/invented"}}))
    ]}
    site = {"site": "invented.example", "family": "review-v1"}
    training = {**site, "pairs": [dict(_pair(i, label), label=label) for i, label in enumerate(
        ("match", "match", "direct", "scope", "later", "correction"))]}
    pairs = [_pair(i + 20, "correction" if i == 5 else "match") for i in range(7)]
    originals = [r["original"] for r in pairs]
    updates = [r["later"] for r in pairs]
    originals[0]["doc"]["date"] = "2032-04-31"
    updates[1]["posted"] = "2032-3-02"
    updates[2]["posted"] = "2032-02-29"  # A real leap day and strictly earlier.
    updates[3]["posted"] = "2032-03-01"  # Equal is valid, not a correction.
    del updates[4]["posted"]
    holdout = {**site, "originals": originals, "updates": updates}
    args = []
    snapshots = {}
    for name, document in (("lesson", examples), ("calibration", training), ("holdout", holdout)):
        path = tmp_path / (name + ".json")
        raw = json.dumps(document).encode()
        path.write_bytes(raw)
        snapshots[path] = raw
        args.extend((str(path), hashlib.sha256(raw).hexdigest()))
    result = transfer_nested(*args)
    assert all(path.read_bytes() == raw for path, raw in snapshots.items())
    assert result["status"] == "review"
    assert result["applied"] is result["published"] is result["source_identity_authenticated"] is False
    first, second, earlier, equal, missing, ordinary, candidate = result["reviews"]
    assert first["status"] == second["status"] == missing["status"] == "unknown"
    assert earlier["status"] == equal["status"] == ordinary["status"] == "excluded"
    assert earlier["failed"] == equal["failed"] == ["later"] and ordinary["failed"] == ["correction"]
    assert all("unresolved_roles" not in row for row in (earlier, equal, ordinary, candidate))
    assert candidate["status"] == "candidate"
    assert missing["unresolved_roles"] == ["later_date"] and "later_date" not in missing["locators"]
    assert first["locators"]["original_date"] == "/originals/0/doc/date"
    assert second["locators"]["later_date"] == "/updates/1/posted"
    assert all(value not in json.dumps(result) for value in ("2032-04-31", "2032-3-02"))
    assert [first.get("unresolved_roles"), second.get("unresolved_roles")] == [["original_date"], ["later_date"]]
