"""`tools/releasing/post_bump_steps.py` 的判据：幂等 · 不静默 · 漂移可见。

★ 这个工具存在的理由是"bump 之后有三处手工补齐漏过"。所以用例的重点不是"它会改文件"，
而是**"漏了会被发现"**：版本号不认识必须报错、版本头漂移必须报出来、重复执行必须 skip。
"""

from __future__ import annotations

import json
from pathlib import Path

from tools import post_bump_steps as pbs

OLD = "0.13.0"
NEW = "0.13.1"
DRIFTED = "0.12.0"


def _stage(root: Path) -> Path:
    """搭一棵最小仓库：uv.lock + 两个版本声明的门禁页 + 带版本头的文档 + 已重命名的报告。

    也包含 `schemas/sdk-public-api.json` —— 它是真实仓库的一部分，
    且它的 `application_version` 是 `check_sdk_api` 的判据对象。不放进夹具，
    这几条用例就会在「文件不存在」上失败，而那不是它们要守的东西。
    """
    (root / "docs" / "releases").mkdir(parents=True)
    (root / "docs" / "archive").mkdir(parents=True)
    (root / "docs" / "archive" / "README.md").write_text(
        f"# archive\n\n当前版本线为 **{OLD}**（见 pyproject.toml）。\n", encoding="utf-8"
    )
    (root / "uv.lock").write_text(
        "version = 1\n\n"
        "[[package]]\n"
        'name = "something-else"\n'
        'version = "9.9.9"\n'
        "\n"
        "[[package]]\n"
        f'{pbs._PROJECT_ANCHOR}version = "{OLD}"\nsource = {{ editable = "." }}\n',
        encoding="utf-8",
    )
    (root / "docs" / "releases" / "README.md").write_text(
        f"| `RELEASE_REPORT_{OLD}.md` | 当前版本 {OLD} 的发布报告 |\n", encoding="utf-8"
    )
    (root / "docs" / "releases" / f"RELEASE_REPORT_{NEW}.md").write_text(
        "placeholder\n", encoding="utf-8"
    )
    _stage_sdk(root, app_version=OLD)
    for name, version in (
        ("INSTALLATION.md", OLD),
        ("LINUX_INSTALL.md", OLD),
        ("OPERATIONS.md", DRIFTED),  # 既不是 OLD 也不是 NEW ⇒ 漂移
    ):
        (root / "docs" / name).write_text(
            f"# {name}\n\n{pbs._VERSION_HEADER}{version} · 配置协议：v5\n", encoding="utf-8"
        )
    return root


def test_applies_all_steps_then_is_idempotent(tmp_path: Path) -> None:
    root = _stage(tmp_path)
    draft = tmp_path / "draft.md"
    draft.write_text("# OmniCrawler 0.13.1 发布报告\n\n真实内容\n", encoding="utf-8")

    assert pbs.run(root, OLD, NEW, draft, dry_run=False) == 0

    # ① uv.lock 项目版本改了，其它包的版本不受影响
    lock = (root / "uv.lock").read_text(encoding="utf-8")
    assert f'{pbs._PROJECT_ANCHOR}version = "{NEW}"' in lock
    assert 'name = "something-else"\nversion = "9.9.9"' in lock

    # ② 两个版本声明门禁页的引用同步（releases 与 archive 各一处）
    assert f"RELEASE_REPORT_{NEW}.md" in (root / "docs" / "releases" / "README.md").read_text(
        encoding="utf-8"
    )
    assert f"当前版本线为 **{NEW}**" in (root / "docs" / "archive" / "README.md").read_text(
        encoding="utf-8"
    )

    # ③ 版本头：OLD → NEW；漂移的那份**不动**
    assert f"{pbs._VERSION_HEADER}{NEW}" in (root / "docs" / "INSTALLATION.md").read_text(
        encoding="utf-8"
    )
    assert f"{pbs._VERSION_HEADER}{DRIFTED}" in (root / "docs" / "OPERATIONS.md").read_text(
        encoding="utf-8"
    )

    # ④ 报告正文换成草稿内容
    assert (root / "docs" / "releases" / f"RELEASE_REPORT_{NEW}.md").read_text(
        encoding="utf-8"
    ) == draft.read_text(encoding="utf-8")

    # ★ 幂等：再跑一次必须全是 skip（但 run 的返回仍是 0）
    assert pbs.run(root, OLD, NEW, draft, dry_run=False) == 0
    assert pbs.fix_uv_lock(root, OLD, NEW, dry_run=True).status == pbs._STATUS_SKIP
    assert all(
        r.status == pbs._STATUS_SKIP
        for r in pbs.fix_version_statements(root, OLD, NEW, dry_run=True)
    )
    assert pbs.install_report(root, draft, NEW, dry_run=True).status == pbs._STATUS_SKIP


