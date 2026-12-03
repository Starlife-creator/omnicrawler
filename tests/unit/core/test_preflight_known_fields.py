"""`preflight` 不得把合法配置报成「未知字段」。

## 为什么

`validate_config()` 的 `section_whitelist` 定义了每个固定结构段允许哪些子键。
它漏了 `source.local_files` 与 `source.local_root` —— 而这两个键：

- `sources/local_files.py` 在读（本地文件入口）；
- `config.py` 自己的 `_source_has_local_files()` 也在读；
- 官方说明里它就是 `file` 类源的正式入口。

实测：

    source: {kind: file, local_files: [page.html]}
      validate   -> ok=True
      run        -> 正常跑完
      preflight  -> warnings=1「配置段 'source' 包含未知字段 'local_files'」

★ **假警告比没警告更糟**：它教用户忽略这一类提醒，
而同一张白名单真要抓的是**拼写错误**。

## 守卫（含反向断言）

- `source.local_files` / `source.local_root` 不得被报未知；
- **反向对照**：真的拼错的键	extbf{必须}仍被报（不能为了去假警告而把白名单开大）；
- **反向对照**：所有 `DEFAULTS` 里的键都不得被报未知。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import yaml

from tools.child_env import utf8_env

_REPO = Path(__file__).resolve().parents[3]


def _preflight(tmp_path: Path, body: dict) -> dict:
    config = tmp_path / "t.yaml"
    config.write_text(yaml.safe_dump(body, allow_unicode=True), encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, "-m", "omnicrawler", "preflight",
         "--config", str(config), "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, check=False, cwd=str(_REPO), env=utf8_env(),
    )
    import json

    return json.loads(completed.stdout.strip())


def _unknown_field_messages(payload: dict) -> list[str]:
    return [
        str(check.get("message") or "")
        for check in (payload.get("checks") or [])
        if "未知字段" in str(check.get("message") or "")
        or "未知顶层段" in str(check.get("message") or "")
    ]


def test_local_files_is_a_known_source_field(tmp_path: Path) -> None:
    """★ 核心：`source.local_files` 是正式入口，不得报未知。"""
    (tmp_path / "page.html").write_text("<html><body>hi</body></html>", encoding="utf-8")
    payload = _preflight(tmp_path, {
        "project": {"name": "t", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["page.html"]},
        "http": {"user_agent": "t@example.com"},
    })
    messages = _unknown_field_messages(payload)
    assert not messages, f"local_files 被报未知：{messages}"


def test_local_root_is_a_known_source_field(tmp_path: Path) -> None:
    """★ `source.local_root` 同样是正式字段（限定本地文件根目录）。"""
    payload = _preflight(tmp_path, {
        "project": {"name": "t", "workspace": "work"},
        "source": {"kind": "file", "local_root": ".", "local_files": ["page.html"]},
        "http": {"user_agent": "t@example.com"},
    })
    messages = _unknown_field_messages(payload)
    assert not messages, f"local_root 被报未知：{messages}"


def test_real_typo_is_still_reported(tmp_path: Path) -> None:
    """★ 反向对照：**真的拼错**的键必须仍被报。

    否则这次修正会把白名单开大到失去意义 —— 它本来就是
    用来抓拼写错误的。
    """
    payload = _preflight(tmp_path, {
        "project": {"name": "t", "workspace": "work"},
        # ★ 必须**同时**给有效 seeds：否则校验先报「seeds 至少需要一个入口」并抛
        #   ConfigParseError，preflight 根本跑不到「未知字段」那一步（实测踩到）。
        "source": {
            "kind": "static_html",
            "seeds": ["https://example.com/"],
            "seedz": ["https://example.com/"],
        },
        "http": {"user_agent": "t@example.com"},
    })
    messages = _unknown_field_messages(payload)
    assert messages, "拼错的 seedz 竟然没被报"
    assert any("seedz" in message for message in messages), messages


def test_every_defaults_key_is_accepted(tmp_path: Path) -> None:
    """★ 反向对照：`DEFAULTS` 里的键不得被报未知（它们是合法的定义）。

    这条会把「白名单漏了一个 DEFAULTS 键」这类错误一网打尽。
    """
    from omnicrawler.core.config_defaults import DEFAULTS

    (tmp_path / "page.html").write_text("<html></html>", encoding="utf-8")
    bad: list[tuple[str, str]] = []
    for section, values in DEFAULTS.items():
        if not isinstance(values, dict) or not values:
            continue
        body = {
            "project": {"name": "t", "workspace": "work"},
            "source": {"kind": "static_html", "seeds": ["https://example.com/"]},
            "http": {"user_agent": "t@example.com"},
            section: dict(values),
        }
        payload = _preflight(tmp_path, body)
        for message in _unknown_field_messages(payload):
            bad.append((section, message[:80]))
    assert not bad, f"DEFAULTS 里的键被报未知：{bad[:5]}"


def test_plugins_catalogs_is_a_known_field(tmp_path: Path) -> None:
    """★ 多索引配置 `plugins.catalogs` 是正式字段，不得报未知。

    实测：`AppConfig.plugin_catalogs`（同一个 config.py）专门读它，
    `docs/CONFIG_REFERENCE.md` 的 plugins 示例里也写着它 —— 但白名单漏了，
    于是**一个正式功能被报成拼写错误**。
    """
    payload = _preflight(tmp_path, {
        "project": {"name": "t", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://example.com/"]},
        "http": {"user_agent": "t@example.com"},
        "plugins": {"catalogs": [{"url": "https://example.com/index.json", "enabled": True}]},
    })
    messages = _unknown_field_messages(payload)
    assert not messages, f"plugins.catalogs 被报未知：{messages}"
