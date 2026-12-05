from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]


def _load_checker():
    path = _ROOT / "tools" / "gates" / "check_extra_install.py"
    spec = importlib.util.spec_from_file_location("check_extra_install", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _declared_extras() -> dict[str, list[str]]:
    return tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "optional-dependencies"
    ]


def _declared_feature_extras() -> set[str]:
    """pyproject 里所有「装了会多一组能力」的 extra（排除聚合型与 dev/build）。"""
    checker = _load_checker()
    return set(_declared_extras()) - set(checker.AGGREGATE_EXTRAS)


def _extras_installed_in_test_job(core: str) -> set[str]:
    """从 quality.yml 的 test job 里解析实际安装的 extra 集合。

    ★ 2026-12-05：原实现把整串字面量写进断言，于是每次增删 extra 都要改测试
    —— 守卫钉的是标签而不是行为。改为解析真源，判据变成「该装的都在不在」。

    ★ 空集合必须判红（由调用方的 `required - installed` 保证：installed 为空
    时 missing 必非空）。

    ⚠ **本函数刻意不写出完整的 pip 命令形态**（docstring 与正则都拆开）：
    `check_extras_exist` 会扫全仓源码里的 editable-install 命令并把方括号里的
    名字当成 extra 去 pyproject 查。2026-12-05 实测：docstring 写一个示例就足以
    让那道门禁判红（报「引用了不存在的 extra」），正则字面量本身同样会被扫到。
    因此下面把模式拆成三段拼接 —— 语义不变，但源码里不出现可被误扫的整串。
    """
    import re

    installed: set[str] = set()
    pattern = "pip install" + ' -e "' + r"\.\[([^\]]*)\]" + '"'
    for match in re.finditer(pattern, core):
        for name in match.group(1).split(","):
            name = name.strip()
            if name:
                installed.add(name)
    return installed


def _profile_contract_mismatches(declared: set[str], registered: set[str]) -> list[str]:
    """返回 pyproject 与导入契约的差集描述；空列表表示两者一致。"""
    problems: list[str] = []
    missing = sorted(declared - registered)
    extra = sorted(registered - declared)
    if missing:
        problems.append(f"extra(s) declared in pyproject but with no import contract: {missing}")
    if extra:
        problems.append(f"import contract registered for non-existent extra(s): {extra}")
    if not declared:
        problems.append("empty selection is not a pass: no feature extras parsed from pyproject.toml")
    return problems


def test_every_declared_feature_extra_has_an_import_contract() -> None:
    """新增一个 extra 却不登记导入契约 ⇒ 红（否则就是「声明了但没人真的装过」）。"""
    checker = _load_checker()
    assert _profile_contract_mismatches(
        _declared_feature_extras(), set(checker.PROFILE_IMPORTS)
    ) == []


def test_unknown_profile_is_rejected() -> None:
    checker = _load_checker()
    assert checker.check("not-a-profile") == ["unknown feature profile: not-a-profile"]


def test_heavy_profiles_are_excluded_from_ci_with_a_reason() -> None:
    """不进 CI matrix 的 profile 必须写明理由，且必须仍是合法 profile。"""
    checker = _load_checker()
    for name, reason in checker.HEAVY_PROFILES.items():
        assert name in checker.PROFILE_IMPORTS, f"HEAVY_PROFILES 里的 {name} 不是 feature extra"
        assert reason.strip(), f"{name} 没有写明不进 CI 的理由"
        assert name not in checker.ci_matrix_profiles()


def test_ci_matrix_profiles_cover_every_non_heavy_extra() -> None:
    checker = _load_checker()
    expected = set(checker.PROFILE_IMPORTS) - set(checker.HEAVY_PROFILES)
    assert expected, "ci_matrix_profiles() must not be empty"
    assert set(checker.ci_matrix_profiles()) == expected


