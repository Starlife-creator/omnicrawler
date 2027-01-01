from __future__ import annotations

import csv
import hashlib
from pathlib import Path

from omnicrawler.state import StateStore


def _delivery(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    out = work / "output"
    out.mkdir(parents=True)
    path = out / "records.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["record_id", "scope", "delivery", "neighbor"])
        writer.writerow(["r1", "A", "2026-01-02", "N1"])
        writer.writerow(["r2", "B", "2026-01-05", "N2"])
        writer.writerow(["r3", "C", "2026-01-07", "N3"])
    (out / "records.jsonl").write_text("", encoding="utf-8")
    with StateStore(work / "state.sqlite3") as state:
        state.start_run("purchase", "task.json")
    return path


def test_cell_rule_candidate_reopen_and_stale_dialog(tmp_path, qapp):
    from omnicrawler.gui.views.intent_editor import IntentEditor
    from omnicrawler.review.edit_intents import EditIntentLedger

    path = _delivery(tmp_path)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    cell = IntentEditor(None, path, "r2", "delivery", "2026-01-05", "B", "scope")
    cell.value.setText("2026-02-01")
    cell.intent.setCurrentIndex(cell.intent.findData("cell"))
    cell.save.click()
    assert cell.result() == cell.DialogCode.Accepted, cell.status.text()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    out = path.with_name("effective-cell.csv")
    with out.open(encoding="utf-8-sig", newline="") as stream:
        rows = {row["record_id"]: row for row in csv.DictReader(stream)}
    assert rows["r2"]["delivery"] == "2026-02-01" and rows["r1"]["delivery"] == "2026-01-02"
    rule = IntentEditor(None, path, "r2", "neighbor", "N2", "B", "scope")
    rule.value.setText("RULE-B")
    rule.intent.setCurrentIndex(rule.intent.findData("rule"))
    rule.save.click()
    assert rule.result() == rule.DialogCode.Accepted, rule.status.text()
    out = path.with_name("effective-rule.csv")
    with out.open(encoding="utf-8-sig", newline="") as stream:
        rows = {row["record_id"]: row for row in csv.DictReader(stream)}
    assert rows["r2"]["delivery"] == "2026-02-01" and rows["r2"]["neighbor"] == "RULE-B"
    assert rows["r1"]["neighbor"] == "N1" and rows["r3"]["neighbor"] == "N3"
    candidate = IntentEditor(None, path, "r2", "neighbor", "N2", "B", "scope")
    candidate.value.setText("CANDIDATE")
    candidate.intent.setCurrentIndex(candidate.intent.findData("candidate"))
    candidate.save.click()
    assert candidate.result() == candidate.DialogCode.Accepted, candidate.status.text()
    with (path.with_name("effective-candidate.csv")).open(encoding="utf-8-sig", newline="") as stream:
        rows = {row["record_id"]: row for row in csv.DictReader(stream)}
    assert rows["r2"]["neighbor"] == "RULE-B" and rows["r2"]["delivery"] == "2026-02-01"
    # Double click on the same editor is inert after first successful submit.
    candidate._save()
    with StateStore(tmp_path / "work" / "state.sqlite3") as state:
        events = EditIntentLedger(state).events(str(path.resolve()))
    assert sum(item["kind"] == "candidate" for item in events) == 1
    # A prepared dialog is stale once the delivery bytes change before submit.
    stale = IntentEditor(None, path, "r2", "delivery", "2026-01-05", "B", "scope")
    stale.value.setText("LATE")
    raw = path.read_bytes().replace(b"2026-01-07", b"2026-01-09")
    path.write_bytes(raw)
    stale.save.click()
    assert stale.result() != stale.DialogCode.Accepted
    assert "新版本" in stale.status.text() or "已变化" in stale.status.text()
    assert not path.with_name("effective-cell.csv").read_text(encoding="utf-8-sig").endswith("LATE,2026-01-07")


def test_result_table_button_opens_editor_and_loads_effective_view(tmp_path, qapp):
    from time import monotonic, sleep

    from omnicrawler.gui.views.result_table import ResultTable

    def wait(condition):
        end = monotonic() + 10
        while not condition():
            assert monotonic() < end
            qapp.processEvents()
            sleep(0.002)

    path = _delivery(tmp_path)
    table = ResultTable()
    try:
        table.load_csv(path, delivery_evidence=("purchase", path.with_suffix(".jsonl")))
        wait(lambda: table._model.has_index)
        table._table.setCurrentIndex(table._proxy.index(1, 2))
        qapp.processEvents()
        wait(lambda: table._edit_intent.isEnabled())
        table._edit_intent.click()
        editor = table._intent_editor
        assert editor is not None
        editor.value.setText("2026-09-01")
        editor.intent.setCurrentIndex(editor.intent.findData("cell"))
        editor.save.click()
        target = path.with_name("effective-cell.csv")
        assert target.is_file()
        wait(lambda: table.current_path == target and table._model.has_index)
        assert table._model.page_rows[1][2] == "2026-09-01"
        assert table._model.page_rows[0][2] == "2026-01-02"
        # Continue with a second intent from the effective view in the same session.
        table._table.setCurrentIndex(table._proxy.index(0, 3))
        qapp.processEvents()
        wait(lambda: table._edit_intent.isEnabled())
        table._edit_intent.click()
        second = table._intent_editor
        assert second is not None and second.path == path.resolve()
        second.value.setText("NEIGHBOR-CHANGED")
        second.intent.setCurrentIndex(second.intent.findData("cell"))
        second.save.click()
        wait(lambda: table._model.page_rows and table._model.page_rows[0][3] == "NEIGHBOR-CHANGED")
        assert table._model.page_rows[1][3] == "N2"
        assert table._model.page_rows[1][2] == "2026-09-01"
        assert path.read_text(encoding="utf-8-sig").splitlines()[1].endswith("2026-01-02,N1")
    finally:
        table.close()


def test_two_scope_columns_reopen_revoke_and_stale_manual_protection(tmp_path, qapp):
    from omnicrawler.gui.views.intent_editor import IntentEditor
    from omnicrawler.review.edit_intents import EditIntentLedger
    from omnicrawler.state import StateStore

    work = tmp_path / "work"
    out = work / "output"
    out.mkdir(parents=True)
    path = out / "records.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["record_id", "region", "segment", "price", "unit"])
        writer.writerow(["r1", "north", "metal", "12", "kg"])
        writer.writerow(["r2", "south", "metal", "10", "kg"])
        writer.writerow(["r3", "north", "plastic", "8", "kg"])
    (out / "records.jsonl").write_text("", encoding="utf-8")
    with StateStore(work / "state.sqlite3") as state:
        state.start_run("purchase", "task.json")

    def export_rows(name):
        with (out / name).open(encoding="utf-8-sig", newline="") as stream:
            return {row["record_id"]: row for row in csv.DictReader(stream)}

    manual = IntentEditor(None, path, "r1", "price", "12", "north", "region")
    manual.value.setText("99")
    manual.intent.setCurrentIndex(manual.intent.findData("cell"))
    manual.save.click()
    assert manual.result() == manual.DialogCode.Accepted, manual.status.text()
    first = IntentEditor(None, path, "r1", "price", "12", "north", "region")
    first.value.setText("15")
    first.intent.setCurrentIndex(first.intent.findData("rule"))
    first.save.click()
    assert first.result() == first.DialogCode.Accepted, first.status.text()
    second = IntentEditor(None, path, "r1", "unit", "kg", "metal", "segment")
    second.value.setText("ton")
    second.intent.setCurrentIndex(second.intent.findData("rule"))
    second.save.click()
    assert second.result() == second.DialogCode.Accepted, second.status.text()
    rows = export_rows("effective-rule.csv")
    assert rows["r1"]["price"] == "99" and rows["r1"]["unit"] == "ton"
    assert rows["r2"]["unit"] == "ton" and rows["r2"]["price"] == "10"
    assert rows["r3"]["price"] == "15" and rows["r3"]["unit"] == "kg"
    # Reopen the GUI and state, revoke one rule, and export from a new desktop cell edit.
    with StateStore(work / "state.sqlite3") as state:
        ledger = EditIntentLedger(state)
        events = ledger.events(str(path.resolve()))
        unit_event = next(e["event_id"] for e in events if e["kind"] == "rule" and e["field"] == "unit")
        ledger.revoke(event_id="revoke-unit-gui", project=str(path.resolve()), target_op=unit_event, actor="bob")
    reopened = IntentEditor(None, path, "r3", "unit", "kg", "north", "region")
    reopened.value.setText("kg")
    reopened.intent.setCurrentIndex(reopened.intent.findData("batch"))
    reopened.scope.setText("plastic")
    reopened.save.click()
    assert reopened.result() != reopened.DialogCode.Accepted  # scope_value must match target
    # A stale dialog prepared on the old version is rejected after CSV bytes change.
    stale = IntentEditor(None, path, "r1", "price", "99", "north", "region", base_value="12")
    stale.value.setText("77")
    stale.intent.setCurrentIndex(stale.intent.findData("cell"))
    raw = path.read_bytes().replace(b"r3,north,plastic,8,kg", b"r3,north,plastic,8,kg\n")
    path.write_bytes(raw)
    stale.save.click()
    assert stale.result() != stale.DialogCode.Accepted
    assert "新版本" in stale.status.text() or "切换" in stale.status.text()
    with StateStore(work / "state.sqlite3") as state:
        ledger = EditIntentLedger(state)
        effective = ledger.write_effective_csv(project=str(path.resolve()), source=str(path),
                                               target=str(out / "effective-after-revoke.csv"), scope_field="segment")
    rows = export_rows("effective-after-revoke.csv")
    assert rows["r1"]["price"] == "99" and rows["r1"]["unit"] == "kg"
    assert rows["r2"]["unit"] == "kg" and rows["r2"]["price"] == "10"
    assert rows["r3"]["price"] == "15" and rows["r3"]["unit"] == "kg"
    assert effective["rule_fields"] == 1
    # New version (bytes changed): a fresh desktop cell edit reactivates the ledger;
    # long-term rules still apply, while the previous version's manual cell does not leak.
    new_version = IntentEditor(None, path, "r3", "price", "8", "north", "region")
    new_version.value.setText("8")
    new_version.intent.setCurrentIndex(new_version.intent.findData("cell"))
    new_version.save.click()
    assert new_version.result() == new_version.DialogCode.Accepted, new_version.status.text()
    rows = export_rows("effective-cell.csv")
    assert rows["r1"]["price"] == "15" and rows["r1"]["unit"] == "kg"
    assert rows["r2"]["price"] == "10" and rows["r2"]["unit"] == "kg"
    assert rows["r3"]["price"] == "8" and rows["r3"]["unit"] == "kg"
