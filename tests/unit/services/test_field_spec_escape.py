"""B-P2-19：field_spec 帮助 HTML 全插值转义（纵深防御 XSS 负样例）。"""

from __future__ import annotations

from omnicrawler.services import field_spec
from omnicrawler.services.field_spec import FieldSpec, field_help_html


def _malicious_spec() -> FieldSpec:
    payload = '<script>alert("xss")</script>'
    return FieldSpec(
        "x",
        payload,
        payload,
        payload,
        payload,
        payload,
        payload,
        payload,
        payload,
        technical_name=payload,
    )


def test_help_html_escapes_all_interpolations(monkeypatch) -> None:
    monkeypatch.setitem(field_spec.FIELD_SPECS, "x", _malicious_spec())

    html = field_help_html("x", mode="developer")

    assert "<script>alert" not in html
    assert "&lt;script&gt;" in html


def test_unknown_field_id_escaped() -> None:
    html = field_help_html("<img src=x onerror=alert(1)>")
    assert "<img" not in html
    assert "&lt;img" in html


def test_field_spec_projects_from_help_registry() -> None:
    """`field_spec` 的文案必须**投影自** `help_registry`，不得再有第二份。

    2026-12-01：两套并行帮助系统收敛。此前 `field_spec` 自带一份完整文案，
    与 `help_registry` 各写一遍，实测漂出三处（并发 2↔4、超时 30↔25、扩展名 4↔7）。

    现在 `FIELD_SPECS` 只用于**测试注入覆盖**（默认空），生产读取一律走投影。
    判据：对每个已注册字段，投影出的文案与它对应的 `help_registry` 条目逐字相等。
    """
    from omnicrawler.services.field_spec import (
        FIELD_HELP_IDS,
        all_field_ids,
        get_field_spec,
    )
    from omnicrawler.services.help_registry import HELP_ENTRIES

    ids = all_field_ids()
    assert len(ids) >= 5, f"只登记了 {len(ids)} 个字段 —— 映射表可能失效"

    problems = []
    for field_id in ids:
        help_id = FIELD_HELP_IDS[field_id]
        entry = HELP_ENTRIES.get(help_id)
        assert entry is not None, f"{field_id} 映射到不存在的帮助条目 {help_id}"
        spec = get_field_spec(field_id)
        assert spec is not None
        for ours, theirs, name in (
            (spec.label, entry.title, "label/title"),
            (spec.what, entry.what, "what"),
            (spec.why, entry.why, "why"),
            (spec.recommendation, entry.how, "recommendation/how"),
            (spec.default, entry.default_behavior, "default/default_behavior"),
            (spec.impact, entry.change_impact, "impact/change_impact"),
            (spec.example, entry.example, "example"),
            (spec.common_errors, entry.common_errors, "common_errors"),
        ):
            if ours != theirs:
                problems.append(f"{field_id}.{name}: {ours!r} != {theirs!r}")

    assert not problems, (
        "field_spec 与 help_registry 文案不一致 —— 说明又出现了第二份副本：\n"
        + "\n".join(problems)
    )
