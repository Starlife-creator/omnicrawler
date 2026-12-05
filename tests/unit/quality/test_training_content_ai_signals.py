"""站点 AI / 索引声明必须进**交付物**（EU AI Act Art. 53(1)(d) 摘要）。

## 为什么

摘要第 3 节此前只有 `robots_txt_respected`。站点用 `Content-Signal: ai-train=no`
明确拒绝 AI 训练用途时，本产品**不读、不记** ⇒ 读者会从"没写"推出"站点没声明"，
而那恰好把法条要求的「明确说明并说明理由」变成了沉默。

## 判据

1. 读到的声明必须出现在 `section_3_data_processing_aspects.ai_and_indexing_signals`；
2. **取不到一律写 GAP + 理由**，绝不写空白（空白会被读成"无需申报"）；
3. 摘要必须**明说**「采集不因这些声明而自动拒绝」—— 否则读者会误读成已遵守；
4. 声明来自 append-only 出网审计（运行期读到），配置里没有 ⇒ 必须读审计而非配置。
"""

from __future__ import annotations

import json
from pathlib import Path

from omnicrawler.quality.training_content_summary import build_training_content_summary
from omnicrawler.state import StateStore


def _workspace_with_audit(tmp_path: Path, lines: list[dict[str, object]]) -> Path:
    workspace = tmp_path / "ws"
    (workspace / "logs").mkdir(parents=True, exist_ok=True)
    audit = workspace / "logs" / "egress-audit.jsonl"
    audit.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in lines),
        encoding="utf-8",
    )
    return workspace


def _summary(workspace: Path) -> dict:
    state = StateStore(workspace / "state.sqlite3")
    try:
        return build_training_content_summary(state, None, workspace=workspace)
    finally:
        state.close()


def _declaration(origin: str, **signals: object) -> dict[str, object]:
    payload = {
        "content_signal": {"ai-train": "no"},
        "directives": ["noindex", "noai"],
        "ai_training_declined": True,
        "indexing_declined": True,
    }
    payload.update(signals)
    return {"event": "robots_declarations", "origin": origin, "signals": payload}


def test_declared_signals_reach_the_deliverable(tmp_path: Path) -> None:
    workspace = _workspace_with_audit(tmp_path, [_declaration("https://a.example")])
    section = _summary(workspace)["section_3_data_processing_aspects"]
    signals = section["ai_and_indexing_signals"]

    assert signals["ai_training_declined_origins"] == ["https://a.example"]
    assert signals["indexing_declined_origins"] == ["https://a.example"]
    assert signals["origins_with_declarations"][0]["content_signal"] == {"ai-train": "no"}
    assert signals["origins_with_declarations"][0]["directives"] == ["noindex", "noai"]


def test_disclosure_states_that_nothing_was_refused(tmp_path: Path) -> None:
    """★★ 摘要必须明说「采集不因这些声明而自动拒绝」，否则读者会误读成已遵守。"""
    workspace = _workspace_with_audit(tmp_path, [_declaration("https://a.example")])
    signals = _summary(workspace)["section_3_data_processing_aspects"]["ai_and_indexing_signals"]
    disclosure = signals["disclosure"]
    assert "不因这些声明而自动拒绝" in disclosure
    assert "记录不等于遵守" in disclosure


def test_missing_audit_yields_a_gap_with_a_reason(tmp_path: Path) -> None:
    """★ 取不到 ⇒ GAP + 理由，绝不写空白。"""
    workspace = tmp_path / "bare"
    workspace.mkdir(parents=True)
    signals = _summary(workspace)["section_3_data_processing_aspects"]["ai_and_indexing_signals"]
    assert signals["status"] == "GAP"
    assert signals["reason"].strip()


def test_audit_without_declarations_yields_a_gap(tmp_path: Path) -> None:
    """★ 审计在、但没有任何声明行 ⇒ 仍然 GAP（"没读到"不等于"站点没声明"）。"""
    workspace = _workspace_with_audit(tmp_path, [
        {"event": "request", "url": "https://a.example/"},
        {"event": "robots_issue", "url": "https://a.example/robots.txt", "kind": "http"},
    ])
    signals = _summary(workspace)["section_3_data_processing_aspects"]["ai_and_indexing_signals"]
    assert signals["status"] == "GAP"
    assert "不" in signals["reason"]


def test_latest_declaration_for_an_origin_wins(tmp_path: Path) -> None:
    """★ 同 origin 多次读到（重验证 / 多轮）⇒ 后读到的覆盖，与当前生效的 robots 一致。"""
    workspace = _workspace_with_audit(tmp_path, [
        _declaration("https://a.example", ai_training_declined=True),
        _declaration("https://a.example", ai_training_declined=False, content_signal={"ai-train": "yes"}),
    ])
    signals = _summary(workspace)["section_3_data_processing_aspects"]["ai_and_indexing_signals"]
    assert signals["ai_training_declined_origins"] == []
    assert signals["origins_with_declarations"][0]["content_signal"] == {"ai-train": "yes"}


def test_scope_is_stated_honestly(tmp_path: Path) -> None:
    """★ 出网审计行不带 run_id ⇒ 摘要必须写明范围，不能让人误读成"仅本次 run"。"""
    workspace = _workspace_with_audit(tmp_path, [_declaration("https://a.example")])
    signals = _summary(workspace)["section_3_data_processing_aspects"]["ai_and_indexing_signals"]
    assert "workspace" in signals["scope"]
    assert "run_id" in signals["scope"]


def test_no_blank_or_none_anywhere_in_the_signals_section(tmp_path: Path) -> None:
    """★ 空白/None 会被读成『无需申报』——与本模块既有 GAP 纪律同一条。"""
    workspace = _workspace_with_audit(tmp_path, [_declaration("https://a.example")])
    signals = _summary(workspace)["section_3_data_processing_aspects"]["ai_and_indexing_signals"]
    offenders: list[str] = []

    def walk(prefix: str, node: object) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                walk(f"{prefix}.{key}", value)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(f"{prefix}[{index}]", item)
        elif isinstance(node, str) and not node.strip():
            offenders.append(prefix)
        elif node is None:
            offenders.append(prefix)

    walk("", signals)
    assert offenders == [], offenders


def test_signals_section_does_not_break_the_summary_hash(tmp_path: Path) -> None:
    """★ 新增字段不得破坏既有判据：同输入 ⇒ 同摘要哈希。"""
    workspace = _workspace_with_audit(tmp_path, [_declaration("https://a.example")])
    first = _summary(workspace)
    second = _summary(workspace)
    assert first["hashes"]["summary_sha256"] == second["hashes"]["summary_sha256"]


def test_corrupt_audit_lines_do_not_crash_the_summary(tmp_path: Path) -> None:
    """★ 审计文件是**读入的数据**：坏行不得让摘要崩掉。"""
    workspace = _workspace_with_audit(tmp_path, [_declaration("https://a.example")])
    audit = workspace / "logs" / "egress-audit.jsonl"
    audit.write_text(audit.read_text(encoding="utf-8") + "not json\n{broken", encoding="utf-8")
    signals = _summary(workspace)["section_3_data_processing_aspects"]["ai_and_indexing_signals"]
    assert signals["ai_training_declined_origins"] == ["https://a.example"]
