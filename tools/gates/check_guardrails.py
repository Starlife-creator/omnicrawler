"""六行断言门禁（审查报告 §8）——给每条"声明"配一条能证伪它的断言。

检查项（任一失败 → 退出码 1，fail-closed）：
1. 两仓 `.gitattributes` 规则命中数 > 0          —— 字节稳定性声明真的存在
2. DEFAULT_DOCS 每一项都存在                     —— CLI 文档门禁覆盖范围不缩水
3. SCANNER 路径存在                              —— 发布前扫描器真的在（S41）
4. SBOM 组件名属于生成它的解释器的发行包集合（工具链例外见 check_sbom）
5. `.sig` 工作区字节 == git blob 字节             —— 签名文件没有工作区漂移
6. `locale/*.po` 非中文 msgstr 比例 > 阈值        —— en_US 语言包不是半成品（S42）

市场仓缺席语义（release run 32264465809 修复）：
OmniCrawler-market 定位是**联网市场**——运行时经 URL 访问，主仓流水线不必然
本地 clone。quality 流水线显式 clone 同级市场仓（检查照常全强度执行）；
release 聚合 job 不 clone（合法状态）。因此 [1] 的市场仓部分、[3]、[5]
在 ``MARKET_ROOT`` 不存在时**打印 NOTE 并跳过**，而非失败；市场仓在场时
判定标准一字不降。仓库检查不应拿汇总环境的包清单比对平台构建产物。

默认运行全部检查（可用 --sbom 指定路径，缺省为仓库根 SBOM.json）。
平台构建脚本用生成 SBOM 的同一解释器执行 --producer-sbom <cdx.json>，仅检查 [4]；
发布汇总用 --repository-only 执行其余检查，另以 uv.lock 和各平台原始 SHA-256
清单核验下载的 SBOM。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MARKET_ROOT = REPO_ROOT.parent / "OmniCrawler-market"
PO_THRESHOLD_DEFAULT = 0.95
_PO_MSGSTR_CJK = re.compile(r'^msgstr ".*[\u4e00-\u9fff]')

# Windows CI 的 stdout 默认是 GBK/charmap，print 中文（如失败详情）会抛
# UnicodeEncodeError 且**掩盖真实的失败原因**。强制 UTF-8 输出。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def _git_blob(repo: Path, path: Path) -> bytes:
    """取指定路径在 git 索引（HEAD）中的字节。"""
    rel = path.relative_to(repo).as_posix()
    result = subprocess.run(
        ["git", "-C", str(repo), "show", f"HEAD:{rel}"],
        capture_output=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git show HEAD:{rel} 失败: {result.stderr.decode(errors='replace')[:200]}")
    return result.stdout


def check_gitattributes() -> list[str]:
    issues: list[str] = []
    targets: list[tuple[str, Path]] = [("主仓", REPO_ROOT)]
    if MARKET_ROOT.is_dir():
        targets.append(("市场仓", MARKET_ROOT))
    else:
        print(f"NOTE [1] 市场仓不在本地（{MARKET_ROOT}）：市场经 URL 联网访问，"
              "跳过其 .gitattributes 检查（quality 流水线 clone 后照常校验）")
    for label, root in targets:
        path = root / ".gitattributes"
        if not path.is_file():
            issues.append(f"[1] {label} 缺少 .gitattributes")
            continue
        rules = [
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        if not rules:
            issues.append(f"[1] {label} .gitattributes 没有任何生效规则")
    return issues


def check_docs() -> list[str]:
    """DEFAULT_DOCS 每一项都必须存在（S44 修复后的同款约束）。"""
    sys.path.insert(0, str(REPO_ROOT / "tools"))
    try:
        from check_cli_docs import DEFAULT_DOCS  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover
        return [f"[2] 无法导入 check_cli_docs.DEFAULT_DOCS: {exc}"]
    missing = [name for name in DEFAULT_DOCS if not (REPO_ROOT / name).is_file()]
    return [f"[2] DEFAULT_DOCS 缺失: {name}" for name in missing]


def check_scanner() -> list[str]:
    if not MARKET_ROOT.is_dir():
        print(f"NOTE [3] 市场仓不在本地（{MARKET_ROOT}）：跳过扫描器存在性检查"
              "（quality 流水线 clone 后照常校验）")
        return []
    scanner = MARKET_ROOT / "tools" / "scan_plugin.py"
    if not scanner.is_file():
        return [f"[3] 发布前扫描器不存在: {scanner}"]
    return []


def _installed_distributions() -> set[str]:
    """当前环境已安装的发行版名（小写、`_` 归一为 `-`）。**不依赖 pip**。

    ★ 用 `importlib.metadata` 而不是 `pip freeze`：后者在 `uv` 建的 venv 里根本不存在，
    而原实现又不检查返回码 ⇒ 静默退化成空集（见 `check_sbom` 的注释）。
    """
    try:
        from importlib import metadata

        names = [dist.metadata["Name"] for dist in metadata.distributions()]
    except Exception:  # noqa: BLE001 - 枚举失败时返回空集，由调用方判红
        return set()
    return {n.lower().replace("_", "-") for n in names if n}

def check_sbom(sbom_path: Path | None) -> list[str]:
    path = sbom_path or (REPO_ROOT / "SBOM.json")
    if not path.is_file():
        return [f"[4] SBOM 不存在: {path}"]
    try:
        sbom = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"[4] SBOM 无法解析: {path}（{exc}）"]
    components = sbom.get("components", [])
    if not components:
        return ["[4] SBOM components 为空"]
    bad = [
        comp.get("name", "?")
        for comp in components
        if "not-installed" in str(comp.get("version", ""))
    ]
    if bad:
        return [f"[4] SBOM 含非法版本号（{len(bad)} 个）: {bad[:5]}..."]
    # 与同一环境 pip freeze 比对：
    # - SBOM 的每个包必须真实存在于环境（SBOM ⊆ freeze），但排除工具链包
    #   （pip/setuptools/wheel）——新版 pip freeze 默认不列出它们，而依赖树
    #   里可能经 build 依赖引入；两者都是平台预期差异，不是"假包"。
    # - freeze ⊆ SBOM 不强制：runner 预装无关工具（pipx 等）不在依赖树中，
    #   若要求 SBOM 覆盖它们会让门禁在部分平台误报。
    # ★ 2026-09-17 修复：**原实现依赖 pip 且不检查返回码** ——
    #   原为 `subprocess.run([sys.executable, "-m", "pip", "freeze"]).stdout`，
    #   而 `uv sync` 建的 venv **默认不含 pip** ⇒ stdout 为空 ⇒ `frozen` 为空集
    #   ⇒ **SBOM 里每一个包都被报成「环境中不存在」**（v0.13.0 的 finalize 就是这样红掉的：
    #   报 30 个，且列表从字母序最前的 `anyio` 开始，而那些包明明就在所选 extra 里）。
    #   改用 `importlib.metadata`（stdlib、不依赖 pip），并在**枚举为空时明确报错**
    #   —— 判据必须自己说得出「我没能度量」，而不是把空集当成「一个都不存在」。
    frozen = _installed_distributions()
    if not frozen:
        return [
            f"[4] 无法枚举当前环境的已安装包（解释器 {sys.executable}）⇒ 本判据不能空转；"
            "不会把 SBOM 的包误报成缺失。请检查该解释器是否可用 importlib.metadata 枚举。"
        ]
    sbom_names = {comp["name"].lower().replace("_", "-") for comp in components}
    fake = sorted(
        name
        for name in (sbom_names - frozen)
        if name not in {"pip", "setuptools", "wheel"}
    )
    if fake:
        return [
            f"[4] SBOM 包含环境中不存在的包（{len(fake)} 个）: {fake[:8]}... "
            "(SBOM 必须由 generate_sbom.py 从真实环境生成)"
        ]
    return []


def check_sig_bytes() -> list[str]:
    """市场仓已发布插件的签名文件：工作区字节必须等于 git 索引字节。

    glob 全部 plugins/*/plugin.py.sig，避免硬编码示例插件名导致改名/删除
    时脆性失败（P2-6）。无签名文件时无可比对，返回空。市场仓不在本地
    （联网市场定位）时同样无比对对象，打印 NOTE 后返回空。
    """
    issues: list[str] = []
    plugins_root = MARKET_ROOT / "plugins"
    if not MARKET_ROOT.is_dir():
        print(f"NOTE [5] 市场仓不在本地（{MARKET_ROOT}）：跳过签名文件漂移检查"
              "（quality 流水线 clone 后照常校验）")
        return []
    sig_files = sorted(plugins_root.glob("*/plugin.py.sig")) if plugins_root.is_dir() else []
    for sig in sig_files:
        working = sig.read_bytes()
        try:
            blob = _git_blob(MARKET_ROOT, sig)
        except RuntimeError as exc:
            issues.append(f"[5] {exc}")
            continue
        if working != blob:
            issues.append(f"[5] 签名文件工作区字节与 git 索引不一致（存在未提交漂移）: {sig}")
    return issues


