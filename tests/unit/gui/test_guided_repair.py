from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil

import pytest


def delivery(root, owner="first", conflict=False):
    out = root / "output"
    out.mkdir(parents=True)
    raw = root / "raw"
    raw.mkdir()
    path = out / "records.csv"
    with (out / "records.jsonl").open("w", encoding="utf-8") as log, path.open(
        "w", newline="", encoding="utf-8-sig"
    ) as f, (out / "responses.csv").open("w", newline="", encoding="utf-8") as r:
        w, responses = csv.writer(f), csv.writer(r)
        w.writerow(["record_id", "source_url", "heading", "other"])
        responses.writerow(["final_url", "content_sha256", "status_code", "content_type", "raw_path", "size_bytes"])
        for i in range(6):
            key = f"{owner}-{i}"
            url = ("https://other.test/" if i == 5 else "https://site.test/") + str(i)
            title = "Wrong" if conflict and i == 0 else "Item 0" if i == 0 else ""
            w.writerow([key, url, title, "a\nb"])
            fp = hashlib.sha256(url.encode()).hexdigest()
            log.write(json.dumps(dict(record_id=key, source_url=url, run_id=owner, request_fingerprint=fp,
                                      data={"heading": title})) + "\n")
            html = f'<h2 class="headline">Item {i}</h2>'.encode()
            if i == 4:
                html *= 2
            sha = hashlib.sha256(html).hexdigest()
            (raw / f"{fp}_{sha[:12]}.html").write_bytes(html)
            responses.writerow([url, sha, 200, "text/html", raw / f"{fp}_{sha[:12]}.html", len(html)])
    return path


def test_learn_preview_merge_reuse(tmp_path):
    from omnicrawler.services.guided_repair import Lesson, merge, preview
    path = delivery(tmp_path)
    before = path.read_bytes()
    lesson = Lesson(path, "first", "heading", "first-1", "Item 1")
    plan = preview(lesson)
    assert [p.value for p in plan.changes] == ["Item 1", "Item 2", "Item 3"]
    assert plan.controls == 1
    result = merge(plan, {"first-1", "first-3"}, teach=True)
    assert json.loads(result.with_name("review.json").read_text(encoding="utf-8"))["teaching_consent"] is True
    with result.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["heading"] for r in rows] == ["Item 0", "Item 1", "", "Item 3", "", ""]
    assert all(r["other"] == "a\nb" for r in rows)
    assert path.read_bytes() == before
    later = delivery(tmp_path / "later", "second")
    reuse = Lesson(later, "second", "heading", "second-2", rule_file=result.with_name("review.json"))
    assert [p.record_id for p in preview(reuse).changes] == ["second-1", "second-2", "second-3"]

def test_teaching_consent_defaults_to_no_reuse_but_keeps_manual_review(tmp_path):
    from omnicrawler.services.guided_repair import Lesson, merge, preview
    path = delivery(tmp_path)
    result = merge(preview(Lesson(path, "first", "heading", "first-1", "Item 1")), {"first-1"})
    review = result.with_name("review.json")
    assert json.loads(review.read_text(encoding="utf-8"))["teaching_consent"] is False
    with result.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [row["heading"] for row in rows] == ["Item 0", "Item 1", "", "", "", ""]
    later = delivery(tmp_path / "later", "second")
    reuse = Lesson(later, "second", "heading", "second-2", rule_file=review)
    with pytest.raises(ValueError, match="未同意用于长期教学"):
        preview(reuse)

@pytest.mark.parametrize("value", [0, "", None, "false", [], {}])
def test_non_boolean_teaching_consent_is_not_consent(tmp_path, value):
    from omnicrawler.services.guided_repair import Lesson, merge, preview
    path = delivery(tmp_path)
    result = merge(preview(Lesson(path, "first", "heading", "first-1", "Item 1")), {"first-1"}, teach=True)
    review = result.with_name("review.json")
    receipt = json.loads(review.read_text(encoding="utf-8"))
    receipt["teaching_consent"] = value
    review.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
    later = delivery(tmp_path / "later", "second")
    reuse = Lesson(later, "second", "heading", "second-2", rule_file=review)
    with pytest.raises(ValueError, match="未同意用于长期教学"):
        preview(reuse)