def test_check_reports_pending_then_clean(tmp_path: Path) -> None:
    """`--check` 是只读的：未完成 ⇒ 非零；完成 ⇒ 0；且**不修改任何文件**。"""
    root = _stage(tmp_path)
    draft = tmp_path / "draft.md"
    draft.write_text("fresh content\n", encoding="utf-8")
    before = {
        p: p.read_bytes() for p in root.rglob("*") if p.is_file()
    }

    assert pbs.run(root, OLD, NEW, draft, dry_run=True) == 1, "未完成时必须判红"
    after = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert after == before, "--check 不得改动任何文件"

    assert pbs.run(root, OLD, NEW, draft, dry_run=False) == 0
    assert pbs.run(root, OLD, NEW, draft, dry_run=True) == 0, "补齐后 --check 必须通过"


def test_uv_lock_anchor_missing_is_an_error_not_a_silent_pass(tmp_path: Path) -> None:
    """★ 反向断言：锚点没了 ⇒ 必须报错退出，而不是"看着像成功"。"""
    root = _stage(tmp_path)
    (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    result = pbs.fix_uv_lock(root, OLD, NEW, dry_run=False)
    assert result.status == pbs._STATUS_ERROR
    assert "anchor" in result.message
    assert pbs.run(root, OLD, NEW, None, dry_run=False) == 1


def test_uv_lock_unexpected_project_version_is_an_error(tmp_path: Path) -> None:
    """★ 反向断言：项目版本既不是 old 也不是 new ⇒ 明确报错并**说出实际值**。"""
    root = _stage(tmp_path)
    lock = (root / "uv.lock").read_text(encoding="utf-8").replace(f'"{OLD}"', '"0.9.9"')
    (root / "uv.lock").write_text(lock, encoding="utf-8")
    result = pbs.fix_uv_lock(root, OLD, NEW, dry_run=False)
    assert result.status == pbs._STATUS_ERROR
    assert "0.9.9" in result.message, "要报出实际值，便于判断是不是版本号记错了"


def test_version_header_drift_is_reported_but_not_rewritten(tmp_path: Path) -> None:
    """★ 漂移只报告、不代改：某份文档可能**有意**标注更早的适用版本。"""
    root = _stage(tmp_path)
    _, drift = pbs.fix_version_headers(root, OLD, NEW, dry_run=False)
    assert any("OPERATIONS.md" in line and DRIFTED in line for line in drift), drift
    assert not any("INSTALLATION.md" in line for line in drift), "已同步的那份不该被报漂移"
    assert f"{pbs._VERSION_HEADER}{DRIFTED}" in (root / "docs" / "OPERATIONS.md").read_text(
        encoding="utf-8"
    ), "漂移文档不得被改写"


def test_missing_report_draft_is_reported(tmp_path: Path) -> None:
    root = _stage(tmp_path)
    result = pbs.install_report(root, tmp_path / "nope.md", NEW, dry_run=False)
    assert result.status == pbs._STATUS_ERROR
    assert pbs.run(root, OLD, NEW, tmp_path / "nope.md", dry_run=False) == 1


def test_missing_archive_gate_page_is_reported(tmp_path: Path) -> None:
    """版本声明的门禁页缺失 ⇒ 报错（它是文档门禁要求存在的页面，不能静默跳过）。"""
    root = _stage(tmp_path)
    (root / "docs" / "archive" / "README.md").unlink()
    results = pbs.fix_version_statements(root, OLD, NEW, dry_run=False)
    assert any(r.status == pbs._STATUS_ERROR and "archive" in r.message for r in results), results
    assert pbs.run(root, OLD, NEW, None, dry_run=False) == 1


def test_index_page_and_prose_mentions_are_not_treated_as_headers(tmp_path: Path) -> None:
    """★ 精度要求：只认**行首**的元数据行，并跳过导航页。

    实测（2026-09-20）：`docs/README.md` 在正文里引用「> 适用版本：」这个标记本身，
    按子串匹配会造出一条假漂移 —— 判据必须能区分"自己的元数据"与"正文提到的字符串"。
    """
    root = _stage(tmp_path)
    (root / "docs" / "README.md").write_text(
        "# 文档导航\n\n每个文档须带 `> 适用版本：` 元数据行。\n", encoding="utf-8"
    )
    (root / "docs" / "PROSE_MENTION.md").write_text(
        "# 说明\n\n本页讲 `> 适用版本：` 该怎么写。\n", encoding="utf-8"
    )

    results, drift = pbs.fix_version_headers(root, OLD, NEW, dry_run=False)
    touched = " ".join(r.message for r in results)

    assert "docs/README.md" not in touched, "导航页不是带元数据的文档，不得被处理"
    assert "PROSE_MENTION.md" not in touched, "正文提及不得被当成元数据头"
    # 桩里那份**有意**漂移的 OPERATIONS.md 仍应被报出；但不得多出这两条的假漂移
    assert len(drift) == 1 and "OPERATIONS.md" in drift[0], drift


def test_bold_version_header_is_not_reported_as_drift(tmp_path: Path) -> None:
    """★ 加粗写法 `**1.0.1**` 是**同一版本**，不是漂移。

    由来（批次 3 实测）：旧的 `^> 适用版本：(\\S+)` 会把 `**1.0.1**` 整体当作版本串，
    于是 8 份用加粗写法的文档被报成「假漂移」——而它们其实完全正确。
    版本号必须按**数值**取，不能按原始 token 比。
    """
    root = _stage(tmp_path)
    for name in ("BOLD_ONE.md", "BOLD_TWO.md"):
        (root / "docs" / name).write_text(
            f"# {name}\n\n{pbs._VERSION_HEADER}**{NEW}** · 配置协议：v5\n", encoding="utf-8"
        )

    results, drift = pbs.fix_version_headers(root, OLD, NEW, dry_run=False)
    messages = " ".join(r.message for r in results)

    assert not any("BOLD_ONE.md" in line or "BOLD_TWO.md" in line for line in drift), drift
    assert "BOLD_ONE.md: header already" in messages, "加粗且已同步的文档应判 skip"


def test_bold_old_header_is_rewritten_to_plain_new(tmp_path: Path) -> None:
    """加粗的**旧**版本仍必须被改写（别为了避假漂移而漏改）。"""
    root = _stage(tmp_path)
    (root / "docs" / "BOLD_OLD.md").write_text(
        f"# x\n\n{pbs._VERSION_HEADER}**{OLD}** · 配置协议：v5\n", encoding="utf-8"
    )

    assert pbs.run(root, OLD, NEW, None, dry_run=False) == 0
    body = (root / "docs" / "BOLD_OLD.md").read_text(encoding="utf-8")
    assert f"{pbs._VERSION_HEADER}{NEW}" in body, body
    assert OLD not in body, body


def test_same_version_check_does_not_report_pending(tmp_path: Path) -> None:
    """★ 同版本重跑（--old == --new）不得判「未完成」。

    由来（批次 3 实测）：`--check --old 1.0.1 --new 1.0.1` 恒报 2 step(s) pending，
    因为 `str.replace(old, new)` 在同版本下是空操作、文件里仍有旧引用 ⇒ 永远 done。
    这会让该工具无法作为门禁挂进 CI。
    """
    root = _stage(tmp_path)
    for name in ("INSTALLATION.md", "OPERATIONS.md"):
        (root / "docs" / name).write_text(
            f"# {name}\n\n{pbs._VERSION_HEADER}{OLD} · 配置协议：v5\n", encoding="utf-8"
        )
    (root / "docs" / "releases" / "README.md").write_text(
        f"| `RELEASE_REPORT_{OLD}.md` | 当前版本 {OLD} 的发布报告 |\n", encoding="utf-8"
    )
    (root / "docs" / "archive" / "README.md").write_text(
        f"当前版本线为 **{OLD}**（见 pyproject.toml）。\n", encoding="utf-8"
    )
    lock = (root / "uv.lock").read_text(encoding="utf-8").replace(f'"{NEW}"', f'"{OLD}"')
    (root / "uv.lock").write_text(lock, encoding="utf-8")

    assert pbs.run(root, OLD, OLD, None, dry_run=True) == 0, "同版本时必须判完成"


def _set_project_version(root: Path, version: str) -> None:
    """把 '项目版本' 的三处真源一次写齐：pyproject + SDK 快照的 application_version。

    '--check-current' 同时看这两处 —— 只改 pyproject 会让快照看起来漂移，
    而那不是这些用例想验证的东西。
    """
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "omnicrawler-platform"\nversion = "{version}"\n', encoding="utf-8"
    )
    _stage_sdk(root, app_version=version)


