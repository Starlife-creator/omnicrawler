from __future__ import annotations

import csv
import hashlib
import json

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
    result = merge(plan, {"first-1", "first-3"})
    with result.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["heading"] for r in rows] == ["Item 0", "Item 1", "", "Item 3", "", ""]
    assert all(r["other"] == "a\nb" for r in rows)
    assert path.read_bytes() == before
    later = delivery(tmp_path / "later", "second")
    reuse = Lesson(later, "second", "heading", "second-2", rule_file=result.with_name("review.json"))
    assert [p.record_id for p in preview(reuse).changes] == ["second-1", "second-2", "second-3"]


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


def test_desktop_correction_and_undo(qapp, tmp_path):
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