def test_withdraw_teaching_keeps_manual_review_and_blocks_future_reuse(tmp_path):
    from omnicrawler.services.guided_repair import Lesson, merge, preview, withdraw_teaching
    path = delivery(tmp_path)
    result = merge(preview(Lesson(path, "first", "heading", "first-1", "Item 1")),
                   {"first-1", "first-3"}, teach=True)
    review = result.with_name("review.json")
    review_before, review_sha = review.read_bytes(), hashlib.sha256(review.read_bytes()).hexdigest()
    csv_before = result.read_bytes()
    marker = withdraw_teaching(review)
    assert marker == review.with_name("withdrawn.json")
    assert json.loads(marker.read_text(encoding="utf-8"))["review_sha256"] == review_sha
    assert review.read_bytes() == review_before and result.read_bytes() == csv_before
    with result.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [row["heading"] for row in rows] == ["Item 0", "Item 1", "", "Item 3", "", ""]
    marker_before = marker.read_bytes()
    assert withdraw_teaching(review) == marker and marker.read_bytes() == marker_before
    later = delivery(tmp_path / "later", "second")
    reuse = Lesson(later, "second", "heading", "second-2", rule_file=review)
    with pytest.raises(ValueError, match="已撤回"):
        preview(reuse)
    assert not (later.parent / "reviews").exists()
    with pytest.raises(ValueError, match="review.json"):
        withdraw_teaching(result)

def test_withdrawal_blocks_copy_and_hardlink_aliases_in_same_reviews(tmp_path):
    from omnicrawler.services.guided_repair import Lesson, merge, preview, withdraw_teaching
    path = delivery(tmp_path)
    result = merge(preview(Lesson(path, "first", "heading", "first-1", "Item 1")), {"first-1"}, teach=True)
    review = result.with_name("review.json")
    withdrawn = withdraw_teaching(review)
    copied_dir = review.parent.parent / "copied"
    copied_dir.mkdir()
    copied = copied_dir / "review.json"
    shutil.copy2(review, copied)
    candidates = [copied]
    hard_dir = review.parent.parent / "hardlink"
    hard_dir.mkdir()
    hardlink = hard_dir / "review.json"
    try:
        os.link(review, hardlink)
    except OSError:
        hardlink = None
    if hardlink is not None:
        candidates.append(hardlink)
    for index, candidate in enumerate(candidates):
        later = delivery(tmp_path / f"later-{index}", "second")
        reuse = Lesson(later, "second", "heading", "second-2", rule_file=candidate)
        with pytest.raises(ValueError, match="已撤回"):
            preview(reuse)
        assert not (later.parent / "reviews").exists()
    assert withdrawn.is_file()


@pytest.mark.parametrize("where", ["reviews/backup/nested", "backup", "other/reviews/clone"])
def test_review_copies_cannot_supply_consent(tmp_path, where):
    from omnicrawler.services.guided_repair import Lesson, merge, preview, withdraw_teaching
    path = delivery(tmp_path)
    result = merge(preview(Lesson(path, "first", "heading", "first-1", "Item 1")), {"first-1"}, teach=True)
    review = result.with_name("review.json")
    clone = tmp_path / where / "review.json"
    clone.parent.mkdir(parents=True)
    shutil.copy2(review, clone)
    shutil.copy2(result, clone.with_name("reviewed.csv"))
    later = delivery(tmp_path / "new", "second")
    candidate = Lesson(later, "second", "heading", "second-2", rule_file=clone)
    original = Lesson(later, "second", "heading", "second-2", rule_file=review)
    prior = preview(original)
    old = result.read_bytes(), later.read_bytes()
    withdraw_teaching(review)
    with pytest.raises(ValueError, match="已撤回|原始复核"):
        preview(candidate)
    with pytest.raises(ValueError, match="已撤回"):
        merge(prior, {"second-1"})
    assert not (later.parent.parent / "reviews").exists()
    assert old == (result.read_bytes(), later.read_bytes())


