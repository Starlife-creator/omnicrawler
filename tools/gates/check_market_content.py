"""市场内容质量：把「审查清单」里**可机器判定**的部分变成证据。

## 背景：信任档位的输入一直没有生产者

`omnicrawler.plugins.plugin_router.classify_in_process_tier` 用 ``gates_evidence`` 决定信任档位：

    T1 = maintainer_signed ∧ gates_evidence ∧ 契约 2 ∧ 无高危能力

市场 catalog 的 schema 也把 ``review_depth`` / ``gates_evidence`` 列为合法字段
（见市场仓库 `tools/catalog_lib/common.py`），`docs/PLUGIN_REVIEW_CHECKLIST.md` 还要求核对它。
但**没有任何代码写过这两个字段**——六个已发布插件的 catalog 条目里它们全为空，
于是「证据齐全 → T1」这条通路**永远走不到**。这是本项目第 5 例「定义了没有生产者」。

## 本工具做什么

对市场 checkout 的每个插件执行**审查清单里可机器判定的部分**，产出 :func:`gates_evidence`，
并据此推导 ``review_depth``：

* 声明过的每个文件都存在（插件本体、签名、身份、包清单、说明文档）；
* ``package_manifest_sha256`` 与包清单**实际内容**一致（这条抓的是「清单改了但哈希没更新」）；
* 签名文件非空（真正的验签仍由维护者私钥流程负责，见 `docs/PLUGIN_REVIEW_CHECKLIST.md`）；
* 许可存在且在市场白名单内；
* ``README.md`` 与 ``tests/`` 存在（「容易理解和复用」的最低可判定形态）。

``--check``（默认）把计算结果与 catalog 声明比对，**声明与证据不一致即失败**；
``--json`` 导出证据，供市场侧的 catalog 生成流程填入（从而给信任档位一个真实输入）。

## 边界（如实说明）

本工具**不替代**人工审查：安全边界、界面质量、文档可读性等仍需人看。
它把「可由机器判定」的部分固化下来，使 ``review_depth`` 有据可依，而不是凭印象填。
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from omnicrawler.plugins.plugin_audit import LICENSE_ALLOWLIST

REPO_ROOT = Path(__file__).resolve().parents[2]

#: 市场仓库在工作区里的默认位置（CI 用 checkout_market.py 拷到同级目录）。
DEFAULT_MARKET = REPO_ROOT.parent / "OmniCrawler-market"

#: 许可白名单 —— ★ **不再在本文件定义**，直接引用 `plugin_audit.LICENSE_ALLOWLIST`（本仓唯一真源）。
#: 2026-09-22 收敛前，这里是**第四份**逐字副本，且口径与门 2 不一致（无 AGPL/GPL 但多 ISC 等），
#: 后果是「市场按门 2 收下的 AGPL 插件会让本门禁变红」。口径统一后由
#: `tests/unit/utils/test_market_content_check.py` 断言二者为同一集合。
SPDX_ALLOWLIST = LICENSE_ALLOWLIST

#: 模块级导入这些**顶层包**意味着「导入期就可能触网」。
_ALWAYS_NETWORK = frozenset(
    {
        "socket", "ssl", "ftplib", "smtplib", "telnetlib", "paramiko",
        "requests", "httpx", "aiohttp", "websockets", "websocket",
    }
)

#: 只有这些**子模块**才做网络 I/O。
#:
#: 刻意精确到子模块：`urllib.parse` 只是字符串解析、`urllib.error` 只是异常类型，
#: 把它们一并算作「触网」会造成误报——实测两个市场插件就因此被误判（首版规则的教训）。
_NETWORK_SUBMODULES = frozenset(
    {"urllib.request", "http.client", "http.server", "xmlrpc.client", "asyncio.streams"}
)

#: 条目里声明的、必须真实存在的文件字段。
REQUIRED_FILE_FIELDS = (
    "plugin_file",
    "signature_file",
    "description_file",
    "creator_identity_file",
    "creator_signature_file",
    "package_manifest_file",
    "creator_package_signature_file",
    "maintainer_package_signature_file",
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def _is_network_module(name: str) -> bool:
    """该模块名是否会在导入期触网。"""
    if name.split(".")[0] in _ALWAYS_NETWORK:
        return True
    return any(name == module or name.startswith(module + ".") for module in _NETWORK_SUBMODULES)


def _module_level_network_imports(plugin_py: Path) -> list[str]:
    """返回 ``plugin.py`` **模块级**导入的网络库名。

    只看模块级：函数体内部按需导入不算「导入期触网」。
    """
    try:
        tree = ast.parse(plugin_py.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return []
    found: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names if _is_network_module(alias.name))
        elif isinstance(node, ast.ImportFrom) and _is_network_module(node.module or ""):
            found.append(node.module or "")
    return found


def _declares_network(entry: dict[str, Any]) -> bool:
    """插件是否声明了网络能力（这类插件按定义「需要网络」，离线可用不适用）。"""
    permissions = entry.get("permissions") or []
    if any("network" in str(item) for item in permissions if isinstance(item, str)):
        return True
    return bool(entry.get("domains"))


def _declaration_gaps(entry: dict[str, Any]) -> set[str]:
    """返回「**没声明**（而不是声明了但文件缺失）」的检查名集合。

    区分的理由：这两件事的后果完全不同。

    * **没声明** —— catalog 条目没写这个字段。条目仍可能靠**另一条完整签名轨**
      正常安装（catalog_lib.build 明确接受 has_sig or has_creator_rail）。
      这是**声明不完整**，不是内容坏了；
    * **声明了但缺失** —— 条目说"包清单在这"，而那个文件不在 / 哈希不符。
      那是**内容真的坏了**，装上去必然验不过。

    混淆两者的代价是：维护者看到"必须修，否则装不上"，去修一个其实能装的东西。
    """
    gaps: set[str] = set()
    for field in REQUIRED_FILE_FIELDS:
        if not str(entry.get(field, "") or ""):
            gaps.add(f"file:{field}")
    if not str(entry.get("package_manifest_file", "") or "") or not str(
        entry.get("package_manifest_sha256", "") or ""
    ):
        gaps.add("package_manifest_sha256")
    for field in ("signature_file", "creator_signature_file", "maintainer_package_signature_file"):
        if not str(entry.get(field, "") or ""):
            gaps.add(f"signature_nonempty:{field}")
    return gaps


def _has_any_complete_rail(entry: dict[str, Any], market: Path) -> bool:
    """条目是否至少有一条**完整可用**的签名轨（整包 或 legacy 单文件）。

    与 catalog_lib.build 的判据同源：has_sig or has_creator_rail。
    有完整轨 ⇒ "没声明整包字段"只是声明不全，不影响安装。
    """
    def _ok(path_rel: str) -> bool:
        return bool(path_rel) and (market / path_rel).is_file()

    package_rail = (
        _ok(str(entry.get("package_manifest_file", "") or ""))
        and _ok(str(entry.get("creator_package_signature_file", "") or ""))
    )
    legacy_rail = _ok(str(entry.get("creator_signature_file", "") or "")) and _ok(
        str(entry.get("creator_identity_file", "") or "")
    )
    return package_rail or legacy_rail


def _check_plugin(entry: dict[str, Any], market: Path) -> dict[str, bool]:
    """对单个 catalog 条目执行可机器判定的检查；返回 检查名 → 是否通过。"""
    checks: dict[str, bool] = {}

    # 1) 声明的文件都存在
    for field in REQUIRED_FILE_FIELDS:
        declared = str(entry.get(field, "") or "")
        checks[f"file:{field}"] = bool(declared) and (market / declared).is_file()

    # 2) 包清单哈希与内容一致
    manifest_field = str(entry.get("package_manifest_file", "") or "")
    expected = str(entry.get("package_manifest_sha256", "") or "")
    manifest_path = market / manifest_field if manifest_field else None
    if manifest_path is not None and manifest_path.is_file() and expected:
        checks["package_manifest_sha256"] = _sha256(manifest_path) == expected
    else:
        checks["package_manifest_sha256"] = False

    # 3) 签名文件非空
    for field in ("signature_file", "creator_signature_file", "maintainer_package_signature_file"):
        declared = str(entry.get(field, "") or "")
        path = market / declared if declared else None
        checks[f"signature_nonempty:{field}"] = bool(
            path is not None and path.is_file() and path.stat().st_size > 0
        )

    # 4) 许可在白名单内
    license_id = str(entry.get("license", "") or "").strip()
    checks["license_allowlisted"] = license_id in SPDX_ALLOWLIST

    # 5) 可理解与可复用的最低可判定形态
    plugin_dir = market / "plugins" / str(entry.get("id", ""))
    checks["readme_present"] = (plugin_dir / "README.md").is_file()
    checks["tests_present"] = (plugin_dir / "tests").is_dir()

    # 6) 离线可用（仅对未声明网络能力的插件适用）
    #    规则：模块级不得导入网络库——否则「没有网络就装不上/跑不起来」。
    #    声明了网络能力的插件按定义需要网络，本项不适用（因此不进证据，避免恒真的假信号）。
    if not _declares_network(entry):
        plugin_py = market / str(entry.get("plugin_file", "") or "")
        checks["offline_import_safe"] = bool(plugin_py.is_file()) and not _module_level_network_imports(
            plugin_py
        )
    return checks


#: **legacy 创作者签名轨**的**已登记清单**：这些插件只有 `plugin.py` 上的 `creator.sig`
#: （单文件签名），没有整包 `package.manifest.json`。
#:
#: ★ 2026-12-04 登记。这不是缺陷：`catalog_lib.build` 的判据是
#:   `has_sig or has_creator_rail`，两条轨**任一完整**即可安装。
#:   它们是在"整包清单协议"之前发布的，按字节不可变的纪律不回改。
#:
#: 登记的目的不是"豁免"而是**防重新发现**：不写下来的话，下一轮维护者会把
#: 这 6 个当成"漏了整包签名"重新排查一遍 —— 本仓已经为同类事浪费过多轮。
#:
#: **判据**：清单外的插件若没有整包清单、只有 legacy 轨 ⇒ **判错**。
#: 这样"新增一个 legacy 轨插件"必须显式登记理由，不能悄悄混进来。
_LEGACY_CREATOR_RAIL: dict[str, str] = {
    "csv-to-records": "整包清单协议之前发布；单文件 creator.sig + creator.identity 完整可验",
    "date-normalizer": "同上",
    "html-to-text": "同上",
    "robots-preflight": "同上",
    "text-dedupe": "同上",
    "url-canonicalizer": "同上",
}

#: **形式项**：影响"这个条目声明得完不完整"，不影响"这份内容有没有问题"。
#:
#: ★ 2026-12-04 分级。此前两类混在 `failed_checks` 里，输出成一句
#:   「未通过 7 项」，维护者第一反应必然是"签名坏了" —— 而 18 个条目里
#:   有 12 个的真实情况是「catalog 条目没声明整包字段」，文件**好好地在盘上**。
#:   一个会误导人的门禁比没有门禁更糟：它训练人忽略输出。
_FORM_CHECK_NAMES = frozenset({"readme_present", "tests_present"})


def classify_failures(
    failed: list[str],
    *,
    declaration_gaps: set[str] | None = None,
    has_complete_rail: bool = False,
) -> tuple[list[str], list[str], list[str]]:
    """把失败项分成 `(substantive, form, undeclared)` 三组。

    * **substantive** —— 内容/签名**真的有问题**：声明的文件不存在、哈希对不上、
      签名为空、许可不在白名单、离线导入不安全。这一类必须修，否则装不上或验不过；
    * **form** —— 只是"没补齐"：缺 README、缺 tests。不影响能否安装与验签；
    * **undeclared** —— catalog 条目**没声明**某个整包字段，而条目**已有一条完整签名轨**。
      这是"声明不完整"，不是内容坏了：catalog_lib.build 接受 has_sig or has_creator_rail，
      用户装得上去。

    判据是**后果**而不是"重要程度"：
    substantive 会让用户装上坏东西或直接失败；
    form/undeclared 都只影响"容易理解和复用"或"声明完备性"。

    ★ 2026-12-04：第二、三组分开是必须的。此前把 undeclared 归进 substantive，
    输出成"必须修，否则装不上" —— 而 18 个条目里有 12 个的整包字段**文件都在盘上**，
    只是 catalog 条目没引用。让维护者去"修"一个能装的东西，是最坏的一种误导。
    """
    gaps = declaration_gaps or set()
    form: list[str] = []
    undeclared: list[str] = []
    substantive: list[str] = []
    for name in failed:
        if name in _FORM_CHECK_NAMES:
            form.append(name)
        elif has_complete_rail and name in gaps:
            # 有完整签名轨 + 只是没声明 ⇒ 不影响安装，不算实质问题。
            undeclared.append(name)
        else:
            substantive.append(name)
    return substantive, form, undeclared


def legacy_rail_unregistered(entry: dict[str, Any], market: Path) -> bool:
    """该条目是否**只有 legacy 轨、且没有登记**在 `_LEGACY_CREATOR_RAIL` 里。

    判据：整包清单不可用（缺文件或缺签名），但 legacy 轨（creator.sig + creator.identity）
    完整 ⇒ 这是"旧轨"，必须显式登记。未登记 ⇒ 判错，让新增的 legacy 轨插件必须
    写出理由，而不是悄悄混进来。
    """
    plugin_id = str(entry.get("id", ""))
    if plugin_id in _LEGACY_CREATOR_RAIL:
        return False
    plugin_dir = market / "plugins" / plugin_id
    # ★ 判据看**盘上的文件**，不看 catalog 条目有没有声明 ——
    #   条目声明不全是一回事（已由 `_declaration_gaps` 处理），
    #   "到底有没有整包清单"是另一回事。混为一谈会把"忘了写字段"
    #   误报成"用了旧协议"。
    has_package_rail = (plugin_dir / "package.manifest.json").is_file() and (
        plugin_dir / "package.manifest.creator.sig"
    ).is_file()
    if has_package_rail:
        return False
    has_legacy_rail = (plugin_dir / "creator.sig").is_file() and (
        plugin_dir / "creator.identity"
    ).is_file()
    return has_legacy_rail


def gates_evidence(entry: dict[str, Any], market: Path) -> dict[str, Any]:
    """产出该条目的门禁证据（可直接写进 catalog 的 ``gates_evidence``）。"""
    checks = _check_plugin(entry, market)
    failed = sorted(name for name, ok in checks.items() if not ok)
    complete_rail = _has_any_complete_rail(entry, market)
    if legacy_rail_unregistered(entry, market):
        # ★ 新增的 legacy 轨插件必须显式登记理由（见 `_LEGACY_CREATOR_RAIL`）。
        #   不判红的话，"再用一次旧协议"就永远不会被看见 —— 而整包清单协议
        #   是有明确理由才引入的（见 `package_manifest.py` 的签名载荷说明）。
        failed = sorted({*failed, "legacy_creator_rail_unregistered"})
    substantive, form, undeclared = classify_failures(
        failed,
        declaration_gaps=_declaration_gaps(entry),
        has_complete_rail=complete_rail,
    )
    return {
        "checks": checks,
        "needs_network": _declares_network(entry),
        "passed": all(checks.values()),
        "complete_signed_rail": complete_rail,
        "failed_checks": failed,
        # ★ 分级输出：让读者一眼分清「坏了」「没齐」「没声明但有完整轨」。
        "failed_substantive": substantive,
        "failed_form": form,
        "failed_undeclared": undeclared,
        "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "gate": "tools/gates/check_market_content.py",
    }


def derived_review_depth(evidence: dict[str, Any]) -> str:
    """由证据推导质量档：全部通过 → ``reviewed``，否则 ``signed_only``。"""
    return "reviewed" if evidence.get("passed") else "signed_only"


def audit_market(market: Path) -> dict[str, Any]:
    """审计整个 catalog，返回每条目的证据与「声明 vs 证据」的一致性问题。"""
    catalog_path = market / "catalog.json"
    if not catalog_path.is_file():
        raise FileNotFoundError(f"找不到 catalog: {catalog_path}")
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))

    results: dict[str, Any] = {}
    issues: list[str] = []
    for entry in catalog.get("plugins", []):
        plugin_id = str(entry.get("id", "?"))
        evidence = gates_evidence(entry, market)
        derived = derived_review_depth(evidence)
        declared = entry.get("review_depth")
        results[plugin_id] = {"evidence": evidence, "derived_review_depth": derived, "declared": declared}

        if declared is None:
            # 未声明不算违规：改由市场侧按需填入（本工具提供的正是那个输入）。
            continue
        if declared != derived:
            issues.append(
                f"{plugin_id}: catalog 声明 review_depth={declared!r}，但机器证据推导为 {derived!r}"
                f"（未通过：{evidence['failed_checks']}）"
            )
        elif declared == "reviewed" and not entry.get("gates_evidence"):
            issues.append(f"{plugin_id}: 声明 reviewed 却没有随附 gates_evidence——该档位无据可依")
    # ★ 2026-12-01：把 `component_capability.check_market()` 接进本门禁。
    #
    # 那个函数在 docstring 里自称「市场发版门禁用」，也补了实现与单测，
    # 但**生产代码里零调用方** —— AST 扫描全仓（src + tools）实得 0 次调用。
    # 结果：「插件声明的组件能力无人提供」这个致命组合，市场照样能发出去，
    # 用户装完插件只在运行期撞 ModuleNotFoundError。
    #
    # 这正是本项目反复出现的「有实现、有单测、生产零调用」的第 N 例：
    # 单测问的是「函数算得对不对」，不是「有没有人用它」。
    try:
        from omnicrawler.services.component_capability import check_market
    except Exception as exc:  # noqa: BLE001 - 导入失败按门禁失败处理，不静默跳过
        raise RuntimeError(f"无法导入 component_capability.check_market：{exc}") from exc
    capability_problems = check_market(
        list(catalog.get("plugins") or []), list(catalog.get("components") or [])
    )
    issues.extend(capability_problems)
    return {"market": str(market), "plugins": results, "issues": issues}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验市场内容质量：把可机器判定的审查项变成证据")
    parser.add_argument("--market", default=str(DEFAULT_MARKET), help="市场 checkout 目录")
    parser.add_argument("--json", dest="json_path", help="把证据报告写入该 JSON 文件")
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="只产出证据、不因声明与证据不一致而失败（用于观察现状）",
    )
    args = parser.parse_args(argv)

    market = Path(args.market).expanduser()
    if not (market / "catalog.json").is_file():
        print(f"跳过：找不到市场 checkout 或 catalog（{market}）", file=sys.stderr)
        return 0

    report = audit_market(market)
    plugins = report["plugins"]
    reviewed = [name for name, item in plugins.items() if item["derived_review_depth"] == "reviewed"]

    print(f"市场内容质量：{len(plugins)} 个插件，机器证据支持 reviewed 的 {len(reviewed)} 个")
    for name, item in sorted(plugins.items()):
        evidence = item["evidence"]
        failed = evidence["failed_checks"]
        substantive = evidence.get("failed_substantive") or []
        form = evidence.get("failed_form") or []
        undeclared = evidence.get("failed_undeclared") or []
        if not failed:
            mark = "通过"
        elif substantive:
            # 只有这一类是真的"坏了"：文件缺失 / 哈希不符 / 签名为空 / 许可越界。
            mark = f"**实质问题 {len(substantive)} 项**"
        else:
            # 没有实质问题：剩下的都是"声明不全"或"没补齐"，不影响安装。
            mark = f"声明/形式待补 {len(undeclared) + len(form)} 项"
        print(f"  {name:<24} {item['derived_review_depth']:<14} {mark}")
        if substantive:
            print(f"      实质问题（必须修，否则装不上或验不过）：{', '.join(substantive)}")
        if undeclared:
            print(
                "      声明不全（已有完整签名轨，不影响安装；要补的是 catalog 条目里的字段）："
                + ", ".join(undeclared)
            )
        if form:
            print(f"      待补形式项（不影响安装与验签）：{', '.join(form)}")

    if args.json_path:
        target = Path(args.json_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"证据报告：{target}")

    if report["issues"]:
        print(f"\n声明与证据不一致 {len(report['issues'])} 项：")
        for issue in report["issues"]:
            print(f"  - {issue}")
        if not args.report_only:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
