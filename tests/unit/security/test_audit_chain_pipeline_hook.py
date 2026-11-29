"""``audit.chain_enabled`` 必须在 Pipeline 构造时真的建出链文件（接线守卫）。

前一文件证明了「挂链之后 StateStore 会写链字段」，但没证明
「Pipeline 会去挂」。没有这条，``audit.chain_enabled`` 仍然是一个
只在 config_defaults 与 validate_config 里存在的开关。

★ 配置写法照抄 ``tests/unit/pipeline/test_pipeline.py``：``source.kind`` 用
``incremental``（``html`` 不是已注册的 source kind），``extract.mode`` 用
``html``、字段选择器键名是 ``selector``。凭直觉写会得到
``KeyError: 'html'`` —— 那是配置形状错了，不是判据的问题。
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline


def _config(tmp_path: Path, *, chain_enabled: bool) -> object:
    workspace = tmp_path / "work"
    config_path = tmp_path / "project.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "project": {"name": "chain-hook", "workspace": str(workspace)},
                "source": {"kind": "incremental", "seeds": ["https://example.com/"]},
                "extract": {
                    "mode": "html",
                    "fields": {"title": {"selector": "title"}},
                },
                "audit": {"chain_enabled": chain_enabled},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return load_config(config_path)


def test_pipeline_attaches_audit_chain_and_writes_jsonl(tmp_path: Path) -> None:
    config = _config(tmp_path, chain_enabled=True)
    with Pipeline(config) as pipeline:
        pipeline.state.add_audit_event("hooked", details={"n": 1})

        chain_path = config.root / "logs" / "audit-chain.jsonl"
        assert chain_path.is_file(), f"chain_enabled=True 却没建出 {chain_path}"

        records = [
            json.loads(line)
            for line in chain_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert records, "链文件不得为空"
        assert records[-1]["event"] == {"n": 1}
        assert records[-1]["record_hash"]

        rows = pipeline.state.rows(
            "SELECT chain_seq, record_hash FROM audit_events "
            "WHERE action='hooked' ORDER BY id"
        )
        assert rows and rows[0]["chain_seq"] is not None, "SQLite 侧必须带上链字段"
        assert rows[0]["record_hash"] == records[-1]["record_hash"]


def test_pipeline_skips_chain_when_disabled(tmp_path: Path) -> None:
    """反向保护：chain_enabled=false 时不得建链（否则开关是假的）。"""
    config = _config(tmp_path, chain_enabled=False)
    with Pipeline(config) as pipeline:
        pipeline.state.add_audit_event("not-hooked", details={})

        chain_path = config.root / "logs" / "audit-chain.jsonl"
        assert not chain_path.exists(), "chain_enabled=false 却仍然建了链文件"
        rows = pipeline.state.rows(
            "SELECT chain_seq FROM audit_events WHERE action='not-hooked'"
        )
        assert rows and rows[0]["chain_seq"] is None