def test_withdrawal_during_merge_prevents_publish(tmp_path, monkeypatch):
    from omnicrawler.services import guided_repair as gr
    path = delivery(tmp_path)
    result = gr.merge(gr.preview(gr.Lesson(path, "first", "heading", "first-1", "Item 1")), {"first-1"}, teach=True)
    review = result.with_name("review.json")
    later = delivery(tmp_path / "new", "second")
    plan = gr.preview(gr.Lesson(later, "second", "heading", "second-2", rule_file=review))
    original = gr.excel_safe

    def withdraw_before_publish(*args, **kwargs):
        gr.withdraw_teaching(review)
        return original(*args, **kwargs)

    monkeypatch.setattr(gr, "excel_safe", withdraw_before_publish)
    with pytest.raises(ValueError, match="已撤回"):
        gr.merge(plan, {"second-1"})
    assert not list((later.parent.parent / "reviews").glob("*/reviewed.csv"))


def test_withdrawn_legacy_review_deep_copies_stay_non_reusable(tmp_path):
    from omnicrawler.services.guided_repair import Lesson, merge, preview, withdraw_teaching
    path = delivery(tmp_path)
    result = merge(preview(Lesson(path, "first", "heading", "first-1", "Item 1")), {"first-1"}, teach=True)
    review = result.with_name("review.json")
    receipt = json.loads(review.read_text(encoding="utf-8"))
    receipt.pop("teaching_scope")
    review.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
    withdraw_teaching(review)
    clones = []
    for where in ("reviews/backup/nested", "backup"):
        clone = tmp_path / where / "review.json"
        clone.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(review, clone)
        shutil.copy2(result, clone.with_name("reviewed.csv"))
        clones.append(clone)
    alias = tmp_path / "reviews" / "copy" / "review.json"
    alias.parent.mkdir()
    shutil.copy2(review, alias)
    shutil.copy2(result, alias.with_name("reviewed.csv"))
    later = delivery(tmp_path / "new", "second")
    for candidate in clones:
        with pytest.raises(ValueError, match="原始复核"):
            preview(Lesson(later, "second", "heading", "second-2", rule_file=candidate))
    with pytest.raises(ValueError, match="已撤回"):
        preview(Lesson(later, "second", "heading", "second-2", rule_file=alias))
    assert not (tmp_path / "new" / "reviews").exists()


def test_delivery_changes_while_rechecking_teaching_rule(tmp_path, monkeypatch):
    from omnicrawler.services import guided_repair as gr
    first = gr.Lesson(delivery(tmp_path), "first", "heading", "first-1", "Item 1")
    review = gr.merge(gr.preview(first), {"first-1"}, teach=True).with_name("review.json")
    later = delivery(tmp_path / "new", "second")
    plan = gr.preview(gr.Lesson(later, "second", "heading", "second-2", rule_file=review))
    original = gr._read_rule

    def change(*args):
        result = original(*args)
        if list((later.parent.parent / "reviews").glob("*/review.json")):
            later.write_bytes(b"replacement")
        return result

    monkeypatch.setattr(gr, "_read_rule", change)
    with pytest.raises(ValueError, match="原始交付已改变"):
        gr.merge(plan, {"second-1"})
    assert not list((later.parent.parent / "reviews").glob("*/reviewed.csv"))


def test_legacy_review_without_consent_field_remains_reusable(tmp_path):
    from omnicrawler.services.guided_repair import Lesson, merge, preview
    path = delivery(tmp_path / "old")
    result = merge(preview(Lesson(path, "first", "heading", "first-1", "Item 1")), {"first-1"}, teach=True)
    review = result.with_name("review.json")
    receipt = json.loads(review.read_text(encoding="utf-8"))
    receipt.pop("teaching_consent")
    review.write_text(json.dumps(receipt), encoding="utf-8")
    later = delivery(tmp_path / "newer", "second")
    with pytest.raises(ValueError, match="未同意"):
        preview(Lesson(later, "second", "heading", "second-2", rule_file=review))
    receipt.pop("teaching_scope")
    review.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
    later = delivery(tmp_path / "later", "second")
    reuse = Lesson(later, "second", "heading", "second-2", rule_file=review)
    assert [change.record_id for change in preview(reuse).changes] == ["second-1", "second-2", "second-3"]

