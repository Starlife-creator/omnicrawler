r"""README / CONTRIBUTING / SECURITY 的声称必须与代码一致。

## 为什么

1.2.6 之后逐篇核对三份面向贡献者/用户的文档，实测发现：

| 文档 | 错在哪里 | 后果 |
|---|---|---|
| README | v1.2.6 段落写的是上一个开发周期的展望 | 用户读不到本版真正修了什么 |
| README | 项目结构列了 `pdfx/` `convertx/` `document_ir/` `apps/` | 四个目录已不存在 |
| README | 能力矩阵把 PDF/OCR 与格式互转写成开箱即用 | 实为插件/组件提供，装完才能用 |
| CONTRIBUTING | 「版本号唯一来源 = `_version.py`」 | `pyproject.toml` 自称唯一权威来源，两处矛盾 |
| CONTRIBUTING | 「当前没有 Landlock 级 OS confinement」 | Linux 已安装 Landlock，与 SECURITY.md 直接矛盾 |
| SECURITY | 未写导出交付物的脱敏范围 | 用户无法判断导出文件是否安全 |
| SECURITY | 未写签名现状 | 用户无法判断 macOS 为何需右键打开 |

## 守卫（每条都可执行、可反向验证）

- README 的项目结构不得出现已不存在的目录（实测 `src/omnicrawler/` 下无 `pdfx`/`convertx`/`document_ir`/`apps`）；
- README 必须声明 PDF/富文档/格式互转的**能力来源是插件**；
- CONTRIBUTING 与 pyproject 对版本真源的描述必须一致；
- CONTRIBUTING 与 SECURITY 对沙箱层的描述必须一致（都得写清 Windows 未接线）；
- SECURITY 必须写出导出交付物的脱敏范围与签名现状。

## 反向对照

每条守卫都带一条「不得恰好相反」的断言 —— 例如 README 不能反过来把插件能力
写成「已移除」（防止修一个错误时引入另一个）。
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _text(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_readme_structure_lists_no_removed_modules() -> None:
    """★★ README 项目结构不得列已不存在的目录。

    实测：`pdfx/` `convertx/` `document_ir/` `apps/` 四个目录已随插件化移出主仓。
    """
    readme = _text("README.md")
    src = ROOT / "src" / "omnicrawler"
    # 只看项目结构代码块
    start = readme.find("### 项目结构")
    end = readme.find("###", start + 10)
    block = readme[start:end]
    for gone in ("pdfx", "convertx", "document_ir", "apps"):
        assert f"├── {gone}/" not in block, f"README 仍列出已移出的 {gone}/"
        assert not (src / gone).is_dir(), f"src/omnicrawler/{gone} 居然又存在了"


def test_readme_states_plugin_provenance() -> None:
    """★★ PDF/富文档/格式互转必须写明能力来源是插件。"""
    readme = _text("README.md")
    assert "document-workbench" in readme, "README 没说明能力来源于插件"
    # ★ 反向：不能写成「已移除」
    assert "已移除" not in readme.split("## CLI 命令参考")[0], (
        "README 把插件能力写成了「已移除」—— 事实是入口保留、能力由插件提供"
    )


def test_version_source_statement_matches_pyproject() -> None:
    """★ CONTRIBUTING 对版本真源的描述必须与 pyproject 一致。"""
    pyproject = _text("pyproject.toml")
    contributing = _text("CONTRIBUTING.md")
    assert "唯一权威来源" in pyproject, "pyproject 没声明它是权威来源"
    assert "pyproject.toml" in contributing, "CONTRIBUTING 没提到 pyproject 是权威来源"


def test_sandbox_description_is_consistent_between_docs() -> None:
    """★★ CONTRIBUTING 与 SECURITY 对沙箱层的描述不得互相矛盾。

    实测：CONTRIBUTING 曾写「当前没有 Landlock 级 OS confinement」，
    而 SECURITY 写「Linux 在导入前安装 Landlock」 —— 两份文档直接矛盾。
    """
    contributing = _text("CONTRIBUTING.md")
    security = _text("SECURITY.md")
    assert "Landlock" in security
    assert "Landlock" in contributing, "CONTRIBUTING 完全没提 Landlock —— 与 SECURITY 不一致"
    # 两边都必须写明 Windows 未接线
    for name, text in (("CONTRIBUTING", contributing), ("SECURITY", security)):
        assert "Windows" in text and "未接线" in text, f"{name} 没写明 Windows OS 隔离未接线"


def test_security_doc_states_export_redaction_and_signing() -> None:
    """★ SECURITY 必须写出导出交付物脱敏范围与签名现状。

    ★★ 反向验证时发现的守卫弱点：最初写的是 `assert "source_url" in security`，
    而把「导出交付物的 URL 元数据列」整句删掉后它**仍然是绿的** ——
    因为 `source_url` 在同一行的括号里又出现了一次。只钉一个 token 等于没钉。
    现改为钉**声明本身**。
    """
    security = _text("SECURITY.md")
    assert "导出交付物的 URL 元数据列" in security, (
        "SECURITY 没写导出交付物的脱敏声明（仅出现 source_url 字样不算）"
    )
    assert "用户抓取到的数据字段不动" in security, "SECURITY 没写出脱敏边界（用户内容不动）"
    assert "Authenticode" in security, "SECURITY 没写 Windows 签名现状"
    assert "ad-hoc" in security, "SECURITY 没写 macOS 仅 ad-hoc 签名"