def check_po(threshold: float) -> list[str]:
    po_files = list((REPO_ROOT / "locale").rglob("*.po"))
    if not po_files:
        return ["[6] 未找到任何 .po 文件"]
    issues: list[str] = []
    for po in po_files:
        lines = po.read_text(encoding="utf-8").splitlines()
        total = sum(1 for line in lines if line.startswith("msgstr "))
        chinese = sum(1 for line in lines if _PO_MSGSTR_CJK.match(line))
        if total == 0:
            continue
        ratio = 1.0 - chinese / total
        if ratio < threshold:
            issues.append(
                f"[6] {po.relative_to(REPO_ROOT)} 中文 msgstr 比例 "
                f"{(1 - ratio):.1%}（非中文 {ratio:.1%} < {threshold:.0%}）"
            )
    return issues


def main() -> int:
    parser = argparse.ArgumentParser(description="六行断言门禁（审查报告 §8）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sbom", type=Path, help="Run all guardrails with this producer SBOM")
    mode.add_argument("--producer-sbom", type=Path, help="Only check SBOM membership in this interpreter")
    mode.add_argument("--repository-only", action="store_true", help="Run repository checks, not a producer check")
    parser.add_argument("--po-threshold", default=PO_THRESHOLD_DEFAULT, type=float)
    args = parser.parse_args()

    if args.producer_sbom is not None:
        checks = [check_sbom(args.producer_sbom)]
    else:
        checks = [
            check_gitattributes(),
            check_docs(),
            check_scanner(),
            check_sig_bytes(),
            check_po(args.po_threshold),
        ]
        if not args.repository_only:
            checks.append(check_sbom(args.sbom))
    issues = [item for group in checks for item in group]
    for issue in issues:
        print(f"FAIL {issue}")
    if issues:
        print(f"\n{len(issues)} 项门禁未通过。")
        return 1
    print("OK: selected guardrails passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
