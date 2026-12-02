"""模板复验历史里的时间戳：不带时区时必须按 UTC 解释，而不是「日期需复核」。

## 为什么要有这个文件

`TemplateCatalog` 用复验历史的 `checked_at` 算年龄：

    try:
        age = (datetime.now(UTC) - datetime.fromisoformat(verification["checked_at"])).days
        ...
    except (ValueError, TypeError):
        reasons.append("fixture:date_needs_review")

`checked_at` 由 `template_verification` 写成 aware UTC，但**历史数据**是外部产物：
`VerificationStore` 是一个 SQLite 表，里面可能有：

* 早期版本写下的**不带时区**的值；
* 手工导入 / 别处生成、按本地时间写下的值。

对这类值 `fromisoformat` 返回 naive，与 `datetime.now(UTC)` 相减抛 TypeError，
被 `except` 接住 ⇒ 结果是 **`fixture:date_needs_review`（日期需要复核）**。

这个后果比崩溃更隐蔽：模板本身完全正确、复验也是 passed，却**永远**拿不到
`fixture:last_success` 理由，排序上永远输给其它模板。用户看到的是「它怎么总排在后面」，
而没有任何一处说得出原因。

修法：`parse_iso_utc`（naive 按 UTC 解释）。本文件锁住「能解析 ⇒ 一定算得出年龄」。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import yaml

from omnicrawler.services.template_verification import verify_fixture
from omnicrawler.templates.template_catalog import TemplateCatalog, TemplateProbe
from omnicrawler.templates.verification import VerificationStore


def _catalog(tmp_path):
    templates = tmp_path / "templates"
    templates.mkdir()
    raw = {
        "template": {
            "id": "fixture/utc",
            "name": "utc",
            "domains": ["example.test"],
            "placeholders": {"seed_url": {"type": "string", "required": True}},
        },
        "project": {"name": "utc"},
        "source": {"kind": "static_html", "seeds": ["{{seed_url}}"]},
        "extract": {"mode": "json", "item_path": "$.items[*]", "fields": {"price": {"path": "price"}}},
    }
    source = templates / "utc.yaml"
    source.write_text(yaml.safe_dump(raw), encoding="utf8")
    body, expected = tmp_path / "fixture.json", tmp_path / "truth.json"
    body.write_text('{"items":[{"price":0}]}', encoding="utf8")
    expected.write_text('[{"price":0}]', encoding="utf8")
    return TemplateCatalog(templates), body, expected


@pytest.mark.parametrize(
    "checked_at",
    [
        # 不带时区 —— 旧版 / 手工导入的形态
        (datetime.now(UTC) - timedelta(days=3)).replace(tzinfo=None).isoformat(),
        # 带时区（正常形态，作为对照）
        (datetime.now(UTC) - timedelta(days=3)).isoformat(),
        # Z 结尾
        (datetime.now(UTC) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    ],
)
def test_recent_success_is_recognised_regardless_of_offset(tmp_path, checked_at: str) -> None:
    """3 天前的成功复验必须被认成 `fixture:last_success`，不能是 `date_needs_review`。"""
    catalog, body, expected = _catalog(tmp_path)
    probe = TemplateProbe("https://example.test/items")
    result = verify_fixture(catalog, "fixture/utc", probe.url, body, expected)
    result["checked_at"] = checked_at
    VerificationStore().record(result)

    matches = catalog.recommend(probe)
    assert matches, "模板没有被推荐"
    reasons = matches[0].reasons
    assert "fixture:date_needs_review" not in reasons, f"时间戳被判为不可读: {reasons}"
    assert any(reason.startswith("fixture:last_success:") for reason in reasons), reasons


def test_unparseable_timestamp_still_degrades_readably(tmp_path) -> None:
    """真正不可解析的值仍走「需要复核」—— 不能为了修 bug 把这条兜底删掉。"""
    catalog, body, expected = _catalog(tmp_path)
    probe = TemplateProbe("https://example.test/items")
    result = verify_fixture(catalog, "fixture/utc", probe.url, body, expected)
    result["checked_at"] = "not-a-date"
    VerificationStore().record(result)

    matches = catalog.recommend(probe)
    assert matches
    assert "fixture:date_needs_review" in matches[0].reasons