def test_check_current_passes_when_anchors_match(tmp_path: Path) -> None:
    """`--check-current` 在版本自洽时通过（这就是它能挂门禁的形态）。"""
    root = _stage(tmp_path)
    _set_project_version(root, "1.0.1")
    (root / "docs" / "releases" / "README.md").write_text(
        "| `RELEASE_REPORT_1.0.1.md` | 当前版本 1.0.1 的发布报告 |\n", encoding="utf-8"
    )
    (root / "docs" / "archive" / "README.md").write_text(
        "当前版本线为 **1.0.1**（见 pyproject.toml）。\n", encoding="utf-8"
    )

    assert pbs.check_current(root) == []
    assert pbs.run_check_current(root) == 0


def test_check_current_reports_a_drifted_statement_page(tmp_path: Path) -> None:
    """★ 正向判据：门禁页还写着旧版本 ⇒ 必须报出来（这正是漏过两次的那类漂移）。"""
    root = _stage(tmp_path)
    _set_project_version(root, "1.0.1")
    (root / "docs" / "releases" / "README.md").write_text(
        "| `RELEASE_REPORT_1.0.1.md` | 当前版本 1.0.1 的发布报告 |\n", encoding="utf-8"
    )
    (root / "docs" / "archive" / "README.md").write_text(
        "当前版本线为 **0.12.0**（见 pyproject.toml）。\n", encoding="utf-8"
    )

    problems = pbs.check_current(root)
    assert len(problems) == 1 and "0.12.0" in problems[0], problems
    assert pbs.run_check_current(root) == 1


