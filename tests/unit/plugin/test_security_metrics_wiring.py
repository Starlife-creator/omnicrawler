"""安全指标必须真的被累加过（H1 接线守卫）。

## 这个文件替代了什么

``test_security_metrics.py` 测的是「计数表算得对不对」。它全绿的同时，
``SecurityMetrics`` **从未被生产代码实例化** —— 于是文档里那两个健康度指标
（隔离率、沙箱失败率）永远是 0，而不是「没有发生」。

这里从两个真实入口进：

1. ``load_local_plugins`` 的裁决终态（isolation_* 计数）
2. ``plugin_defense.safe_metric`` 的失败容忍（遥测绝不影响主流程）
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.plugins import plugin_defense
from omnicrawler.plugins.plugins import (
    SIGNATURE_POLICY_DEVELOPER,
    Registry,
    load_local_plugins,
)
from omnicrawler.plugins.security_metrics import metrics, reset_metrics

pytestmark = pytest.mark.plugin_contract


@pytest.fixture(autouse=True)
def _fresh_metrics() -> None:
    reset_metrics()


_C2_PLUGIN = """\
PLUGIN_METADATA = {'name': 'metric_demo', 'version': '1.0',
                   'execution_mode': 'subprocess', 'plugin_types': ['source'],
                   'permissions': []}


def handle(operation, payload):
    return {'ok': True}
"""


def _load_one(tmp_path: Path) -> None:
    directory = tmp_path / "plugins" / "metric_demo"
    directory.mkdir(parents=True)
    (directory / "plugin.py").write_text(_C2_PLUGIN, encoding="utf-8")
    registry = Registry()
    load_local_plugins(
        registry,
        ["plugins/"],
        tmp_path,
        signature_policy=SIGNATURE_POLICY_DEVELOPER,
        fail_open=True,
    )


def test_loader_records_isolation_metrics(tmp_path: Path) -> None:
    """契约 2 的 subprocess 路由必须被计入 isolation_subprocess_total。"""
    before = metrics().value("isolation_subprocess_total")
    _load_one(tmp_path)
    after = metrics().value("isolation_subprocess_total")
    assert after > before, "加载器必须把「这条走了 subprocess」计入指标"


def test_isolation_ratio_is_no_longer_none(tmp_path: Path) -> None:
    """接线前 isolation_ratio() 恒为 None（零样本）；接线后必须给出数值。"""
    assert metrics().isolation_ratio() is None, "初始应为 None（无样本 ≠ 0%）"
    _load_one(tmp_path)
    ratio = metrics().isolation_ratio()
    assert ratio is not None, "有样本后隔离率必须可算，否则指标仍是死的"
    assert 0.0 <= ratio <= 1.0


def test_safe_metric_never_raises_on_unknown_key() -> None:
    """未知键（拼写漂移）必须被吞掉 —— 打点失败不能拖垮插件加载。"""
    plugin_defense.safe_metric("THIS_KEY_DOES_NOT_EXIST")
    # 已知键仍然生效
    plugin_defense.safe_metric("e_quota_total")
    assert metrics().value("e_quota_total") >= 1
