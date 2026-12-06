import json
import shutil
from decimal import Decimal
from pathlib import Path

import pytest
from normalize import main, observations

HERE = Path(__file__).resolve().parent
SCOPE = {
    "cik": "0000000123",
    "taxonomy": "us-gaap",
    "tag": "RevenueFromContractWithCustomerExcludingAssessedTax",
    "unit": "USD",
}


def sample():
    return json.loads((HERE / "sample.json").read_bytes(), parse_float=Decimal)


def test_observations_preserve_filing_history_and_exact_periods():
    rows = observations(sample(), **SCOPE)
    selectors = (
        "start", "end", "filed", "form", "accn",
        "original_value", "reported_value", "restatement_candidate_value",
    )
    assert [tuple(row[key] for key in selectors) for row in rows] == [
        ("2023-01-01", "2023-12-31", "2024-02-15", "10-K", "0000000123-24-000001", "100.50", "100.50", None),
        ("2023-01-01", "2023-12-31", "2024-03-15", "10-K/A", "0000000123-24-000002", "100.50", "98.25", "98.25"),
        ("2023-01-01", "2023-12-31", "2025-02-14", "10-K", "0000000123-25-000001", "100.50", "98.25", None),
        ("2023-10-01", "2023-12-31", "2024-02-15", "10-K", "0000000123-24-000001", "0", "0", None),
        ("2024-01-01", "2024-12-31", "2025-02-14", "10-K", "0000000123-25-000001", None, None, None),
    ]
    assert rows[1]["previous_known_value"] == "100.50" and rows[1]["previous_known_filed"] == "2024-02-15"
    assert all(row[key] == selected for row in rows for key, selected in SCOPE.items())


@pytest.mark.parametrize("override", [{"cik": "124"}, {"tag": "Assets"}, {"unit": "shares"}])
def test_scope_must_match(override):
    with pytest.raises(ValueError, match="scope|selected unit"):
        observations(sample(), **(SCOPE | override))


def test_instant_and_missing_are_not_compared_as_duration_or_zero():
    payload = sample()
    filings = payload["units"]["USD"]
    annual = filings[2]
    instant = {key: val for key, val in annual.items() if key not in ("start", "val")}
    filings.extend([
        {**annual, "filed": "2024-02-20", "val": None},
        instant,
        {**instant, "filed": "2024-03-01", "val": Decimal("9007199254740993.123456789")},
    ])
    rows = observations(payload, **SCOPE)
    assert rows[0]["start"] is None and rows[0]["reported_value"] is None
    assert rows[1]["start"] is None and rows[1]["original_value"] is None
    assert rows[1]["reported_value"] == "9007199254740993.123456789"
    assert rows[1]["restatement_candidate_value"] is None
    revised = next(row for row in rows if row["form"] == "10-K/A")
    assert revised["previous_known_value"] == "100.50"


def test_repeated_same_day_agreement_is_kept_but_disagreement_is_rejected():
    payload = sample()
    filings = payload["units"]["USD"]
    filings.append({**filings[2], "accn": "0000000123-24-000005"})
    rows = observations(payload, **SCOPE)
    assert len(rows) == 6
    assert rows[0]["original_value"] == rows[1]["original_value"] == "100.50"
    filings[-1]["val"] = Decimal("100.51")
    with pytest.raises(ValueError, match="Conflicting same-day values"):
        observations(payload, **SCOPE)


def run_normalizer(monkeypatch, source, output):
    options = [arg for key, val in SCOPE.items() for arg in (f"--{key}", val)]
    monkeypatch.setattr("sys.argv", ["normalize.py", str(source), str(output), *options])
    main()


def test_cli_refuses_overwriting_or_invalid_input(tmp_path, monkeypatch):
    existing = tmp_path / "observations.json"
    existing.write_text("existing", encoding="utf-8")
    with pytest.raises(SystemExit) as caught:
        run_normalizer(monkeypatch, HERE / "sample.json", existing)
    assert caught.value.code == 1
    assert existing.read_text(encoding="utf-8") == "existing"
    invalid = tmp_path / "invalid.json"
    invalid.write_bytes((HERE / "sample.json").read_bytes().replace(b"98.25", b"NaN"))
    output = tmp_path / "new.json"
    with pytest.raises(SystemExit) as caught:
        run_normalizer(monkeypatch, invalid, output)
    assert caught.value.code == 1 and not output.exists()


def test_native_task_end_to_end_with_network_forbidden(tmp_path, monkeypatch):
    from omnicrawler.core.config import load_config
    from omnicrawler.pipeline import Pipeline

    def no_network(*args, **kwargs):
        pytest.fail("Offline task attempted network access")

    monkeypatch.setattr("socket.socket.connect", no_network)
    monkeypatch.setattr("socket.socket.connect_ex", no_network)
    monkeypatch.setattr("socket.getaddrinfo", no_network)
    task = tmp_path / "task.yaml"
    shutil.copyfile(HERE / "task.yaml", task)
    run_normalizer(monkeypatch, HERE / "sample.json", tmp_path / "observations.json")
    with Pipeline(load_config(task)) as pipeline:
        summary = pipeline.run()
        assert summary["status"] == "succeeded", summary
        exported = (pipeline.workspace / "output" / "records.jsonl").read_text(encoding="utf-8")
    actual = [json.loads(line)["data"] for line in exported.splitlines()]
    expected = observations(sample(), **SCOPE)
    assert sorted(actual, key=lambda row: (row["start"], row["filed"])) == expected