def test_check_current_anchor_missing_is_an_error_not_a_silent_pass(tmp_path: Path) -> None:
    """★ 反向断言：锚点被改写 ⇒ 报「找不到锚点」，**不是**静默跳过。

    若有人把句式改了却没人更新锚点正则，这里必须红——「锚点消失」与「版本正确」
    是两件事，不能让前者伪装成后者。
    """
    root = _stage(tmp_path)
    _set_project_version(root, "1.0.1")
    (root / "docs" / "releases" / "README.md").write_text(
        "| `RELEASE_REPORT_1.0.1.md` | 当前版本 1.0.1 的发布报告 |\n", encoding="utf-8"
    )
    (root / "docs" / "archive" / "README.md").write_text(
        "本目录内容已冻结。\n", encoding="utf-8"
    )

    problems = pbs.check_current(root)
    assert any("anchor not found" in line for line in problems), problems
    assert pbs.run_check_current(root) == 1


def test_check_current_missing_page_is_an_error(tmp_path: Path) -> None:
    """门禁页整个不见了 ⇒ 报错（它是文档门禁要求存在的页面）。"""
    root = _stage(tmp_path)
    _set_project_version(root, "1.0.1")
    (root / "docs" / "releases" / "README.md").unlink()

    problems = pbs.check_current(root)
    assert any("releases/README.md: file not found" in line for line in problems), problems


