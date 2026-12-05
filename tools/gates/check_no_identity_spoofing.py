"""禁止「身份伪造 / 对抗检测」形态回流到 src/ 与 pyproject.toml。

## 判据来源（2026-12-05 用户裁定）

无头浏览器「呈现为正常有头浏览器」是**兼容性修正**，保留；
「伪造一个不存在的设备/身份」与「对抗服务器端检测」**不是**，删除。
本门禁把这条裁定变成可机检的判据，防止被删的形态随下一次依赖升级或
「参考别的项目」悄悄回来 —— 归档在 `旧代码留档/` 的原文不会被搜索到，
所以只有静态门禁能守住。

## 允许什么（明确写出理由，否则会被当成漏洞）

- `fetching/stealth.min.js`：vendored 的 puppeteer-extra
  extract-stealth-evasions（MIT）。它做的是**呈现层修正** —— 让无头浏览器
  在页面上看起来像正常有头浏览器（webdriver 隐藏、chrome.runtime 补齐、
  permissions 修正）。它不改变「我们是谁」的身份声明。
- `navigator.webdriver` 覆盖（`Object.defineProperty(navigator, 'webdriver', ...)`）：
  同上，属呈现层修正。

这两项由 `browser.stealth_level` 控制，**默认 off**。

## 禁止什么

| 类别 | 形态 |
|---|---|
| 指纹伪造 | Canvas `toDataURL` 篡改、WebGL `getParameter` 篡改、`navigator.plugins` 伪造、AudioContext 噪声、`getTimezoneOffset` 覆盖 |
| 行为模拟 | 鼠标轨迹生成、打字延迟模拟 |
| TLS 指纹 | `impersonate` / `curl_cffi` |
| 验证码识别 | `ddddocr` / `classify_captcha` |
| 依赖 | `patchright` / `curl_cffi`（pyproject） |

## 扫描面

`src/omnicrawler/**/*.py` + `src/**/*.js`（排除 vendored stealth.min.js）
+ `pyproject.toml`。

## 空集合判红

扫到 0 个候选文件说明扫描面坏了（路径改了、glob 失效），此时**判红**：
一个永远扫不到东西的守卫等于没有守卫。

## 用法

```powershell
python tools/gates/check_no_identity_spoofing.py
```
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

OK_MARK = "[OK]"
BAD_MARK = "[FAIL]"

REPO_ROOT = Path(__file__).resolve().parents[2]

#: 允许的 vendored 呈现层脚本（相对 src 的 posix 路径）。理由见模块 docstring。
ALLOWED_VENDORED: frozenset[str] = frozenset({"omnicrawler/fetching/stealth.min.js"})

#: (规则名, 正则, 说明)。正则针对**源码文本**，故刻意写得具体：
#: 只匹配「篡改/伪造」形态，不匹配正常 API 调用（例如 `getParameter` 本身）。
FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "canvas-todataurl-tamper",
        re.compile(r"HTMLCanvasElement\.prototype\.toDataURL\s*="),
        "Canvas toDataURL 篡改（指纹噪声）",
    ),
    (
        "webgl-getparameter-tamper",
        re.compile(r"WebGL(?:2)?RenderingContext\.prototype\.getParameter\s*="),
        "WebGL getParameter 篡改（vendor/renderer 伪装）",
    ),
    (
        "navigator-plugins-spoof",
        re.compile(r"defineProperty\(\s*navigator\s*,\s*['\"]plugins['\"]"),
        "navigator.plugins 伪造",
    ),
    (
        "audiocontext-noise",
        re.compile(r"AudioBuffer\.prototype\.getChannelData\s*=|AudioContext\.prototype\.createAnalyser\s*="),
        "AudioContext 指纹噪声",
    ),
    (
        "timezone-offset-override",
        re.compile(r"Date\.prototype\.getTimezoneOffset\s*="),
        "getTimezoneOffset 覆盖（时区伪装）",
    ),
    (
        "behavior-mouse-path",
        re.compile(r"def\s+mouse_path\s*\(|def\s+scroll_pattern\s*\("),
        "行为模拟（鼠标轨迹 / 滚动模式生成）",
    ),
    (
        "behavior-typing-delay",
        re.compile(r"def\s+type_delay\s*\(|def\s+think_delay\s*\("),
        "行为模拟（打字延迟 / 思考延迟）",
    ),
    (
        "tls-impersonate",
        re.compile(r"\bimpersonate\b|\bcurl_cffi\b"),
        "TLS/HTTP2 指纹伪装",
    ),
    (
        "captcha-recognition",
        re.compile(r"\bddddocr\b|\bclassify_captcha\b|\bclassify_image\b"),
        "验证码识别",
    ),
)

#: pyproject.toml 里禁止出现的依赖名。
FORBIDDEN_DEPENDENCIES: tuple[str, ...] = ("patchright", "curl_cffi", "ddddocr")


def _scan_files(source_root: Path) -> list[Path]:
    """返回扫描面上的文件（已排除允许的 vendored 脚本）。"""
    files: list[Path] = []
    for pattern in ("**/*.py", "**/*.js"):
        for path in sorted(source_root.glob(pattern)):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(source_root).as_posix()
            if relative in ALLOWED_VENDORED:
                continue
            files.append(path)
    return files


def find_violations(source_root: Path, pyproject: Path | None = None) -> list[str]:
    """返回违规清单；空列表表示通过。"""
    problems: list[str] = []
    scanned = _scan_files(source_root)
    if not scanned:
        return [f"{BAD_MARK} 扫描面为空：{source_root} 下没有 .py/.js —— 守卫失效，不算通过"]

    for path in scanned:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        relative = path.relative_to(source_root).as_posix()
        for name, pattern, description in FORBIDDEN_PATTERNS:
            for match in pattern.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                problems.append(
                    f"{BAD_MARK} {relative}:{line}: {description}（规则 {name}）"
                )

    if pyproject is not None and pyproject.is_file():
        text = pyproject.read_text(encoding="utf-8")
        for dependency in FORBIDDEN_DEPENDENCIES:
            for match in re.finditer(rf'(?m)^\s*"?{re.escape(dependency)}[><=~!\[]', text):
                line = text.count("\n", 0, match.start()) + 1
                problems.append(
                    f"{BAD_MARK} {pyproject.name}:{line}: 禁止的依赖 {dependency}"
                )
    elif pyproject is not None:
        problems.append(f"{BAD_MARK} 找不到 {pyproject} —— 依赖侧判据失效")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=REPO_ROOT / "src")
    parser.add_argument("--pyproject", type=Path, default=REPO_ROOT / "pyproject.toml")
    args = parser.parse_args(argv)

    problems = find_violations(args.source_root, args.pyproject)
    scanned = _scan_files(args.source_root)
    for problem in problems:
        print(problem)
    if problems:
        print(
            "identity-spoofing check failed; "
            "呈现层修正（stealth.min.js / navigator.webdriver）允许，"
            "指纹伪造与对抗检测不允许。",
            file=sys.stderr,
        )
        return 1
    print(f"{OK_MARK} identity spoofing: 扫描 {len(scanned)} 个文件，无违规")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
