"""processor / parser / extractor 返回的派生请求必须真的入队。

## 为什么这一组必须存在

`docs/PLUGIN_CONTRACT.md` 明写 `processor.process` 返回
`{"records": [...], "requests": [...], "artifact_path": null}`，
`plugin_subprocess_adapter` 也老实解析了 `requests` —— 但**管道从来没读过它**。

后果不是「少一个功能」：用户按文档写「解析这一页 → 抓详情页」的解析器插件，
跑完只拿到列表页的记录，而运行状态是**成功**。他没有任何办法查出
「派生请求被丢了」这件事。这一组用例钉住那条链路真的接通。

判据与 HTML 链接发现**完全一致**（不另立一套）：作用域、深度上限、
去重、每一步的可查证据。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.errors import ExtractionError
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.pipeline._extract import _enqueue_processor_requests
from omnicrawler.security.policy import ScopePolicy
from omnicrawler.state import StateStore

_ROOT_URL = "https://api.example.org/items"


class _Stage:
    """管道里本函数真正用到的那三个成员（不构造完整 Pipeline，避免拖起整个装配）。"""

    def __init__(self, config: Any, state: StateStore) -> None:
        self.config = config
        self.state = state
        self.scope = ScopePolicy(config)


@pytest.fixture()
def stage(tmp_path: Path) -> Any:
    value = {
        "project": {"name": "processor-requests", "workspace": str(tmp_path / "ws")},
        "source": {"kind": "rest", "seeds": [_ROOT_URL]},
        "crawl": {"max_depth": 2, "max_pages": 50},
        "http": {"resolve_dns": False, "respect_robots": False},
    }
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(value), encoding="utf-8")
    config = load_config(path)
    state = StateStore(config.workspace / "state.sqlite3")
    try:
        run_id = state.start_run("processor-requests", str(path), task_id="t1")
        holder = _Stage(config, state)
        holder.run_id = run_id
        holder.result = FetchResult(
            CrawlRequest(_ROOT_URL, meta={"root_url": _ROOT_URL}),
            _ROOT_URL, 200, {"content-type": "application/json"}, b"{}", 0.05,
        )
        yield holder
    finally:
        state.close()


def test_returned_requests_are_enqueued_under_scope(stage: Any) -> None:
    children = [
        CrawlRequest("https://api.example.org/detail/1", depth=1, meta={"root_url": _ROOT_URL}),
        CrawlRequest("https://api.example.org/detail/2", depth=1, meta={"root_url": _ROOT_URL}),
    ]
    summary: dict[str, Any] = {}
    _enqueue_processor_requests(stage, stage.run_id, stage.result, children, summary)

    assert summary["discovered"] == 2
    assert summary["enqueued"] == 2
    urls = {row["url"] for row in stage.state.rows("SELECT url FROM frontier")}
    assert urls == {"https://api.example.org/detail/1", "https://api.example.org/detail/2"}


def test_out_of_scope_request_is_rejected_not_enqueued(stage: Any) -> None:
    """★ 插件给的地址同样要过作用域 —— 否则一个插件就能把任务带去任意站点。"""
    children = [
        CrawlRequest("https://evil.example.net/steal", depth=1, meta={"root_url": _ROOT_URL}),
    ]
    summary: dict[str, Any] = {}
    _enqueue_processor_requests(stage, stage.run_id, stage.result, children, summary)

    assert summary["rejected"] == 1
    assert stage.state.rows("SELECT url FROM frontier") == []


def test_duplicate_request_is_counted_not_an_error(stage: Any) -> None:
    same = CrawlRequest("https://api.example.org/detail/1", depth=1, meta={"root_url": _ROOT_URL})
    summary: dict[str, Any] = {}
    _enqueue_processor_requests(stage, stage.run_id, stage.result, [same, same], summary)
    assert summary["enqueued"] == 1
    assert summary["duplicates"] == 1


def test_depth_limit_applies(stage: Any) -> None:
    deep = FetchResult(
        CrawlRequest(_ROOT_URL, depth=2, meta={"root_url": _ROOT_URL}),
        _ROOT_URL, 200, {"content-type": "application/json"}, b"{}", 0.05,
    )
    child = CrawlRequest("https://api.example.org/detail/9", depth=3, meta={"root_url": _ROOT_URL})
    summary: dict[str, Any] = {}
    _enqueue_processor_requests(stage, stage.run_id, deep, [child], summary)
    assert summary["rejected"] == 1
    assert stage.state.rows("SELECT url FROM frontier") == []


def test_each_request_leaves_a_traceable_edge(stage: Any) -> None:
    """用户要能查到「这个请求是谁给的」—— 与 HTML 发现同一种边记录。"""
    child = CrawlRequest("https://api.example.org/detail/1", depth=1, meta={"root_url": _ROOT_URL})
    _enqueue_processor_requests(stage, stage.run_id, stage.result, [child], {})
    edges = stage.state.rows(
        "SELECT payload_json FROM stage_checkpoints WHERE stage='discovery_edge'"
    )
    assert edges, "派生请求必须留下 discovery_edge 记录"
    payload = edges[0]["payload_json"]
    assert "processor.requests" in payload or "enqueued" in payload


def test_non_request_item_is_a_typed_error(stage: Any) -> None:
    """★ 返回结构不对 ⇒ 判错，而不是当环境问题跳过。

    插件返回非 `CrawlRequest` 说明它违反了契约；静默忽略会让作者以为
    「我返回了、宿主没理我」，而这正是本轮在修的那类缺陷。
    """
    with pytest.raises(ExtractionError, match="CrawlRequest"):
        _enqueue_processor_requests(stage, stage.run_id, stage.result, ["not-a-request"], {})


def test_pipeline_actually_calls_the_enqueue_helper() -> None:
    """★ 装配守卫：`_handle_result` 必须**真的调用**这个助手。

    上一条用例外只测助手本身 —— 把调用点删掉它们照样全绿（反向断言当场发现的假守卫）。
    这一条按 AST 找真实调用，删掉调用即红。
    """
    import ast
    import inspect
    import textwrap

    from omnicrawler.pipeline import _extract as module

    source = textwrap.dedent(inspect.getsource(module._PipelineExtract._handle_result))
    tree = ast.parse(source)
    calls = {ast.unparse(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    assert "_enqueue_processor_requests" in calls, (
        f"_handle_result 没有调用 _enqueue_processor_requests，实际调用: {sorted(calls)}"
    )
    # 而且必须真的把 processor 返回的 requests 传进去（不是传个空列表）。
    assert "outcome.requests" in source, "调用点没有消费 outcome.requests"


def test_empty_requests_is_a_no_op(stage: Any) -> None:
    assert _enqueue_processor_requests(stage, stage.run_id, stage.result, [], {}) is None
    assert _enqueue_processor_requests(stage, stage.run_id, stage.result, None, {}) is None


def test_bad_item_does_not_leave_partial_enqueues(stage: Any) -> None:
    """★★ 契约违反必须**整批**拒绝，不能"前几条已经进队列了"。

    逐个校验的版本会让「第 3 条不合规」时前 2 条已入 frontier ——
    同一份坏输出在不同运行下留下不同的部分结果，是排查时最难对齐的那种。
    """
    good = CrawlRequest("https://api.example.org/detail/1", depth=1, meta={"root_url": _ROOT_URL})
    with pytest.raises(ExtractionError, match="CrawlRequest"):
        _enqueue_processor_requests(
            stage, stage.run_id, stage.result, [good, good, "not-a-request"], {}
        )
    assert stage.state.rows("SELECT url FROM frontier") == [], "整批拒绝时不应有任何一条入队"
    assert stage.state.rows(
        "SELECT * FROM stage_checkpoints WHERE stage='discovery_edge'"
    ) == [], "整批拒绝时不应留下边记录"
