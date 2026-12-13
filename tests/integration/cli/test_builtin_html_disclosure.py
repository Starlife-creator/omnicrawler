"""No-install HTML: report cuts during extraction, never infer them from output lengths."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from omnicrawler import Pipeline, cli
from omnicrawler.commands import run_task
from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.extraction.extractors import HTMLProcessor
from omnicrawler.services.application_service import ApplicationService


def _task(folder: Path, sizes: list[int], *, explicit: bool = False) -> Path:
    names = []
    for index, size in enumerate(sizes):
        name = f"private-{index}.html"
        names.append(name)
        (folder / name).write_text(f'<html><head><meta charset="UTF-8"></head><body><article><span>{"字" * size}</span></article></body></html>', encoding="utf-8")
    task = folder / "task.yaml"
    task.write_text(yaml.safe_dump({
        "project": {"name": "fallback-hint", "workspace": "work"},
        "source": {"kind": "file", "local_files": names},
        "extract": {"mode": "html", "item_selector": "article",
                    "fields": {"text": {"selector": "span"}} if explicit else {}},
        "crawl": {"concurrency": 1},
    }), encoding="utf-8")
    return task


def test_fallback_text_limit_is_disclosed_once_without_echoing_inputs(tmp_path, capsys):
    task = _task(tmp_path, [4999, 5000, 5001, 5100])
    result = run_task.execute(str(task), "run", strict=True)
    assert result["status"] == "succeeded"
    rows = [json.loads(s) for s in Path(result["export"]["files"]["jsonl"]).read_bytes().splitlines()]
    assert sorted(len(r["data"]["text"]) for r in rows) == [4999, 5000, 5000, 5000]
    assert all(set(r["data"]) == {"url", "title", "heading", "text"} for r in rows)
    assert result["html_fallback_text_truncations"] == 2
    assert json.loads(Path(result["pipeline_summary"]).read_bytes())["html_fallback_text_truncations"] == 2
    notices = [line for line in capsys.readouterr().out.splitlines() if "正文截断" in line]
    assert len(notices) == 1 and "2 次" in notices[0] and "5000" in notices[0] and "extract.fields" in notices[0]
    assert all(value not in notices[0] for value in ("字字", "private-", "file:", str(tmp_path)))


@pytest.mark.parametrize("explicit,size", [(False, 4999), (False, 5000), (True, 5001)])
def test_no_inference_from_length_or_field_name(tmp_path, capsys, explicit, size):
    task = _task(tmp_path, [size], explicit=explicit)
    result = run_task.execute(str(task), "run", strict=True)
    assert result["status"] == "succeeded"
    assert "html_fallback_text_truncations" not in result
    assert "正文截断" not in capsys.readouterr().out
    if explicit:
        row = json.loads(Path(result["export"]["files"]["jsonl"]).read_bytes())
        assert len(row["data"]["text"]) == size


def test_multiple_items_in_one_response_count_extractions_not_pages(tmp_path):
    task = _task(tmp_path, [1])
    processor = HTMLProcessor(load_config(task))
    url = "https://example.invalid/fixture"
    html = "".join(f"<article>{'a' * n}</article>" for n in (5000, 5001, 5002))
    response = FetchResult(CrawlRequest(url), url, 200, {"content-type": "text/html"}, html.encode(), 0)
    result = processor.process(response)
    assert [len(row.data["text"]) for row in result.records] == [5000, 5000, 5000]
    assert result.html_fallback_text_truncations == 2


def test_reusing_pipeline_does_not_carry_over_truncations(tmp_path):
    task = _task(tmp_path, [5001])
    with Pipeline(load_config(task)) as pipeline:
        first = pipeline.run()
        resumed = pipeline.run(resume=True)
        (tmp_path / "private-0.html").write_text("<article>short</article>", encoding="utf-8")
        second = pipeline.run()
    assert first["status"] == second["status"] == "succeeded"
    assert first["html_fallback_text_truncations"] == 1
    assert resumed["run_id"] != first["run_id"]
    assert "html_fallback_text_truncations" not in resumed
    assert "html_fallback_text_truncations" not in second


def test_builtin_export_without_run_id_can_include_both_runs(tmp_path):
    task = _task(tmp_path, [45])
    service = ApplicationService(task)
    first = service.run()
    (tmp_path / "private-0.html").write_text("<article><span>updated</span></article>", encoding="utf-8")
    second = service.run()
    assert first["status"] == second["status"] == "succeeded"

    def ids(export):
        path = Path(export["files"]["jsonl"])
        return [json.loads(line)["run_id"] for line in path.read_bytes().splitlines()]

    assert ids(service.export(second["run_id"])) == [second["run_id"]]
    assert sorted(ids(service.export())) == sorted([first["run_id"], second["run_id"]])


def test_export_help_explains_working_set_without_changing_default(capsys):
    parser = cli.build_parser()
    assert parser.parse_args(["export", "-c", "sample.yaml"]).run_id is None
    with pytest.raises(SystemExit) as stopped:
        parser.parse_args(["export", "--help"])
    assert stopped.value.code == 0
    help_text = "".join(capsys.readouterr().out.split())
    assert "缺省导出最近一次" not in help_text
    assert all(word in help_text for word in ("工作区", "累计", "中断", "--run-id", "运行回执"))

def test_zero_record_guidance_never_suggests_an_unscoped_export(tmp_path, capsys):
    task = _task(tmp_path, [17])
    (tmp_path / "private-0.html").write_text("<p>No articles</p>", encoding="utf-8")
    result = run_task.execute(str(task), "run", strict=True)
    assert (result["processed"], result["records"], result["exit_code"]) == (1, 0, 1)
    text = capsys.readouterr().out
    assert "目标那一轮运行回执" in text and "工作区" in text
    commands = [line for line in text.splitlines() if "omnicrawler export " in line]
    assert len(commands) == 1 and "--run-id <目标运行 ID>" in commands[0]
    assert "本次运行 ID" not in commands[0]