def test_withdraw_rejects_forged_receipt_and_mismatched_csv(tmp_path):
    from omnicrawler.services.guided_repair import Lesson, merge, preview, withdraw_teaching
    forged = tmp_path / "reviews" / "forged"
    forged.mkdir(parents=True)
    review = forged / "review.json"
    review.write_text(json.dumps({"rule": {}}), encoding="utf-8")
    (forged / "reviewed.csv").write_text("not a receipt", encoding="utf-8")
    with pytest.raises(ValueError, match="回执不完整"):
        withdraw_teaching(review)
    assert not (forged / "withdrawn.json").exists()
    path = delivery(tmp_path / "real")
    result = merge(preview(Lesson(path, "first", "heading", "first-1", "Item 1")), {"first-1"})
    real = result.with_name("review.json")
    receipt = json.loads(real.read_text(encoding="utf-8"))
    receipt["csv_sha256"] = "0" * 64
    real.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="摘要不一致"):
        withdraw_teaching(real)
    assert not real.with_name("withdrawn.json").exists()


def test_conflict_changed_source_and_cancel(tmp_path):
    from omnicrawler.services.guided_repair import Lesson, merge, preview
    path = delivery(tmp_path)
    lesson = Lesson(path, "first", "heading", "first-1", "Item 1")
    plan = preview(lesson)
    with pytest.raises(InterruptedError):
        merge(plan, {"first-1"}, lambda: True)
    for file in (tmp_path / "raw").glob("*.html"):
        file.write_bytes(b"changed")
    with pytest.raises(ValueError):
        merge(plan, {"first-1"})
    assert not (tmp_path / "reviews").exists()
    bad = delivery(tmp_path / "bad", conflict=True)
    with pytest.raises(ValueError):
        preview(Lesson(bad, "first", "heading", "first-1", "Item 1"))


@pytest.mark.parametrize("consent", [False, True])
def test_desktop_correction_and_undo(qapp, tmp_path, consent):
    from time import monotonic, sleep

    from PySide6.QtCore import Qt

    from omnicrawler.gui.views.result_table import ResultTable

    def wait(condition):
        end = monotonic() + 10
        while not condition():
            assert monotonic() < end
            qapp.processEvents()
            sleep(0.002)

    path = delivery(tmp_path)
    table = ResultTable()
    table.load_csv(path, delivery_evidence=("first", path.with_suffix(".jsonl")))
    wait(lambda: table._model.has_index)
    table._gaps.setCurrentIndex(table._gaps.findData(2))
    table._table.setCurrentIndex(table._proxy.index(0, 2))
    wait(lambda: table._evidence_worker is None)
    table._teach.click()
    panel = table._lesson
    assert panel.consent.isChecked() is False and panel.withdraw.isEnabled()
    panel.consent.setChecked(consent)
    panel.answer.setText("Item 1")
    panel.try_rule.click()
    wait(lambda: panel.worker is None)
    assert panel.grid.rowCount() == 3
    panel.grid.item(1, 0).setCheckState(Qt.CheckState.Checked)
    panel.apply.click()
    wait(lambda: table.current_path != path and table._model.has_index)
    assert table._model.page_rows[1][2] == "Item 1"
    assert table._model.page_rows[2][2] == "Item 2"
    assert table._model.page_rows[3][2] == ""
    assert table._delivery_evidence is None
    receipts = list((tmp_path / "reviews").glob("*/review.json"))
    assert len(receipts) == 1
    assert json.loads(receipts[0].read_text(encoding="utf-8"))["teaching_consent"] is consent
    table._table.setCurrentIndex(table._proxy.index(2, 2))
    assert "h2.headline" in table._evidence.toPlainText()
    assert "SHA-256" in table._evidence.toPlainText()
    table._table.setCurrentIndex(table._proxy.index(3, 2))
    assert "h2.headline" not in table._evidence.toPlainText()
    table._undo_review.click()
    wait(lambda: table.current_path == path and table._model.has_index)
    assert table._model.page_rows[1][2] == ""
    assert table._delivery_evidence == ("first", path.with_suffix(".jsonl"))
    table.close()


