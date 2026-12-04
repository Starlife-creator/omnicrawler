"""`tools/gates/check_market_content.py` 的自测——重点是**每类缺陷都能被抓到**。

这个工具的意义是把「审查清单里可机器判定的部分」变成证据，进而给
`plugin_router.classify_in_process_tier` 的 `gates_evidence` 一个真实生产者
（此前该字段**没有任何写入者**，于是「证据齐全 → T1」永远走不到）。
因此自测必须证明：**每一类缺陷都会让它失败**，而不是恒真。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tools.gates.check_market_content import (
    DEFAULT_MARKET,
    SPDX_ALLOWLIST,
    audit_market,
    derived_review_depth,
    gates_evidence,
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _build_market(
    tmp_path: Path,
    *,
    status: str = "ok",
    plugin_source: str = "def handle(op, payload): return {}\n",
    permissions: list[str] | None = None,
) -> tuple[Path, dict]:
    """构造一个最小但**真实可校验**的市场 checkout。``status`` 用来注入缺陷。"""
    market = tmp_path / "market"
    plugin_dir = market / "plugins" / "demo"
    (plugin_dir / "tests").mkdir(parents=True)

    manifest_text = json.dumps({"package_id": "demo", "version": "1.0.0"})
    files = {
        "plugins/demo/plugin.py": plugin_source,
        "plugins/demo/plugin.py.sig": "signature-bytes",
        "plugins/demo/listing.md": "# demo\n",
        "plugins/demo/creator.identity": "identity\n",
        "plugins/demo/creator.sig": "sig\n",
        "plugins/demo/package.manifest.json": manifest_text,
        "plugins/demo/package.manifest.creator.sig": "sig\n",
        "plugins/demo/package.manifest.maintainer.sig": "sig\n",
        "plugins/demo/README.md": "# demo\n",
    }
    for relative, text in files.items():
        (market / relative).write_text(text, encoding="utf-8")
    (plugin_dir / "tests" / "test_demo.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    entry = {
        "id": "demo",
        "license": "MIT",
        "plugin_file": "plugins/demo/plugin.py",
        "signature_file": "plugins/demo/plugin.py.sig",
        "description_file": "plugins/demo/listing.md",
        "creator_identity_file": "plugins/demo/creator.identity",
        "creator_signature_file": "plugins/demo/creator.sig",
        "package_manifest_file": "plugins/demo/package.manifest.json",
        "creator_package_signature_file": "plugins/demo/package.manifest.creator.sig",
        "maintainer_package_signature_file": "plugins/demo/package.manifest.maintainer.sig",
        "package_manifest_sha256": _sha256(manifest_text),
    }
    if permissions is not None:
        entry["permissions"] = permissions

    if status == "missing_file":
        (market / "plugins/demo/README.md").unlink()
    elif status == "manifest_hash_stale":
        entry["package_manifest_sha256"] = "0" * 64
    elif status == "empty_signature":
        (market / "plugins/demo/plugin.py.sig").write_text("", encoding="utf-8")
    elif status == "bad_license":
        entry["license"] = "GPL-3.0-only"
    elif status == "no_tests":
        for child in (plugin_dir / "tests").iterdir():
            child.unlink()
        (plugin_dir / "tests").rmdir()
    elif status == "declared_reviewed_but_failing":
        entry["review_depth"] = "reviewed"
        (market / "plugins/demo/README.md").unlink()
    elif status == "declared_reviewed_without_evidence":
        entry["review_depth"] = "reviewed"

    (market / "catalog.json").write_text(
        json.dumps({"schema_version": 1, "plugins": [entry]}, ensure_ascii=False), encoding="utf-8"
    )
    return market, entry


# --------------------------------------------------------------------------
# 基线：完全合规的插件必须全通过（否则门禁没有区分度）
# --------------------------------------------------------------------------


def test_compliant_plugin_passes_every_check(tmp_path: Path) -> None:
    market, entry = _build_market(tmp_path)
    evidence = gates_evidence(entry, market)
    assert evidence["passed"] is True, evidence["failed_checks"]
    assert derived_review_depth(evidence) == "reviewed"


def test_allowed_licenses_are_recognised(tmp_path: Path) -> None:
    market, entry = _build_market(tmp_path)
    for license_id in sorted(SPDX_ALLOWLIST):
        entry["license"] = license_id
        assert gates_evidence(entry, market)["checks"]["license_allowlisted"], license_id


def test_allowlist_shares_the_single_source_of_truth() -> None:
    """本门禁的白名单必须与 `plugin_audit` **同一个对象**——不许再自带字面量。

    2026-09-22 之前这里是**第四份**逐字副本，且与门 2 口径不一致（无 AGPL/GPL
    但多 ISC 等），后果是「市场按门 2 收下的插件会让本门禁变红」。
    `is` 而非 `==`：相等断言挡不住「复制一份再各自演化」的复发。
    """
    # 走模块属性而非 `import X as y`：后者会命中 ruff N811（常量被重命名为非常量名）。
    from omnicrawler.plugins import plugin_audit

    assert SPDX_ALLOWLIST is plugin_audit.LICENSE_ALLOWLIST, (
        "check_market_content 又变回自带字面量了"
    )


@pytest.mark.parametrize(
    "denied",
    [
        "AGPL-3.0-only",
        "AGPL-3.0-or-later",
        "GPL-2.0-only",
        "GPL-2.0-or-later",
        "GPL-3.0-only",
        "GPL-3.0-or-later",
    ],
)
def test_copyleft_licenses_are_denied(tmp_path: Path, denied: str) -> None:
    """2026-09-22 拍板（方向 B「收紧」）后，AGPL/GPL 系一律判白名单外。

    这条直接对准**用户最贵的损失**：市场收下一个声明 copyleft 许可的插件，
    会让主仓 `quality` 的 `check_market_content` 变红，而作者本地自检却是绿的。
    """
    market, entry = _build_market(tmp_path)
    entry["license"] = denied
    assert not gates_evidence(entry, market)["checks"]["license_allowlisted"], denied


# --------------------------------------------------------------------------
# 每类缺陷都必须被抓到
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected_check"),
    [
        ("missing_file", "check:readme_present"),
        ("manifest_hash_stale", "check:package_manifest_sha256"),
        ("empty_signature", "check:signature_nonempty:signature_file"),
        ("bad_license", "check:license_allowlisted"),
        ("no_tests", "check:tests_present"),
    ],
)
def test_each_defect_class_is_detected(tmp_path: Path, status: str, expected_check: str) -> None:
    market, entry = _build_market(tmp_path, status=status)
    evidence = gates_evidence(entry, market)
    assert evidence["passed"] is False, f"{status} 未被检出"
    assert expected_check.removeprefix("check:") in evidence["failed_checks"], evidence["failed_checks"]
    assert derived_review_depth(evidence) == "signed_only"


def test_missing_declared_file_is_detected(tmp_path: Path) -> None:
    market, entry = _build_market(tmp_path, status="missing_file")
    assert gates_evidence(entry, market)["checks"]["readme_present"] is False


# --------------------------------------------------------------------------
# 「声明 vs 证据」一致性（这才是让 review_depth 有据可依的那一步）
# --------------------------------------------------------------------------


def test_declared_reviewed_without_supporting_evidence_is_an_issue(tmp_path: Path) -> None:
    market, _entry = _build_market(tmp_path, status="declared_reviewed_but_failing")
    report = audit_market(market)
    assert report["issues"], "声明 reviewed 但证据不过关，必须报出"
    assert "review_depth" in report["issues"][0]


def test_declared_reviewed_without_gates_evidence_is_an_issue(tmp_path: Path) -> None:
    market, _entry = _build_market(tmp_path, status="declared_reviewed_without_evidence")
    report = audit_market(market)
    assert any("gates_evidence" in issue for issue in report["issues"]), report["issues"]


def test_undeclared_review_depth_is_not_an_issue(tmp_path: Path) -> None:
    """未声明不算违规：本工具提供的正是「要填什么」的输入。"""
    market, _entry = _build_market(tmp_path)
    assert audit_market(market)["issues"] == []


# --------------------------------------------------------------------------
# 离线可用：只对「未声明网络能力」的插件适用，且不得误报 URL 解析
# --------------------------------------------------------------------------


def test_url_parsing_is_not_flagged_as_network(tmp_path: Path) -> None:
    """★ 误报守卫：`urllib.parse` 只是字符串解析，不是网络 I/O。

    首版规则按顶层包 `urllib` 判定，把市场里两个插件误判为「非离线可用」——
    这条用例锁住那个教训。
    """
    source = "from urllib.parse import urlencode\n\ndef handle(op, payload): return {}\n"
    market, entry = _build_market(tmp_path, plugin_source=source)
    evidence = gates_evidence(entry, market)
    assert evidence["checks"]["offline_import_safe"] is True, evidence["failed_checks"]


def test_module_level_network_import_is_flagged(tmp_path: Path) -> None:
    market, entry = _build_market(tmp_path, plugin_source="import socket\n\n\ndef handle(o, p): return {}\n")
    assert gates_evidence(entry, market)["checks"]["offline_import_safe"] is False


def test_network_import_inside_function_is_allowed(tmp_path: Path) -> None:
    """只有**模块级**导入算「导入期触网」；函数内按需导入不算。"""
    source = "def handle(op, payload):\n    import socket\n    return {}\n"
    market, entry = _build_market(tmp_path, plugin_source=source)
    assert gates_evidence(entry, market)["checks"]["offline_import_safe"] is True


def test_network_declaring_plugin_is_exempt_and_flagged_as_needing_network(tmp_path: Path) -> None:
    """声明了网络能力的插件按定义需要网络——该项不适用（不能拿它当「通过」）。"""
    market, entry = _build_market(
        tmp_path,
        plugin_source="import socket\n\n\ndef handle(o, p): return {}\n",
        permissions=["network:scoped"],
    )
    evidence = gates_evidence(entry, market)
    assert evidence["needs_network"] is True
    assert "offline_import_safe" not in evidence["checks"], "不适用项不应进证据（否则是恒真的假信号）"


@pytest.mark.skipif(not (DEFAULT_MARKET / "catalog.json").is_file(), reason="没有市场 checkout")
def test_real_market_has_no_offline_false_positive() -> None:
    """真实市场里没有插件因 `urllib.parse` 之类被误判为「非离线可用」。"""
    report = audit_market(DEFAULT_MARKET)
    for name, item in report["plugins"].items():
        assert "offline_import_safe" not in item["evidence"]["failed_checks"], (
            f"{name} 被判定为导入期触网——先确认不是 URL 解析之类的误报"
        )


def test_missing_catalog_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="找不到 catalog"):
        audit_market(tmp_path / "nope")


# --------------------------------------------------------------------------
# 真实市场必须干净（否则这条门禁一上线就是红的）
# --------------------------------------------------------------------------


@pytest.mark.skipif(not (DEFAULT_MARKET / "catalog.json").is_file(), reason="没有市场 checkout")
def test_real_market_has_no_declaration_mismatches() -> None:
    report = audit_market(DEFAULT_MARKET)
    assert report["issues"] == [], report["issues"]
    assert len(report["plugins"]) >= 1


@pytest.mark.skipif(not (DEFAULT_MARKET / "catalog.json").is_file(), reason="没有市场 checkout")
def test_real_market_evidence_is_differentiated() -> None:
    """证据要有区分度：检查必须**真的能判红**，不能恒真。

    ★ 2026-11-27 改写。原判据是「真实市场里不能所有插件都通过」——
    那是一条**依赖市场数据分布**的断言：市场内容质量从 10/18 推到 18/18 之后，
    它必然变红，而红的原因恰恰是「我们把活干完了」，不是检查坏了。

    判据换成**在真实市场数据上制造一个已知缺陷**，确认它被单独识别出来：
    这样既不依赖数据分布，又直接证伪「恒真」。
    """
    import copy

    catalog = json.loads((DEFAULT_MARKET / "catalog.json").read_text(encoding="utf-8"))
    target = next(e for e in catalog["plugins"] if e.get("package_manifest_file"))
    assert target["id"], "真实市场里应当至少有一个整包签名插件"

    # 基线：真实条目本身应当通过
    baseline = gates_evidence(target, DEFAULT_MARKET)
    assert baseline["passed"] is True, baseline["failed_checks"]

    # 制造缺陷：把清单哈希改掉一位 ⇒ 必须被 `package_manifest_sha256` 抓住
    broken = copy.deepcopy(target)
    broken["package_manifest_sha256"] = "0" * 64
    evidence = gates_evidence(broken, DEFAULT_MARKET)
    assert evidence["passed"] is False, "改掉清单哈希后仍然通过 —— 这条检查恒真"
    assert "package_manifest_sha256" in evidence["failed_checks"], evidence["failed_checks"]

    # 再证一次「矩阵不是恒假」：换一个真实的缺陷类别
    broken_license = copy.deepcopy(target)
    broken_license["license"] = "WTFPL"
    license_evidence = gates_evidence(broken_license, DEFAULT_MARKET)
    assert license_evidence["passed"] is False
    assert "license_allowlisted" in license_evidence["failed_checks"]


def test_market_gate_fails_when_a_plugin_needs_an_unprovided_component_capability() -> None:
    """`check_market_content` 必须调用 `component_capability.check_market()`。

    2026-12-01 实测：那个函数自称「市场发版门禁用」，也有实现与单测，但**生产代码
    里零调用方**（AST 扫 src + tools 实得 0 次）。于是「插件声明的组件能力无人
    提供」这个致命组合，市场照样能发出去 —— 用户装完插件只在运行期撞
    `ModuleNotFoundError`。

    这是本项目反复出现的「有实现、有单测、生产零调用」的又一例：
    单测问的是「函数算得对不对」，不是「有没有人用它」。
    """
    import json
    import tempfile
    from pathlib import Path

    from tools.gates.check_market_content import audit_market

    repo_root = Path(__file__).resolve().parents[3]
    market = repo_root.parent / "OmniCrawler-market"
    if not (market / "catalog.json").is_file():
        import pytest

        pytest.skip("需要市场仓 checkout")

    catalog = json.loads((market / "catalog.json").read_text(encoding="utf-8"))
    assert catalog.get("plugins"), "市场 catalog 里没有插件 —— 解析路径可能失效"
    # 制造缺口：给第一个插件加一个无人提供的组件能力
    catalog["plugins"][0].setdefault("requires_components", []).append("ocr.no-such-engine")

    scratch = Path(tempfile.mkdtemp()) / "market"
    scratch.mkdir(parents=True)
    (scratch / "catalog.json").write_text(
        json.dumps(catalog, ensure_ascii=False), encoding="utf-8"
    )

    report = audit_market(scratch)
    capability_issues = [i for i in report["issues"] if "组件能力无人覆盖" in i]
    assert capability_issues, (
        "门槛没有检查「插件要求的组件能力无人提供」—— check_market() 没有被调用。"
        "这类组合发出去后，用户装完插件只会在运行期 ImportError/ModuleNotFoundError。"
    )


# --------------------------------------------------------------------------
# ★ 2026-12-04：失败项必须**分级**，不能混成一句「未通过 N 项」
# --------------------------------------------------------------------------


def test_failures_are_split_into_substantive_and_form(tmp_path: Path) -> None:
    """缺 README 属**形式项**，哈希不符属**实质问题** —— 两者不能同组。

    分级的判据是**后果**：实质问题会让用户装上坏东西或直接失败；
    形式项只影响"容易理解和复用"。混在一起输出「必须修，否则装不上」，
    会让维护者去"修"一个其实能装的东西。
    """
    market, entry = _build_market(tmp_path)
    entry["package_manifest_sha256"] = "0" * 64
    (market / "plugins/demo/README.md").unlink()
    evidence = gates_evidence(entry, market)

    assert "package_manifest_sha256" in evidence["failed_substantive"]
    assert "readme_present" in evidence["failed_form"]
    # 两组不得交叉
    assert not set(evidence["failed_substantive"]) & set(evidence["failed_form"])


def test_undeclared_fields_with_complete_rail_are_not_substantive(tmp_path: Path) -> None:
    """★★ **有完整签名轨**、只是 catalog 条目没声明整包字段 ⇒ 不算实质问题。

    这正是市场里 12 个条目的真实形态：整包文件好好地在盘上，只是条目没引用。
    把它们报成"必须修，否则装不上"是最坏的一种误导。
    """
    market, entry = _build_market(tmp_path)
    # 退掉整包声明，但保留 legacy 轨（creator.sig + creator.identity 都在）
    for field in (
        "package_manifest_file",
        "creator_package_signature_file",
        "maintainer_package_signature_file",
        "package_manifest_sha256",
    ):
        entry.pop(field, None)
    evidence = gates_evidence(entry, market)

    assert evidence["complete_signed_rail"] is True, "legacy 轨完整 ⇒ 有可用签名轨"
    assert evidence["failed_substantive"] == [], evidence["failed_substantive"]
    assert "file:package_manifest_file" in evidence["failed_undeclared"], evidence["failed_undeclared"]


def test_undeclared_without_any_rail_is_substantive(tmp_path: Path, monkeypatch) -> None:
    """★ 反向对照：**没有任何完整签名轨**时，缺字段就是实质问题 —— 那样真的装不上。"""
    market, entry = _build_market(tmp_path)
    # 同时拆掉 legacy 轨与整包轨
    (market / "plugins/demo/creator.sig").unlink()
    (market / "plugins/demo/package.manifest.json").unlink()
    evidence = gates_evidence(entry, market)

    assert evidence["complete_signed_rail"] is False
    assert evidence["failed_substantive"], "没有任何完整轨时必须报实质问题"


def test_unregistered_legacy_rail_is_a_real_failure(tmp_path: Path) -> None:
    """★★ 未登记的 legacy 轨 ⇒ 判错（必须显式登记理由）。

    登记表不是为了豁免，是为了**防重新发现**：不写下来的话，下一轮维护者会把
    这 6 个当成"漏了整包签名"重新排查一遍。
    """
    from tools.gates import check_market_content as gate

    market, entry = _build_market(tmp_path)
    for field in (
        "package_manifest_file",
        "creator_package_signature_file",
        "maintainer_package_signature_file",
        "package_manifest_sha256",
    ):
        entry.pop(field, None)
    # ★ 判据看**盘上的文件**：真正的 legacy 轨插件没有整包清单。
    #   只删条目字段（文件还在盘上）是"声明不全"，不是"用了旧协议" ——
    #   这两种情况的处置完全不同，用例必须把前者排除掉。
    (market / "plugins/demo/package.manifest.json").unlink()
    (market / "plugins/demo/package.manifest.creator.sig").unlink()
    # 「demo」不在登记表里 ⇒ 必须被抓到
    assert gate.legacy_rail_unregistered(entry, market) is True
    evidence = gates_evidence(entry, market)
    assert "legacy_creator_rail_unregistered" in evidence["failed_substantive"]

    # 登记之后就不再报（证明登记真的起作用，而不是恒真）
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setitem(gate._LEGACY_CREATOR_RAIL, "demo", "测试用：已登记")
    try:
        assert gate.legacy_rail_unregistered(entry, market) is False
        assert "legacy_creator_rail_unregistered" not in gates_evidence(entry, market)["failed_checks"]
    finally:
        monkeypatch.undo()


def test_reviewed_entries_are_untouched_by_the_split(tmp_path: Path) -> None:
    """★ 反向对照：分级不能把**完全合规**的条目判坏。"""
    market, entry = _build_market(tmp_path)
    evidence = gates_evidence(entry, market)
    assert evidence["passed"] is True
    assert evidence["failed_substantive"] == []
    assert evidence["failed_form"] == []
    assert evidence["failed_undeclared"] == []
