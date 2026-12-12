"""P9-A4（B05-017/018）：runtime_paths 白名单与展开根约束测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.core import runtime_paths as rp


def test_resolve_portable_path_allows_app_dir() -> None:
    assert rp.resolve_portable_path("${APP_DIR}/cache").parent == rp.application_dir()


def test_resolve_portable_path_allows_data_dir() -> None:
    """${DATA_DIR} 展开后必须仍落在数据根内。

    ★ 2026-11-26：必须比较 **两端都 resolve 过** 的路径。原来只 resolve 左边，
    右边是 `portable_data_root()` 的原值 —— 两边在开发机上恰好逐字相等，
    在 CI 上则恒不相等，而且是**两个平台两种原因**：

    * macOS：临时目录是 `/var/...` 的符号链接，`resolve()` 之后变成 `/private/var/...`；
    * Windows：runner 的 8.3 短名 `RUNNER~1` 与长名 `runneradmin` 互不相等。

    这两条都不是产品缺陷（`resolve_portable_path` 本来就要 resolve，
    否则白名单比对会被 `..` 绕过），是断言写得太窄。
    """
    rp.portable_data_root.cache_clear()
    resolved = rp.resolve_portable_path("${DATA_DIR}/项目")
    assert resolved.parent == rp.portable_data_root().resolve()


def test_resolve_portable_path_rejects_absolute_outside(tmp_path: Path) -> None:
    rp.portable_data_root.cache_clear()
    outside = Path(tmp_path.anchor) / "omnicrawler-audit-outside.exe"
    with pytest.raises(ValueError, match="越出应用/数据根目录"):
        rp.resolve_portable_path(str(outside))


def test_resolve_portable_path_rejects_traversal(monkeypatch) -> None:
    # `resolve_portable_path` 的白名单是 (application_dir, portable_data_root,
    # install_root)。conftest 为隔离把 `OMNICRAWL_INSTALL_ROOT` 指到了会话临时
    # 目录 —— 那正好是 `${DATA_DIR}/../..` 的落点，于是这条"越界"路径
    # 反而落在允许的根里，断言失效。清掉它，让三个根都回到默认值再测穿越。
    monkeypatch.delenv("OMNICRAWL_INSTALL_ROOT", raising=False)
    rp.portable_data_root.cache_clear()
    with pytest.raises(ValueError, match="越出应用/数据根目录"):
        rp.resolve_portable_path("${DATA_DIR}/../../etc/passwd")


def test_cli_candidates_fallback_for_untrusted(tmp_path: Path) -> None:
    """不可信 CLI 配置（绝对路径不存在/不可信）→ 回退默认探测。"""
    untrusted = tmp_path / "evil-cli"  # 平台无关
    command, candidates = rp.resolve_cli_candidates(str(untrusted))
    assert "evil-cli" not in command
    assert candidates


def test_cli_candidates_rejects_untrusted_file_if_exists(tmp_path: Path) -> None:
    """存在但不满足白名单（名字/位置）的 CLI 文件 → 忽略并回退默认。"""
    untrusted = tmp_path / "evil-cli.exe"
    untrusted.write_text("")
    command, _candidates = rp.resolve_cli_candidates(str(untrusted))
    assert "evil-cli" not in command

# ── 并行虚拟环境（.venv313 / .venv314 …），2026-12-11 补 ──────────────
#
# B05-017 的白名单原先只认字面量 `.venv`，于是并行 venv 里自己装的 CLI
# 一律被判为不可信并静默回退。放开的只是**目录名**，位置判据不变：
# 仍要求 `Scripts/`、`bin/` 直接位于项目根下那一层。


def _project_root() -> Path:
    return Path(rp.__file__).resolve().parents[3]


@pytest.mark.parametrize("venv_name", [".venv", ".venv313", ".venv314"])
@pytest.mark.parametrize("subdir", ["bin", "Scripts"])
def test_project_venv_entry_is_trusted_for_parallel_environments(venv_name: str, subdir: str) -> None:
    """★ 核心判据：项目根下任意 `.venv*` 目录里的 CLI 都可信。"""
    name = "omnicrawler.exe" if subdir == "Scripts" else "omnicrawler"
    candidate = _project_root() / venv_name / subdir / name
    assert rp._is_trusted_cli_path(candidate) is True


def test_unrelated_venv_like_dir_under_project_root_is_trusted_only_at_top_level() -> None:
    """只认项目根**下一层**的 `.venv*`，更深的嵌套不算。"""
    nested = _project_root() / "sub" / ".venv" / "bin" / "omnicrawler"
    assert rp._is_trusted_cli_path(nested) is False


def test_non_venv_directory_is_not_trusted() -> None:
    """★ 反向判据：放宽目录名不等于允许任意目录名。"""
    other = _project_root() / "other" / "bin" / "omnicrawler"
    assert rp._is_trusted_cli_path(other) is False


def test_basename_whitelist_still_applies_in_parallel_venv() -> None:
    """★ 反向判据：目录对了但名字不在白名单，仍必须拒绝。"""
    evil = _project_root() / ".venv313" / "bin" / "evil-cli"
    assert rp._is_trusted_cli_path(evil) is False


def test_traversal_and_outside_paths_still_rejected() -> None:
    """★ 安全边界不变：穿越与项目根外的路径照旧拒绝。"""
    root = _project_root()
    assert rp._is_trusted_cli_path(root / "../evil" / "omnicrawler") is False
    assert rp._is_trusted_cli_path(Path("/tmp") / "omnicrawler") is False
    assert rp._is_trusted_cli_path(root / ".venv" / ".." / ".." / "evil" / "omnicrawler") is False

# ── 自动探测：并行 venv 也要能发现 CLI ───────────────────────────


def test_candidate_venv_roots_prefers_dot_venv() -> None:
    """`.venv` 必须排在最前 —— 惯用名优先，其余按名字排序保证确定性。"""
    roots = rp._candidate_venv_roots(_project_root())
    names = [item.name for item in roots]
    if names:
        assert names[0] == ".venv"
    assert names == sorted(names, key=lambda n: (n != ".venv", n))


def test_candidate_venv_roots_scans_only_one_level(tmp_path: Path) -> None:
    """★ 只扫项目根下一层：嵌套的 venv 不能被探测到，否则会与白名单判据矛盾。"""
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv314" / "bin").mkdir(parents=True)
    (tmp_path / "sub" / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / "notvenv" / "bin").mkdir(parents=True)

    names = [item.name for item in rp._candidate_venv_roots(tmp_path)]
    assert names == [".venv", ".venv314"]
    assert "sub" not in names
    assert "notvenv" not in names


def test_candidate_venv_roots_empty_when_none_exist(tmp_path: Path) -> None:
    """没有 venv 时返回空列表（调用方据此回退裸命令名），不抛异常。"""
    assert rp._candidate_venv_roots(tmp_path) == []


def test_candidate_venv_roots_is_stable_across_calls(tmp_path: Path) -> None:
    """★ 确定性：多次调用顺序一致（不依赖 iterdir 的任意顺序）。"""
    for name in (".venv314", ".venv313", ".venv"):
        (tmp_path / name / "bin").mkdir(parents=True)
    first = [item.name for item in rp._candidate_venv_roots(tmp_path)]
    second = [item.name for item in rp._candidate_venv_roots(tmp_path)]
    assert first == second
    assert first == [".venv", ".venv313", ".venv314"]

def test_every_discovered_venv_cli_is_also_whitelisted() -> None:
    """★ 口径一致性：探测得到的路径，白名单必须认可。

    两条判据分居两个函数（`_candidate_venv_roots` 决定「去哪找」、
    `_is_trusted_cli_path` 决定「信不信」），各改各的就会造出
    「能探测到、但被白名单拒」这种自相矛盾 —— 本用例把二者钉在一起。
    """
    root = _project_root()
    for venv_root in rp._candidate_venv_roots(root):
        for subdir in ("Scripts", "bin"):
            candidate = venv_root / subdir / "omnicrawler"
            assert rp._is_trusted_cli_path(candidate) is True, candidate

# ── 相对路径与符号链接：白名单比的是**真实落点** ──────────────────


def test_relative_cli_path_inside_project_venv_is_trusted(monkeypatch) -> None:
    """★ 相对路径也必须可信（2026-12-11 订正）。

    `project_root` 是绝对路径，而 path 原样参与比较 ⇒ 配置里写
    `.venv/bin/omnicrawler` 会被**永远**判不可信，哪怕它就在项目根内。
    两侧都 resolve 之后比较，才与用户的实际写法一致。
    """
    monkeypatch.chdir(_project_root())
    assert rp._is_trusted_cli_path(Path(".venv/bin/omnicrawler")) is True
    assert rp._is_trusted_cli_path(Path(".venv314/bin/omnicrawler")) is True


def test_symlink_escaping_the_project_is_still_rejected(tmp_path: Path, monkeypatch) -> None:
    """★ 反向判据：resolve 之后比落点 ⇒ 指向项目根外的软链必须被拒。

    这条钉住「放宽目录名」没有顺手把「真实落点」这条判据也放宽掉。
    """
    outside = tmp_path / "outside"
    (outside / "bin").mkdir(parents=True)
    (outside / "bin" / "omnicrawler").write_text("")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(rp, "__file__", str(project / "src" / "omnicrawler" / "core" / "runtime_paths.py"))
    assert rp._is_trusted_cli_path(project / ".venv" / "bin" / "omnicrawler") is True
    try:
        (project / ".venv").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows runner cannot create a filesystem symlink (WinError 1314)")
        raise
    assert rp._is_trusted_cli_path(project / ".venv" / "bin" / "omnicrawler") is False