def test_cancel_during_write_and_reject_changed_delivery(tmp_path):
    from omnicrawler.services.guided_repair import Lesson, merge, preview

    path = delivery(tmp_path)
    plan = preview(Lesson(path, "first", "heading", "first-1", "Item 1"))
    folder = tmp_path / "reviews"
    with pytest.raises(InterruptedError):
        merge(plan, {"first-1"}, lambda: any(folder.glob("*/reviewed.csv")))
    assert not list(folder.iterdir())
    path.write_bytes(path.read_bytes().replace(b"a\nb", b"a\nc"))
    with pytest.raises(ValueError):
        merge(plan, {"first-1"})
    assert not list(folder.iterdir())


def test_ownership_and_multiple_items_are_not_guessed(tmp_path):
    from omnicrawler.services.guided_repair import Lesson, preview

    path = delivery(tmp_path)
    with pytest.raises(ValueError):
        preview(Lesson(path, "other", "heading", "first-1", "Item 1"))
    log = path.with_suffix(".jsonl")
    extra = json.loads(log.read_text(encoding="utf-8").splitlines()[1])
    extra["record_id"] = "another"
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps(extra) + "\n")
    with pytest.raises(ValueError):
        preview(Lesson(path, "first", "heading", "first-1", "Item 1"))


def test_reload_cancels_pending_lesson(qapp, tmp_path, monkeypatch):
    from threading import Event
    from time import monotonic, sleep

    from omnicrawler.gui.views import guided_repair
    from omnicrawler.gui.views.result_table import ResultTable

    def wait(condition):
        end = monotonic() + 10
        while not condition():
            assert monotonic() < end
            qapp.processEvents()
            sleep(0.002)

    started, stopped = Event(), Event()

    def slow_preview(lesson, cancelled):
        started.set()
        end = monotonic() + 5
        while not cancelled() and monotonic() < end:
            sleep(0.002)
        if cancelled():
            stopped.set()
        raise InterruptedError

    monkeypatch.setattr(guided_repair, "preview", slow_preview)
    path = delivery(tmp_path)
    other = delivery(tmp_path / "second", "second")
    table = ResultTable()
    table.load_csv(path, delivery_evidence=("first", path.with_suffix(".jsonl")))
    wait(lambda: table._model.has_index)
    table._table.setCurrentIndex(table._proxy.index(1, 2))
    table._teach.click()
    table._lesson.answer.setText("Item 1")
    table._lesson.try_rule.click()
    wait(started.is_set)
    table.load_csv(other)
    wait(lambda: stopped.is_set() and table._model.has_index and not table._workers_running())
    assert table.current_path == other and table._lesson is None
    assert not (tmp_path / "reviews").exists()
    table.close()


