"""配置迁移笔记必须**对用户可见**。

## 为什么

`core/migrations.migrate_config()` 会返回一组 `notes`，内容是「你的配置被改了什么 /
为什么它没按你想的那样工作」。实测产出：

    config_version: 99   -> "configuration version 99 is newer than core version 5; unknown fields retained"
    config_version: abc  -> "invalid config_version treated as version 1"
    旧 seed_urls 迁移   -> "seed_urls copied to source.seeds" / "legacy seed_urls removed"

它们被存进 `AppConfig.migration_notes` **就此打住**：实测 `grep migration_notes src/`
只有**定义与赋值**两处，没有任何消费者。

于是 `validate` / `status` / `plan` 三个命令的 stdout+stderr 里都看不到这些话，
而它们正是「为什么我的配置行为和文档不一样」的答案。

## 修法

三处都把 `config.migration_notes` 并入 warnings：

1. `load_config()` —— `config.warnings` 本身（GUI 与下游消费者读它）；
2. `cli/_handlers._run_validate` —— 它从 `validate_config()` **重算**，绕过了 `config.warnings`；
3. `services/application_service.validate` —— 同理（`plan` / `status` 走它）。

★ 为什么不只改 1：因为 2、3 都是「重算一遍”的写法，**它们看不到迁移笔记**。
只改 1 会让 GUI 可见、CLI 不可见 —— 那是更难查的一种不一致。

## 守卫

- 迁移笔记必须出现在 `config.warnings` 里；
- 必须出现在 `validate --json` 的 `warnings` 里；
- 必须出现在 `ApplicationService.validate()["warnings"]` 里；
- **反向对照**：合法配置（无迁移）不得凭空多出这类警告。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from tools.child_env import utf8_env

_REPO = Path(__file__).resolve().parents[3]

_NEWER_VERSION = (
    "config_version: 99\n"
    "project: {name: t, workspace: work}\n"
    'source: {kind: static_html, seeds: ["https://example.com/"]}\n'
    'http: {user_agent: "t@example.com"}\n'
)

_CLEAN = (
    "project: {name: t, workspace: work}\n"
    'source: {kind: static_html, seeds: ["https://example.com/"]}\n'
    'http: {user_agent: "t@example.com"}\n'
)


def _write(tmp_path: Path, body: str) -> Path:
    cfg = tmp_path / "t.yaml"
    cfg.write_text(body, encoding="utf-8")
    return cfg


def test_appconfig_carries_migration_notes_into_warnings(tmp_path: Path) -> None:
    """★ 共享层：`load_config()` 就应该把它并进 warnings。"""
    from omnicrawler.core.config import load_config

    config = load_config(_write(tmp_path, _NEWER_VERSION))
    assert config.migration_notes, "迁移笔记本身没产生 —— 测试前提不成立"
    joined = " ".join(config.warnings)
    assert "newer than core version" in joined, f"迁移笔记没进 warnings：{config.warnings}"


def test_cli_validate_exposes_migration_notes(tmp_path: Path) -> None:
    """★ CLI 路径：`validate --json` 的 warnings 里必须能看到。"""
    completed = subprocess.run(
        [sys.executable, "-m", "omnicrawler", "validate",
         "--config", str(_write(tmp_path, _NEWER_VERSION)), "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, check=False, cwd=str(_REPO), env=utf8_env(),
    )
    payload = json.loads(completed.stdout.strip())
    joined = " ".join(payload.get("warnings") or [])
    assert "newer than core version" in joined, (
        f"CLI validate 看不到迁移笔记：{payload.get(chr(34) + 'warnings' + chr(34))}"
    )


def test_service_validate_exposes_migration_notes(tmp_path: Path) -> None:
    """★ 服务层路径（`plan` / `status` 走它）同样必须可见。"""
    from omnicrawler.services.application_service import ApplicationService

    result = ApplicationService(str(_write(tmp_path, _NEWER_VERSION))).validate()
    joined = " ".join(result.get("warnings") or [])
    assert "newer than core version" in joined, f"服务层看不到：{result.get('warnings')}"


def test_clean_config_gets_no_migration_warnings(tmp_path: Path) -> None:
    """★ 反向对照：合法配置不得凭空多出这类警告。"""
    from omnicrawler.core.config import load_config

    config = load_config(_write(tmp_path, _CLEAN))
    assert config.migration_notes == (), f"干净配置不应有迁移笔记：{config.migration_notes}"
    assert not any("newer than core version" in w for w in config.warnings)
