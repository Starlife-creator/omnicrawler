"""The host preflight can prove empty search roots; presence never proves a working provider."""
from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

import pytest

from omnicrawler.commands.run_task import execute
from omnicrawler.core.config import load_config
from omnicrawler.pipeline_ops.plan_compiler import compile_task_plan
from omnicrawler.pipeline_ops.preflight import run_preflight
from omnicrawler.pipeline_ops.task_ir import TaskIR

_METHOD = "fixture-local-method"
_EXTRA = {"plugin_exporters": [_METHOD]}
_OPTIONAL = {**_EXTRA, "optional_plugin_exporters": [_METHOD.upper()]}


def _task(folder: Path, extra: dict[str, Any]) -> Path:
    (folder / "fixture.json").write_text('[{"ref":"notice-1"}]', encoding="utf-8")
    path = folder / "task.yaml"
    path.write_text(json.dumps({
        "project": {"name": "fixture", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["fixture.json"]},
        "crawl": {"max_pages": 1, "concurrency": 1},
        "extract": {"mode": "json", "item_path": "$[*]"},
        **extra,
    }), encoding="utf-8")
    return path


def _probe(path: Path) -> dict[str, dict[str, Any]]:
    cfg = load_config(path)
    assert cfg.root == path.parent
    content = path.read_bytes()
    report = run_preflight(cfg)
    assert not cfg.workspace.exists()
    assert path.read_bytes() == content
    rows = [row for row in report["checks"] if row["code"].startswith("plugin_data_")]
    local = [row for row in report["checks"] if row["code"] == "local_dependencies"]
    assert len(rows) == len({row["code"] for row in rows})
    rendered = json.dumps(rows, ensure_ascii=False)
    assert _METHOD not in rendered and "private-directory" not in rendered
    assert path.parent.name not in rendered and all(row["fix"] is None for row in rows)
    assert report["ok"] == (not any(row["status"] == "error" for row in rows + local))
    return {row["code"]: row for row in rows}


@pytest.mark.parametrize(("role", "extra"), [
    ("source.kind", {"source": {"kind": _METHOD, "local_files": ["fixture.json"]}}),
    ("extract.mode", {"extract": {"mode": _METHOD}}),
    ("extract.parser", {"extract": {"parser": _METHOD}}),
    ("extract.extractor", {"extract": {"extractor": _METHOD}}),
    ("transformers", {"transformers": [{"name": _METHOD}]}),
    ("outputs.exporter", {"outputs": {"exporter": _METHOD}}),
    ("outputs.plugin_exporters", {"outputs": _EXTRA}),
])
@pytest.mark.parametrize("empty_dirs", [False, True])
def test_required_data_roles_report_proven_local_gap(tmp_path: Path, role: str, extra: dict[str, Any],
                                                     empty_dirs: bool) -> None:
    if empty_dirs:
        for name in ("plugins", "plugins_installed"):
            (tmp_path / name).mkdir()
    checks = _probe(_task(tmp_path, extra))
    assert set(checks) == {"plugin_data_required"}
    row = checks["plugin_data_required"]
    assert row["status"] == "error" and role in row["message"]


@pytest.mark.parametrize("extra", [
    {}, {"plugins": {"enabled_market_plugins": [_METHOD]}}, {"plugins": {"paths": []}},
    {"auth": {"provider": "form"}}, {"outputs": {"plugin_exporters": ["default"]}},
    {"extract": {"mode": _METHOD, "extractor": "component-article"}},
])
def test_no_active_direct_method_is_not_a_missing_plugin(tmp_path: Path, extra: dict[str, Any]) -> None:
    assert _probe(_task(tmp_path, extra)) == {}


@pytest.mark.parametrize("extra", [
    {"outputs": _OPTIONAL},
    {"outputs": _EXTRA, "plugins": {"fail_open": True}},
])
def test_supplement_is_a_warning_not_an_install_or_block(tmp_path: Path, extra: dict[str, Any]) -> None:
    checks = _probe(_task(tmp_path, extra))
    assert set(checks) == {"plugin_data_optional"}
    assert checks["plugin_data_optional"]["status"] == "warning"


@pytest.mark.parametrize("fail_open", [False, True])
def test_primary_deduplicated_with_supplement_is_required_even_if_fail_open(tmp_path: Path, fail_open: bool) -> None:
    checks = _probe(_task(tmp_path, {"plugins": {"fail_open": fail_open},
                                   "outputs": {"exporter": _METHOD, "plugin_exporters": [_METHOD.upper()]}}))
    assert set(checks) == {"plugin_data_required"}
    row = checks["plugin_data_required"]
    assert row["status"] == "error" and "outputs.exporter" in row["message"]
    assert "outputs.plugin_exporters" not in row["message"]


def test_explicitly_disabled_search_can_not_be_rescued_by_install_directory(tmp_path: Path) -> None:
    archive = tmp_path / "plugins_installed"
    archive.mkdir()
    (archive / "notes.txt").write_text("local files do not select a search path", encoding="utf-8")
    checks = _probe(_task(tmp_path, {"plugins": {"paths": []}, "outputs": _OPTIONAL,
                                   "transformers": [_METHOD]}))
    assert checks["plugin_data_optional"]["status"] == "warning"
    row = checks["plugin_data_required"]
    assert row["status"] == "error" and "plugins.paths" in row["message"]
    assert "transformers" in row["message"] and "outputs.plugin_exporters" not in row["message"]