# ── SDK 公共 API 快照的 application_version ───────────────────────────

def _stage_sdk(root: Path, app_version: str, sdk_version: str = "1.0-preview") -> Path:
    """搭一份最小 ``schemas/sdk-public-api.json``。"""
    (root / "schemas").mkdir(parents=True, exist_ok=True)
    (root / "schemas" / "sdk-public-api.json").write_text(
        "{\n"
        f'  "sdk_version": "{sdk_version}",\n'
        f'  "application_version": "{app_version}",\n'
        '  "sdk_exports": []\n'
        "}\n",
        encoding="utf-8",
    )
    return root


def test_sdk_snapshot_bumps_application_version_only(tmp_path: Path) -> None:
    """**两个版本字段必须分开**：只改 application_version，不许碰 sdk_version。

    为什么这条重要：二者都以 ``_version"`` 结尾，
    子串替换会把契约版本一起改掉 —— 而契约版本与应用版本是**两个独立口径**。
    """
    root = _stage_sdk(tmp_path, app_version=OLD)
    result = pbs.fix_sdk_api_snapshot(root, OLD, NEW)
    assert result.status == pbs._STATUS_DONE, result.message

    payload = json.loads((root / "schemas" / "sdk-public-api.json").read_text(encoding="utf-8"))
    assert payload["application_version"] == NEW
    assert payload["sdk_version"] == "1.0-preview", "SDK 契约版本不该跟着发布版本走"


def test_sdk_snapshot_is_idempotent_and_dry_run_is_read_only(tmp_path: Path) -> None:
    root = _stage_sdk(tmp_path, app_version=OLD)
    assert pbs.fix_sdk_api_snapshot(root, OLD, NEW, dry_run=True).status == pbs._STATUS_DONE
    payload = json.loads((root / "schemas" / "sdk-public-api.json").read_text(encoding="utf-8"))
    assert payload["application_version"] == OLD, "dry-run 不许写盘"

    assert pbs.fix_sdk_api_snapshot(root, OLD, NEW).status == pbs._STATUS_DONE
    assert pbs.fix_sdk_api_snapshot(root, OLD, NEW).status == pbs._STATUS_SKIP


def test_sdk_snapshot_unknown_version_is_an_error_not_a_silent_pass(tmp_path: Path) -> None:
    """既不是旧版也不是新版 ⇒ **必须报错**。静默通过等于把漂移藏起来。"""
    root = _stage_sdk(tmp_path, app_version="9.9.9")
    assert pbs.fix_sdk_api_snapshot(root, OLD, NEW).status == pbs._STATUS_ERROR


def test_sdk_snapshot_missing_key_is_an_error(tmp_path: Path) -> None:
    """键名被改写（schema 变更）⇒ 报错，而不是当成「无需处理」。"""
    (tmp_path / "schemas").mkdir(parents=True)
    (tmp_path / "schemas" / "sdk-public-api.json").write_text(
        '{"sdk_version": "1.0-preview"}\n', encoding="utf-8"
    )
    assert pbs.fix_sdk_api_snapshot(tmp_path, OLD, NEW).status == pbs._STATUS_ERROR


def test_run_covers_sdk_snapshot(tmp_path: Path) -> None:
    """装配层判据：``run()`` 必须真的调用这一步。

    只测叶子函数是**假守卫**：把 ``run()`` 里那行删掉，叶子测试仍然全绿。
    """
    root = _stage_sdk(_stage(tmp_path), app_version=OLD)
    assert pbs.run(root, OLD, NEW, None, dry_run=False) == 0
    payload = json.loads((root / "schemas" / "sdk-public-api.json").read_text(encoding="utf-8"))
    assert payload["application_version"] == NEW, "run() 没有覆盖 SDK 快照，发布后 check_sdk_api 必红"
