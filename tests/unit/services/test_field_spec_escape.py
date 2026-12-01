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


def test_field_spec_documented_defaults_match_real_config_defaults() -> None:
    """`field_spec` 文案里写的「当前默认值」必须与 `core/config_defaults.py` 一致。

    2026-12-01 实测三处漂移 —— 而且它们都**不会报错**：

    .. code-block:: text

       concurrency         文案「2（均衡模式）」   代码 4
       timeout_seconds     文案「30 秒」          代码 25
       download_extensions 文案 4 个扩展名        代码 7 个

    这类文案是给用户看的「当前默认值」，写错了用户会按错误的前提判断要不要改。
    它不会让任何测试失败，所以能一直躺着。

    判据：对每个有 `technical_name` 的 FieldSpec，若该路径在 DEFAULTS 里存在，
    则文案里必须出现代码默认值的字面表示（数字/布尔/列表逐项）。
    """
    from omnicrawler.core.config_defaults import DEFAULTS
    from omnicrawler.services.field_spec import FIELD_SPECS

    def dig(path: str):
        cur = DEFAULTS
        for part in path.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return None, False
            cur = cur[part]
        return cur, True

    problems = []
    checked = 0
    for field_id, spec in FIELD_SPECS.items():
        if not spec.technical_name:
            continue
        value, found = dig(spec.technical_name)
        if not found:
            continue
        checked += 1
        text = spec.default
        if isinstance(value, bool):
            ok = ("启用" in text or "开启" in text) == value or (
                ("关闭" in text or "不启用" in text) == (not value)
            )
        elif isinstance(value, list):
            ok = all(str(item) in text for item in value)
        elif isinstance(value, int):
            ok = str(value) in text
        else:
            # 字符串型默认值是**散文**（如 source.kind 写的「自动识别（HTTP 优先…）」
            # 描述的是界面行为，不是字面取值）⇒ 不做字面比对，避免假阳性。
            continue
        if not ok:
            problems.append(
                f"{field_id}: 文案写 {text!r}，而 {spec.technical_name} 实际是 {value!r}"
            )

    assert checked >= 5, f"只核对了 {checked} 个字段 —— 路径推算可能失效"
    assert not problems, (
        "field_spec 的「当前默认值」与真实配置不一致（用户会按错误前提判断）：\n"
        + "\n".join(problems)
    )