@pytest.mark.parametrize("variant", ["missing", "no-host", "wrong-sha", "unbound-quality", "cancel", "no-quality", "other-field", "other-rule", "matches", "wrong-owner"])
def test_native_html_field_absence_needs_explicit_same_field_evidence(tmp_path, monkeypatch, variant):
    from omnicrawler.services.guided_repair import Lesson, preview

    path = delivery(tmp_path)
    jsonl = path.with_suffix(".jsonl")
    rows = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines()]
    selected = rows[1]
    selected["data"].pop("heading")
    selected["record_type"] = "html_item"
    selected["evidence"] = {
        "heading": {
            "raw_value": None, "clean_value": None, "matches": 0,
            "selector": ".legacy", "rule": {"selector": ".legacy"},
        },
        "_quality": {
            "missing_fields": ["heading"],
            "field_checks": {"heading": {"presence": "missing"}},
        },
    }
    if variant == "no-quality":
        del selected["evidence"]["_quality"]
    elif variant == "other-field":
        selected["evidence"]["_quality"]["missing_fields"] = ["other"]
    elif variant == "other-rule":
        selected["evidence"]["heading"]["rule"]["selector"] = ".other"
    elif variant == "matches":
        selected["evidence"]["heading"]["matches"] = 1
    elif variant == "wrong-owner":
        selected["run_id"] = "other"
    jsonl.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    lesson = Lesson(path, "first", "heading", "first-1", "Item 1")
    if variant in {"missing", "wrong-sha", "unbound-quality", "cancel"}:
        from omnicrawler.state import StateStore

        with StateStore(tmp_path / "state.sqlite3") as state:
            owner = state.start_run("owned", str(tmp_path / "task.json"))
            for row in rows:
                row["run_id"] = owner
            jsonl.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            with path.with_name("responses.csv").open(encoding="utf-8") as stream:
                response = next(row for row in csv.DictReader(stream)
                                if row["final_url"] == selected["source_url"])
            with state.conn:
                state.conn.execute(
                    "INSERT INTO records(record_id,run_id,request_fingerprint,source_url,record_type,"
                    "data_json,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (selected["record_id"], owner, selected["request_fingerprint"], selected["source_url"],
                     "html_item", json.dumps(selected["data"]),
                     json.dumps(selected["evidence"] if variant != "unbound-quality" else {}), "2026-12-16"),
                )
            state.save_checkpoint(owner, "extract", "step:" + selected["request_fingerprint"],
                                  {"builtin_html": True, "input_material": "local_archive_written",
                                   "input_content_sha256": "0" * 64 if variant == "wrong-sha"
                                   else response["content_sha256"]})
            state.finish_run(owner, "succeeded", {"status": "succeeded"})
        lesson = Lesson(path, owner, "heading", "first-1", "Item 1")
    if variant == "missing":
        assert [change.value for change in preview(lesson).changes] == ["Item 1", "Item 2", "Item 3"]
    elif variant == "cancel":
        from omnicrawler.services import guided_repair

        plan = preview(lesson)
        armed = False
        connect = guided_repair.sqlite3.connect

        def opened(*args, **kwargs):
            nonlocal armed
            db = connect(*args, **kwargs)
            if isinstance(args[0], str) and args[0].endswith("?mode=ro"):
                armed = True
            return db

        monkeypatch.setattr(guided_repair.sqlite3, "connect", opened)
        with pytest.raises(InterruptedError, match="已取消补采"):
            preview(lesson, lambda: armed)
        assert armed
        armed = False
        with pytest.raises(InterruptedError, match="已取消补采"):
            guided_repair.merge(plan, {"first-1"}, lambda: armed)
        assert armed
    else:
        rejection = "内置 HTML 回执" if variant in {"no-host", "wrong-sha", "unbound-quality"} else "交付归属或字段值不一致"
        with pytest.raises(ValueError, match=rejection):
            preview(lesson)
    assert not (tmp_path / "reviews").exists()


def test_preview_exposes_unresolved_gap_ids(tmp_path):
    from omnicrawler.services.guided_repair import Lesson, preview
    path = delivery(tmp_path)
    plan = preview(Lesson(path, "first", "heading", "first-1", "Item 1"))
    assert plan.unresolved == ("first-4",)
    assert {item.record_id for item in plan.changes} == {"first-1", "first-2", "first-3"}


def test_guided_repair_shows_unresolved_as_manual_check(qapp, tmp_path):
    from omnicrawler.gui.views.guided_repair import GuidedRepair
    from omnicrawler.services.guided_repair import Lesson, preview
    path = delivery(tmp_path)
    lesson = Lesson(path, "first", "heading", "first-1", "Item 1")
    panel = GuidedRepair(None, lesson, "example")
    panel.plan = preview(lesson)
    panel._counts()
    assert "需人工必查" in panel.count.text() and "1" in panel.count.text()
    panel.close()