@pytest.mark.parametrize("state", ["nonempty", "custom", "file", "unreadable", "seed_override"])
def test_unconfirmed_search_never_claims_availability_or_absence(
    tmp_path: Path, state: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    extra: dict[str, Any] = {"extract": {"parser": _METHOD}}
    if state == "nonempty":
        (tmp_path / "plugins_installed").mkdir()
        (tmp_path / "plugins_installed/notes.txt").write_text("no extension", encoding="utf-8")
    elif state == "custom":
        extra["plugins"] = {"paths": ["private-directory"]}
    elif state == "file":
        (tmp_path / "private-directory.txt").write_text("not a plugin", encoding="utf-8")
        extra["plugins"] = {"paths": ["private-directory.txt"]}
    elif state == "unreadable":
        original = Path.lstat

        def denied(self: Path) -> Any:
            if self == tmp_path / "plugins":
                raise PermissionError("private-directory")
            return original(self)

        monkeypatch.setattr(Path, "lstat", denied)
    else:
        extra["source"] = {"kind": "file", "local_files": ["fixture.json"],
                           "seed_template_overrides": {"fixture.json": "local-alternative"}}
    checks = _probe(_task(tmp_path, extra))
    assert set(checks) == {"plugin_data_unverified"}
    assert checks["plugin_data_unverified"]["status"] == "warning"
    assert "未核验" in checks["plugin_data_unverified"]["message"]


@pytest.mark.parametrize("outputs", [
    {"exporter": None}, {"exporter": 12}, {"plugin_exporters": [None]}, {"plugin_exporters": [12]},
])
def test_dispatch_normalization_does_not_rewrite_source_plan(tmp_path: Path, outputs: dict[str, Any]) -> None:
    path = _task(tmp_path, {"outputs": outputs})
    plan = compile_task_plan(TaskIR.from_config(load_config(path).raw))
    # The established declaration snapshot only recognizes named string references.
    assert plan.capabilities == ()
    # The exporter path currently normalizes non-string values before resolving the name.
    assert _probe(path)["plugin_data_required"]["status"] == "error"


def test_nonempty_second_root_cannot_be_skipped_for_optional_output(tmp_path: Path) -> None:
    (tmp_path / "plugins").mkdir()
    (tmp_path / "plugins_installed").mkdir()
    (tmp_path / "plugins_installed/notes.txt").write_text("no extension", encoding="utf-8")
    checks = _probe(_task(tmp_path, {"outputs": _OPTIONAL}))
    assert set(checks) == {"plugin_data_unverified"}
    assert "outputs.plugin_exporters" in checks["plugin_data_unverified"]["message"]


def test_seed_override_does_not_obscure_mandatory_transformation(tmp_path: Path) -> None:
    checks = _probe(_task(tmp_path, {
        "source": {"kind": "file", "local_files": ["fixture.json"],
                   "seed_template_overrides": {"fixture.json": "local-alternative"}},
        "extract": {"parser": _METHOD}, "transformers": [_METHOD],
    }))
    assert checks["plugin_data_required"]["status"] == "error"
    assert "transformers" in checks["plugin_data_required"]["message"]
    assert "extract.parser" not in checks["plugin_data_required"]["message"]
    assert checks["plugin_data_unverified"]["status"] == "warning"


@pytest.mark.parametrize("optional", [False, True])
def test_offline_execution_keeps_real_primary_records(tmp_path: Path, optional: bool,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    def no_network(*args: Any, **kwargs: Any) -> None:
        pytest.fail("offline fixtures must not contact the market or target sites")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    path = _task(tmp_path, {"outputs": _OPTIONAL} if optional else {})
    checks = _probe(path)
    assert set(checks) == ({"plugin_data_optional"} if optional else set())
    result = execute(str(path), "run", strict=True)
    assert result["status"] == ("partial_success" if optional else "succeeded")
    assert result["records"] == 1
    output = tmp_path / "work/output/records.jsonl"
    assert json.loads(output.read_text(encoding="utf-8"))["data"]["ref"] == "notice-1"


@pytest.mark.parametrize("kind", ["scrapy", "redis", "websocket", "sse", "long_poll"])
@pytest.mark.parametrize("with_exports", [False, True])
def test_separate_dispatch_only_checks_slots_it_can_consume(tmp_path: Path, kind: str, with_exports: bool) -> None:
    # Configuration-only preflight: do not launch a framework, open a stream or contact a site.
    url = "wss://fixture.invalid/feed" if kind == "websocket" else "https://fixture.invalid/feed"
    path = _task(tmp_path, {
        "source": {"kind": kind, "seeds": [url]}, "extract": {"parser": _METHOD},
        "outputs": _EXTRA if with_exports else {},
    })
    cfg = load_config(path)
    checks = run_preflight(cfg)["checks"]
    rows = [row for row in checks if row["code"].startswith("plugin_data_")]
    if with_exports and kind in {"websocket", "sse", "long_poll"}:
        assert len(rows) == 1 and rows[0]["code"] == "plugin_data_required"
        assert "outputs.plugin_exporters" in rows[0]["message"]
        assert "extract.parser" not in rows[0]["message"]
    else:
        assert rows == []
    assert not cfg.workspace.exists()