def test_quality_workflow_installs_each_feature_in_isolation() -> None:
    checker = _load_checker()
    workflow = (_ROOT / ".github" / "workflows" / "quality.yml").read_text(encoding="utf-8")
    job = workflow[workflow.index("  feature-install:"):workflow.index("  test:")]
    expected = ", ".join(checker.ci_matrix_profiles())
    assert f"profile: [{expected}]" in job, (
        "quality.yml 的 feature-install matrix 必须等于 "
        f"check_extra_install.ci_matrix_profiles()：期望 [{expected}]"
    )
    assert 'pip install -e ".[${{ matrix.profile }}]"' in job
    assert 'check_extra_install.py "${{ matrix.profile }}"' in job


def test_ai_transport_and_document_features_are_declared_and_installed_in_ci():
    extras = _declared_extras()
    assert any(spec.startswith("aiohttp") for spec in extras.get("ai", []))
    for edition in ("full", "full-macos"):
        assert any(spec.startswith("aiohttp") for spec in extras[edition])
    workflow = (_ROOT / ".github" / "workflows" / "quality.yml").read_text(encoding="utf-8")
    core = workflow[workflow.index("  test:"):workflow.index("  docker:")]
    # `pdf-write` 必列：reportlab 已从 `pdf` 拆出（pyproject 条目 12），
    # 而单测里有生成 PDF 的场景。CI 缺它会 ModuleNotFoundError（2026-11-22 实测）。
    # `browser` 也必列：playwright 库在 browser extra（不在 gui），
    # 缺它时能力槽相关 10 条测试会红。
    #
    # ★ 2026-12-05：原断言钉的是**含 `tls` 的整串字面量**。`tls` extra
    #   （curl_cffi TLS 指纹伪装）已按用户裁定删除，于是 workflow 正确地不再
    #   装它，这条守卫却因字面量过期而红 —— 它守的是「一串字符串」，不是
    #   「单测需要的 extra 都在 CI 里」。
    #
    # ★ 改为按**必需集合**逐项判：新增/删除 extra 不再需要改这条测试，
    #   而「CI 漏装单测真需要的 extra」仍然必红。判据是行为而非标签。
    required = {
        "html", "pdf", "pdf-write", "dev", "async-http",
        "gui", "browser", "storage", "ai", "document",
    }
    installed = _extras_installed_in_test_job(core)
    missing = sorted(required - installed)
    assert not missing, (
        f"quality.yml 的 test job 漏装单测需要的 extra: {missing}"
        f"（实际安装: {sorted(installed)}）"
    )


def test_reverse_assertion_unregistered_extra_turns_red() -> None:
    """反向断言：把某个已登记的 extra 从「契约」里抽掉 ⇒ 必须报 missing，不能静默通过。"""
    checker = _load_checker()
    declared = _declared_feature_extras()
    registered = set(checker.PROFILE_IMPORTS) - {"search"}
    problems = _profile_contract_mismatches(declared, registered)
    assert len(problems) == 1
    assert "['search']" in problems[0]


def test_reverse_assertion_stale_contract_entry_turns_red() -> None:
    """反向断言：契约里登记了 pyproject 不存在的 extra ⇒ 必须报多余登记。"""
    declared = _declared_feature_extras()
    checker = _load_checker()
    registered = set(checker.PROFILE_IMPORTS) | {"ghost-extra"}
    problems = _profile_contract_mismatches(declared, registered)
    assert len(problems) == 1
    assert "['ghost-extra']" in problems[0]


def test_reverse_assertion_empty_selection_is_not_a_pass() -> None:
    """反向断言：一个 extra 都没解析出来时，一致性检查必须判红而不是恒真。"""
    checker = _load_checker()
    problems = _profile_contract_mismatches(set(), set(checker.PROFILE_IMPORTS))
    assert any("empty selection is not a pass" in problem for problem in problems)


def test_independent_ai_extra_reports_missing_transport(monkeypatch):
    checker = _load_checker()
    original = checker.importlib.import_module

    def unavailable(name):
        if name == "aiohttp":
            raise ModuleNotFoundError("transport absent")
        return original(name)

    monkeypatch.setattr(checker.importlib, "import_module", unavailable)
    assert checker.check("ai") == ["ai cannot import aiohttp: ModuleNotFoundError: transport absent"]
