"""B1-4：运行时读取的配置键必须被声明 —— 否则校验会把正式功能键报成「未知字段」。

## 为什么

`validate_config` 的子键白名单来自 `set(DEFAULTS[<段>])`。一个键只要被运行时读取、
被文档写、被随包示例写，却不在 DEFAULTS 里，就会被 `validate --strict` / `preflight`
报成「未知字段」，与真拼写错误同级。

2026-12-05 实测这一类共 24 个键 + 1 个顶层段（`mirrors`），其中 `browser.wait_until`
最典型：`examples/configs/browser.yaml` 第 8 行就带着它，`docs/CONFIG_REFERENCE.md`
第 122 行写着它，而 strict 校验报「未知字段」。

## 守卫

1. `examples/configs/browser.yaml` 在 strict 下必须 `errors == []`（随包示例必须是合法配置）；
2. 24 个键逐个必须在 DEFAULTS 里（防止有人「修」掉假警告的方式是删键）；
3. `mirrors` 必须被接受为已知顶层段；
4. ★ 反向对照：**真拼错的键必须仍被报** —— 去假警告不能靠把白名单开大；
5. ★ 双向门禁 `check_config_key_consumption` 必须绿，且扫描面非空。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from omnicrawler.core.config import (
    DEFAULTS,
    AppConfig,
    deep_merge,
    load_config,
    validate_config,
)

_REPO = Path(__file__).resolve().parents[3]


#: 2026-12-05 实测「被运行时读取却未声明」的键 → 代码里的字面量默认值。
#: 默认值取**代码字面量**而非另编：改默认值会改变行为，声明必须与实现一致。
_MUST_BE_DECLARED: dict[str, dict[str, object]] = {
    "browser": {
        "wait_until": "networkidle",
        "readiness": {},
        "collection": {},
        "viewport": None,
        "launch_args": [],
        "persist_profile": False,
        "channel": "",
        "executable_path": "",
        "provider_id": "",
    },
    "http": {
        "retry_after_cap_seconds": 60,
        "selenium_watchdog_seconds": 90,
        "user_agent_profile": "",
    },
    "crawl": {
        "per_domain_concurrency": 0,
        "drain_timeout_seconds": 30,
    },
    "extract": {
        "table_selector": "table",
    },
    "source": {
        "file": "",
        "input_file": "",
        "files": None,
        "execution_contract": "",
        "timeout_seconds": 60,
        "max_output_bytes": 50_000_000,
        "allow_empty": False,
        "open_timeout_seconds": 30.0,
    },
    "updates": {
        "use_conditional_requests": True,
    },
}


@pytest.mark.parametrize(
    ("section", "key", "expected"),
    [
        (section, key, expected)
        for section, keys in _MUST_BE_DECLARED.items()
        for key, expected in keys.items()
    ],
    ids=lambda value: str(value),
)
def test_runtime_read_keys_are_declared(section: str, key: str, expected: object) -> None:
    """★ 逐键：默认值必须等于代码里的字面量（不只是「存在」）。"""
    declared = DEFAULTS[section]
    assert key in declared, (
        f"{section}.{key} 被运行时读取却未在 DEFAULTS 声明 —— "
        "validate 会把它报成「未知字段」"
    )
    assert declared[key] == expected, (
        f"{section}.{key} 默认值 {declared[key]!r} != 代码字面量 {expected!r}"
    )


def _load_bundled_example(tmp_path: Path, name: str) -> AppConfig:
    # Copy the exact shipped YAML into a disposable project so strict path
    # validation checks the real relative layout without using checkout work/.
    relative = Path("examples") / "configs" / name
    destination = tmp_path / relative
    destination.parent.mkdir(parents=True)
    (tmp_path / "pyproject.toml").touch()
    destination.write_bytes((_REPO / relative).read_bytes())
    return load_config(destination)


def test_bundled_browser_example_passes_strict_validation(tmp_path: Path) -> None:
    """★ 核心：随包示例在 strict 下必须零 error。

    修前实测：`errors == ["配置段 'browser' 包含未知字段 'wait_until'…"]`，
    而这个键在示例第 8 行、文档第 122 行 —— 用户照抄示例即被告知「拼写错误」。
    """
    config = _load_bundled_example(tmp_path, "browser.yaml")
    errors, warnings = validate_config(config, strict=True)
    assert errors == [], f"随包示例 strict 校验失败：{errors}"
    assert warnings == [], f"随包示例 strict 校验有告警：{warnings}"


def test_bundled_table_example_passes_strict_validation(tmp_path: Path) -> None:
    """★ 第二个随包示例：`extract.table_selector` 同样是「被读却未声明」。"""
    config = _load_bundled_example(tmp_path, "table.yaml")
    errors, _warnings = validate_config(config, strict=True)
    assert errors == [], f"随包示例 strict 校验失败：{errors}"


def _config(**overrides: object) -> AppConfig:
    raw = deep_merge(
        DEFAULTS,
        {
            "project": {"name": "t", "workspace": "work"},
            "source": {"kind": "crawl", "seeds": ["https://example.com/"]},
            **overrides,
        },
    )
    return AppConfig(Path("<memory>"), Path.cwd(), raw, Path.cwd())


def test_mirrors_is_a_known_top_level_section() -> None:
    """★ `mirrors` 被 mirror_registry 读、文档有整节、GUI 会写它 —— 不得报未知顶层段。"""
    config = _config(mirrors={"enabled": True, "groups": {}})
    errors, warnings = validate_config(config, strict=True)
    assert not any("未知顶层段" in item and "mirrors" in item for item in errors), errors
    assert not any("未知顶层段" in item and "mirrors" in item for item in warnings), warnings


def test_real_typo_in_browser_is_still_reported() -> None:
    """★ 反向对照：真拼错的键必须仍被报 —— 去假警告不能靠把白名单开大。"""
    config = _config(browser={"wait_untilx": "load"})
    _errors, warnings = validate_config(config)
    assert any("配置段 'browser' 包含未知字段 'wait_untilx'" in item for item in warnings), warnings


def test_real_typo_in_source_is_still_reported() -> None:
    """★ 反向对照：`source` 段新增的 8 个键不能让 `seedz` 这类拼写错误蒙混过关。"""
    config = _config(source={"kind": "crawl", "seeds": ["https://example.com/"], "seedz": []})
    _errors, warnings = validate_config(config)
    assert any("未知字段 'seedz'" in item for item in warnings), warnings


def test_bidirectional_gate_is_green_with_nonempty_scan() -> None:
    """★ 门禁本身必须绿，且**扫描面非空**（空集合会让断言恒真）。"""
    from tools.child_env import utf8_env

    completed = subprocess.run(
        [sys.executable, "tools/gates/check_config_key_consumption.py", "--json"],
        cwd=str(_REPO),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=utf8_env(),
        timeout=300,
        check=False,
    )
    assert completed.returncode == 0, (completed.stdout or "") + (completed.stderr or "")
    import json

    payload = json.loads(completed.stdout)
    assert payload["ok"] is True, payload
    assert payload["undeclared_reads"] == [], payload["undeclared_reads"]
    assert payload["unconsumed"] == [], payload["unconsumed"]
    # ★ 空集合判红：扫描面必须非零，否则「没有漂移」是假的。
    assert payload["scanned_pairs"] > 100, payload
    assert payload["scanned_sections"] > 10, payload
