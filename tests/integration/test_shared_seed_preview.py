from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest
import yaml

from omnicrawler.cli._main import main


def _task(root: Path, i: int, *, language: str = "", denied: bool = False) -> Path:
    token = f"task-{i}"
    path = root / f"{token}.yaml"
    seeds = [f"https://example.com/item/{idx}" for idx in range(100)]
    if denied:
        seeds[0] = "https://example.com/item/0?private-token=not-a-real-secret"
    raw = {"project": {"name": token, "workspace": str(root / token)},
           "source": {"kind": "rest", "seeds": seeds},
           "egress": {"allowed_domains": ["example.com"]},
           "http": {"auto_browser_fallback": False},
           "plugins": {"paths": [], "enabled_market_plugins": []},
           "extract": {"mode": "json", "fields": {f"row_{i}": {"path": "value"}}}}
    if language:
        raw["http"]["headers"] = {"Accept-Language": language}
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path


def test_ten_tasks_produce_seed_opportunities_not_fake_network_savings(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    configs = [_task(tmp_path, i) for i in range(10)]

    def deny_socket(*args, **kwargs):
        pytest.fail("planning must not query DNS, open sockets or scrape")

    monkeypatch.setattr(socket, "getaddrinfo", deny_socket)
    monkeypatch.setattr(socket.socket, "connect", deny_socket)
    args = [item for config in configs[1:] for item in ("--share-preview", str(config))]
    before = {path: path.read_bytes() for path in configs}
    assert main(["plan", "-c", str(configs[0]), *args]) is None
    result = json.loads(capsys.readouterr().out)
    assert result["logical_seed_slots"] == 1000
    assert result["provisional_distinct_groups"] == 100
    assert result["network_requests"] == 0 and result["execution_authorized"] is False
    assert all(path.read_bytes() == contents for path, contents in before.items())
    assert len(list(tmp_path.iterdir())) == 10


def test_language_variant_and_query_seed_do_not_merge(tmp_path: Path, capsys) -> None:
    files = [_task(tmp_path, 1), _task(tmp_path, 2, language="zh-CN"), _task(tmp_path, 3, denied=True)]
    assert main(["plan", "-c", str(files[0]), "--share-preview", str(files[1]),
                 "--share-preview", str(files[2])]) is None
    captured = capsys.readouterr().out
    result = json.loads(captured)
    assert "not-a-real-secret" not in captured
    assert result["logical_seed_slots"] == result["provisional_distinct_groups"] == 200
    assert result["tasks"][2]["status"] == "separate"


def test_shared_workspace_refuses_preview_even_when_yaml_names_differ(tmp_path: Path) -> None:
    from omnicrawler.services.shared_seed_preview import preview_shared_seeds

    first, second = _task(tmp_path, 1), _task(tmp_path, 2)
    raw = yaml.safe_load(second.read_text(encoding="utf-8"))
    raw["project"]["workspace"] = str(tmp_path / "task-1")
    second.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="独立的工作区"):
        preview_shared_seeds([first, second])
