"""``updates.detect_same_url_changes`` / ``updates.keep_versions`` 必须真的生效。

## 接线前的状态

两个键都在 ``config_defaults``（``updates`` 段）与两个模板里声明，
而 ``save_response`` 是**无条件**比对同 URL 上一条、**无条件**写
``content_versions`` 的 —— 把它们设成 ``false`` 不会有任何效果。

## 判据（行为，不是参数）

| 配置 | 期望 |
|---|---|
| 默认 | 相同内容第二次抓取 ⇒ ``changed == False``，content_versions 只一条 |
| ``detect_same_url_changes: false`` | 相同内容第二次抓取也报 ``changed == True`` |
| ``keep_versions: false`` | ``content_versions`` 表**没有**新行 |
| 两者互不影响 | 关比对不阻止记账、关记账不阻止比对 |
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.state.state_store import StateStore


def _result(body: bytes, url: str = "https://example.com/a") -> FetchResult:
    # content_type / content_hash 都是 FetchResult 的**只读属性**（由 headers / body 派生），
    # 不能作为构造参数传 —— 我第一次写测试时传了，TypeError。
    return FetchResult(
        request=CrawlRequest(url=url),
        final_url=url,
        status=200,
        headers={"content-type": "text/html"},
        body=body,
        elapsed_seconds=0.01,
    )


@pytest.fixture()
def store(tmp_path: Path) -> StateStore:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    database = StateStore(workspace / "state.db")
    database.start_run("task", "config.yaml")
    return database


def _run_id(store: StateStore) -> str:
    """最近一次 run 的 id（store.start_run 返回过，但夹具里没留住）。"""
    return str(store.list_runs()[-1]["run_id"])


def _version_count(store: StateStore) -> int:
    row = store.conn.execute("SELECT COUNT(*) AS n FROM content_versions").fetchone()
    return int(row["n"])


def test_default_detects_unchanged_content(store: StateStore) -> None:
    """默认：同内容第二次抓取必须报 unchanged，且 content_versions 不膨胀。"""
    run_id = _run_id(store)
    first = store.save_response(run_id, _result(b"same"), None)
    second = store.save_response(run_id, _result(b"same"), None)
    assert first is True
    assert second is False, "默认必须能识别内容未变"
    assert _version_count(store) == 1, "同内容不该新增版本行"


def test_disabling_detection_always_reports_changed(store: StateStore) -> None:
    """★ 核心判据：``detect_same_url_changes=False`` ⇒ 每次都报 changed。"""
    run_id = _run_id(store)
    store.save_response(run_id, _result(b"same"), None)
    again = store.save_response(run_id, _result(b"same"), None, detect_same_url_changes=False)
    assert again is True, "关掉比对后不该再判定为「未变化」"


def test_disabling_versions_stops_writing_the_ledger(store: StateStore) -> None:
    """★ 核心判据：``keep_versions=False`` ⇒ content_versions 不新增行。"""
    run_id = _run_id(store)
    store.save_response(run_id, _result(b"first"), None, keep_versions=False)
    assert _version_count(store) == 0, "关掉记账后不该写 content_versions"


def test_the_two_flags_are_independent(store: StateStore) -> None:
    """关记账不阻止比对：第二次同内容仍报 unchanged。"""
    run_id = _run_id(store)
    store.save_response(run_id, _result(b"same"), None, keep_versions=False)
    again = store.save_response(run_id, _result(b"same"), None, keep_versions=False)
    assert again is False, "关掉记账不该让比对失效"
    assert _version_count(store) == 0
