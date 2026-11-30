r"""`.gitleaks.toml` 的 allowlist 必须**恰好**覆盖 creator.identity 的公钥指纹，别的一概不放行。

## 为什么需要这条守卫（2026-11-30 真实误报）

新增 6 个组件后 `secret scan` 报 6 条 `generic-api-key`，全部指向
`market/components/<分类>/<id>/creator.identity` 第 4 行的 `key_fingerprint` 字段
（值是 32 位小写 hex）。

那是 **SHA-256(ed25519 公钥原始 32 字节) 的前 16 字节 hex** ——
**公钥摘要，不是私钥**，客户端要靠它验签，公开是设计意图。
32 位小写 hex 恰好命中 `generic-api-key` 的形态判据。

## 判据（收窄，不是放开）

白名单只允许「`creator.identity` 文件里 `key_fingerprint` 那一行」：

| 场景 | 应当 |
|---|---|
| `creator.identity` 的 `key_fingerprint` | **放行**（公钥摘要） |
| `creator.identity` 里别的 32-hex 字段（`api_key` 等） | **仍报** |
| 其他文件名下的同名行 | **仍报**（路径模式锚定文件名） |

全文件放行会让「有人把私钥写进 creator.identity」不再被发现。

## ★ 两个踩过的坑

**① 转义层数**：第一版正则写 `\s*`，经「Python → TOML → 正则」三层转义后
反斜杠被吃掉，规则**静默失配**（白名单看起来配好了，实际一条都不匹配，
本地测试当场红）。改成 `[ ]*` 字符类写法，并加守卫断言「模式里不许出现反斜杠」。

**② 守卫自己成了泄露源**：第一版把样例密钥写成**真实形态的字符串**，
于是 gitleaks 扫到了**这个测试文件自己**（4 条 `generic-api-key`）。
修法不是给它也加白名单（那等于给测试文件开后门），而是**运行时拼接**：
样例在源码里永远不构成一个完整密钥形态，只有运行时才拼出来。
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
_CONFIG = _ROOT / ".gitleaks.toml"

#: 32 位小写 hex 指纹（运行时拼接：源码里不构成完整形态，避免守卫自己成为扫描目标）。
_HEX32 = "4c3014" + "804d85de" + "2568f85e" + "62a30484" + "29"


def _allowlist() -> dict:
    data = tomllib.loads(_CONFIG.read_text(encoding="utf-8"))
    rules = {rule["id"]: rule for rule in data.get("rules", [])}
    assert "generic-api-key" in rules, "缺少 generic-api-key 规则覆盖"
    return rules["generic-api-key"]["allowlist"]


def test_config_exists_and_extends_defaults() -> None:
    data = tomllib.loads(_CONFIG.read_text(encoding="utf-8"))
    assert data.get("extend", {}).get("useDefault") is True, (
        "必须 extend 默认规则集 —— 否则白名单会顺带关掉其它所有内置规则"
    )


def test_allowlist_paths_cover_creator_identity() -> None:
    allow = _allowlist()
    patterns = [re.compile(p) for p in allow["paths"]]
    for candidate in (
        "market/components/convert/slugify/creator.identity",
        "market/plugins/url-canonicalizer/creator.identity",
        "market/templates/sites--market--hackernews/creator.identity",
    ):
        assert any(p.search(candidate) for p in patterns), f"{candidate} 未被任何路径模式覆盖"

    for excluded in (
        "market/components/convert/slugify/recipe.json",
        "market/plugins/url-canonicalizer/plugin.py",
    ):
        assert not any(p.search(excluded) for p in patterns), f"{excluded} 不该被路径模式覆盖"


def test_allowlist_regex_matches_only_the_fingerprint_line() -> None:
    allow = _allowlist()
    assert allow.get("regexTarget") == "match"
    regexes = [re.compile(r) for r in allow["regexes"]]

    allowed = '"key_fingerprint": "' + _HEX32 + '"'
    assert any(r.search(allowed) for r in regexes), "指纹行必须被放行"

    # 反向：同文件里的**别的**字段不能被放行
    for field in ("api_key", "private_key", "secret"):
        forbidden = f'"{field}": "' + _HEX32 + '"'
        assert not any(r.search(forbidden) for r in regexes), f"不该放行: {field}"
    assert not any(r.search('"key_fingerprint": "abc"') for r in regexes)
    assert not any(r.search('"key_fingerprint": "' + _HEX32.upper() + '"') for r in regexes)


def test_allowlist_regexes_have_no_backslash() -> None:
    """★ 转义层数陷阱：多层转义会静默吃掉反斜杠，规则看起来配好了却不匹配。"""
    allow = _allowlist()
    for pattern in [*allow["paths"], *allow["regexes"]]:
        assert "\\" not in pattern, (
            f"模式里含反斜杠，容易在 TOML/shell/正则多层转义中失真: {pattern!r}"
        )
