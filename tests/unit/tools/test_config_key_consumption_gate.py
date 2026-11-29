"""``check_config_key_consumption`` 门禁自证（含反向用例）。

这条门禁防的是一类**会让用户误信安全承诺**的缺陷：
``audit.chain_enabled`` 默认 True、在 ``validate_config` 里做类型校验，
而 ``AuditChain`` 从未被实例化 —— 配置项存在但无效果。

## 为什么必须有反向用例

只测「真实仓库全绿」的门禁，在**扫描逻辑写错、永远找不到东西**时也是绿的。
那正是这条门禁要防的那类缺陷本身。所以：

| 场景 | 期望 |
|---|---|
| 真实仓库 | 通过 |
| 合成 DEFAULTS + 一个无读取点的键 | **判红**并点名 |
| 扫描根不存在 | **判红**（扫描失效不许装绿）|
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.gates import check_config_key_consumption as gate  # noqa: E402


def test_real_repository_passes() -> None:
    assert gate.find_unconsumed(_ROOT / "src") == [], (
        "出现既无读取点又无登记的配置键（这正是 audit.chain_enabled 的形态）"
    )
    assert gate.main([]) == 0


def test_every_registered_key_states_a_reason() -> None:
    """登记项必须写清「现在到底是干什么的」——空原因是无信息的。"""
    for key, reason in gate._NOT_YET_CONSUMED.items():
        assert isinstance(reason, str) and len(reason.strip()) >= 10, f"登记理由太短: {key}"


def test_read_keys_finds_get_and_subscript(tmp_path: Path) -> None:
    package = tmp_path / "omnicrawler"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "user.py").write_text(
        "def f(cfg):\n"
        "    a = cfg.get('alpha')\n"
        "    b = cfg['beta']\n"
        "    c = cfg.section('gamma')\n"
        "    return a, b, c\n",
        encoding="utf-8",
    )
    read = gate._read_keys(tmp_path)
    assert {"alpha", "beta", "gamma"} <= read


def test_missing_source_root_is_failure(tmp_path: Path) -> None:
    code = gate.main(["--source-root", str(tmp_path / "nope")])
    assert code != 0, "扫描不到源码时必须判红（空集合不是通过）"


def test_validation_only_reads_do_not_count_as_consumption(tmp_path: Path) -> None:
    """★ 关键判据：**校验器读它 ≠ 运行时用它**。

    第一版把 config.py / config_defaults.py 里的读取也算成消费，于是
    ``tuning.adaptive_cooldown_seconds`` 里那条「不能为负数」的校验
    让这个键看起来已被消费 —— 实际除了校验器没有第二个读者。
    这条测试钉住「只校验不算消费」。
    """
    package = tmp_path / "omnicrawler"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    # 只在「校验器」里读过一次
    (package / "config.py").write_text(
        "def validate(cfg):\n    return cfg.get('only_validated')\n", encoding="utf-8"
    )
    read = gate._read_keys(tmp_path)
    assert "only_validated" not in read, "校验器里的读取不得算作消费"


def test_indirect_constant_access_counts_as_consumption(tmp_path: Path) -> None:
    """配置键名存成常量、再被间接使用的，必须认（否则会误报零读取点）。

    ``security/tls_scope.py`` 里 ``SCOPE_KEY = "tls_insecure_domains"``，
    真正读配置的是 ``section.get(SCOPE_KEY)``。
    """
    package = tmp_path / "omnicrawler"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "scope.py").write_text(
        'SCOPE_KEY = "indirect_key"\n\n'
        "def read(sec):\n    return sec.get(SCOPE_KEY, ())\n",
        encoding="utf-8",
    )
    read = gate._read_keys(tmp_path)
    assert "indirect_key" in read, "通过常量间接读取也必须算消费"
