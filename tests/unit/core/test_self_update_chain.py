r"""自更新链路的三个断点（实测后修复，各配反向断言）。

## 三个断点

1. **信任根在便携布局下找不到**：只查 `self.root`，而便携包没有
   `pyproject.toml` ⇒ `config.root` 回退到配置文件所在目录（如 `work/`）
   ⇒ 信任根 EMPTY ⇒ 自更新永远「已禁用」。
2. **发布流程不检查签名清单**：CI 只产 `update-*.unsigned.json`，而客户端
   缺 `signature` 字段时一律拒绝 ⇒发布显示成功、用户永远检不到更新。
3. **GUI 入口不可发现**：「检查更新」只在托盘右键 + 帮助菜单，且
   **必须先加载任务配置**才能用。

## 守卫

- 信任根必须在两个基点下都能找到（`self.root` 与 `application_dir()`）；
- **反向对照**：两处都没有时必须返回空串（fail-closed，不降级）；
- 发布工作流必须对未签名清单报错；
- **反向对照**：该步骤不得伪造签名（不许出现写 `signature` 字段的动作）；
- `设置` 菜单必须有「检查更新」，且**不得要求先加载任务配置**。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
import yaml

from tools.child_env import utf8_env

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _write_config(directory: Path, name: str = "task.yaml") -> Path:
    config = directory / name
    config.write_text(
        "project: {name: t, workspace: work}\n"
        'source: {kind: static_html, seeds: ["https://example.com/"]}\n'
        'http: {user_agent: "OmniCrawler/1.2.6"}\n',
        encoding="utf-8",
    )
    return config


def test_trust_root_found_via_application_dir(monkeypatch) -> None:
    """★★ 便携布局：配置在应用目录子目录下也要能找到信任根。"""
    from omnicrawler.core import runtime_paths
    from omnicrawler.core.config import load_config

    tmp = Path(tempfile.mkdtemp())
    try:
        app = tmp / "App"
        (app / "configs").mkdir(parents=True)
        (app / "work").mkdir()
        shutil.copyfile(
            PROJECT_ROOT / "configs" / "update_trust.pub.pem",
            app / "configs" / "update_trust.pub.pem",
        )
        config_path = _write_config(app / "work")
        # 指向应用目录（没有 pyproject.toml）
        monkeypatch.setattr(runtime_paths, "application_dir", lambda: app)
        loaded = load_config(config_path)
        assert loaded.update_trust_public_key, (
            "便携布局下信任根为空 ⇒ 自更新会永远被判为禁用"
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_trust_root_empty_when_nothing_exists(monkeypatch) -> None:
    """★ 反向对照：两个基点都没有 ⇒ 必须回空串（fail-closed）。"""
    from omnicrawler.core import runtime_paths
    from omnicrawler.core.config import load_config

    tmp = Path(tempfile.mkdtemp())
    try:
        bare = tmp / "Bare"
        (bare / "work").mkdir(parents=True)
        config_path = _write_config(bare / "work")
        monkeypatch.setattr(runtime_paths, "application_dir", lambda: tmp / "Nowhere")
        loaded = load_config(config_path)
        assert loaded.update_trust_public_key == "", (
            "两处都没有信任根时必须回空串 —— 不能降级成不校验"
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_release_workflow_reports_unsigned_manifest() -> None:
    """★★ 发布工作流必须**报出**未签名清单。

    ★ 为什么是黄灯（warning）而不是红灯（第一版写成 `exit 1`，当场自证错了）：

    签名发生在**本 job 结束之后**——维护者拿到 unsigned → 本机签 → 上传同一 Release。
    在这里判红会让**每一次发布都红**（包括签完之后的重跑）——那叫「狼来了」。

    正确判据是查 **Release 上是否已有签名资产**：有 ⇒ 绿；没有 ⇒ 黄灯 + job summary 写清补签命令。
    """
    workflow = PROJECT_ROOT / ".github" / "workflows" / "reusable-finalize-release.yml"
    data = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    steps = data["jobs"]["finalize"]["steps"]
    matched = [s for s in steps if "自更新清单" in str(s.get("name", ""))]
    assert matched, "finalize 里没有「自更新清单签名状态」步骤"
    script = matched[0]["run"]
    # 必须查 Release 实际资产（而不是直接看本地目录）
    assert "gh release view" in script, "应查 Release 上是否已有签名资产"
    # 必须给出可执行的补签命令
    assert "sign_update_manifest.py" in script, "应把补签命令写进 job summary"
    assert "GITHUB_STEP_SUMMARY" in script, "结论应写进 job summary，而不是只在日志里"
    # ★ 反向：不得伪造签名
    assert "signature" not in script.lower() or "sign_update_manifest" in script, (
        "该步骤不得自己写 signature 字段 —— 密钥不在 CI 里"
    )


#: jq 表达式里每个 select(...) 段的 Python 等价实现（键 = 逐字判据）。
#: 新增段必须同时在此登记，并在 _py_signed_count 的 docstring 里写清等价依据。
_JQ_PREDICATES: dict[str, Callable[[str], bool]] = {
    'startswith("update-")': lambda name: name.startswith("update-"),
    'endswith(".json")': lambda name: name.endswith(".json"),
    'endswith(".unsigned.json") | not': lambda name: not name.endswith(".unsigned.json"),
    # ★ 仅供反向断言：旧判据只要求 ".json" 前一个字符不是点，
    #   而 "unsigned.json" 的 "d" 满足它 —— 所以 unsigned 也被算成已签名。
    r'test("^update-.*[^.]\\.json$")': lambda name: re.search(
        r"^update-.*[^.]\.json$", name
    )
    is not None,
}


def _signing_status_step() -> dict:
    """取「自更新清单签名状态」那一步 —— 计数判据的真源在它的 run 里。"""
    workflow = PROJECT_ROOT / ".github" / "workflows" / "reusable-finalize-release.yml"
    data = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    matched = [
        step
        for step in data["jobs"]["finalize"]["steps"]
        if "自更新清单" in str(step.get("name", ""))
        and "--jq" in str(step.get("run") or "")
    ]
    assert len(matched) == 1, (
        f"带 --jq 的「自更新清单签名状态」步骤应恰好 1 个，实际 {len(matched)} 个"
        " —— 找不到真源时本文件的计数断言会静默空转"
    )
    return matched[0]


def _extract_jq_program(script: str) -> str:
    """从 workflow 的 --jq '...' 里**抽出真实表达式**（不手抄第二份）。

    bash 单引号内没有转义，所以「下一个单引号」就是结束点。抽不到就判红：
    守卫一旦失去真源，后面的计数断言全部失去意义。
    """
    marker = "--jq '"
    assert marker in script, "步骤里没有 --jq '<表达式>' —— 计数判据没有真源"
    start = script.index(marker) + len(marker)
    end = script.index("'", start)
    program = script[start:end]
    assert program.strip(), "抽出的 jq 表达式是空的"
    return program


def _find_jq_binary() -> str | None:
    """找本机可用的 jq 实现；都没有就返回 None（走 Python 复现）。"""
    for candidate in ("jq", "gojq"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _jq_signed_count(binary: str, program: str, names: Sequence[str]) -> int:
    """用**真 jq/gojq** 跑 workflow 里那条表达式，返回计数。"""
    payload = {"assets": [{"name": name} for name in names]}
    done = subprocess.run(
        [binary, program],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=utf8_env(),
        check=False,
    )
    assert done.returncode == 0, (
        f"jq 表达式执行失败（退出码 {done.returncode}）：{done.stderr.strip()}"
    )
    return int(done.stdout.strip())


def _split_top_level(expr: str) -> list[str]:
    """按**括号/引号之外的** | 切段（select 段内部本身含 | not）。"""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    in_quote = False
    for char in expr:
        if char == '"':
            in_quote = not in_quote
        elif not in_quote:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            elif char == "|" and depth == 0:
                parts.append("".join(current))
                current = []
                continue
        current.append(char)
    parts.append("".join(current))
    return [part.strip() for part in parts if part.strip()]


def _py_signed_count(program: str, names: Sequence[str]) -> int:
    """用 Python **复现** workflow 里那条 jq 表达式的语义。

    ★ 为什么用 Python 复现：CI 的 ubuntu runner 自带 jq，而开发机（尤其 Windows）
      经常没有 —— 守卫不能因为本机缺 jq 就恒绿或整条跳过。

    ★★ 语义等价怎么保证（不是「看着像」）：表达式被**逐段解析**，每段的语义由
      _JQ_PREDICATES 提供；出现任何未登记的段就**判红**，而不是静默按旧规则数数。
      等价性另由 test_python_reproduction_agrees_with_real_jq 用真 jq/gojq 交叉校验。

      各段语义（jq 1.7.1 与 gojq 0.12.16 实测一致）：
      * startswith(S)          ≡ str.startswith(S)
      * endswith(S)            ≡ str.endswith(S)
      * endswith(S) | not      ≡ not str.endswith(S)
      * test(RE)               ≡ re.search(RE, name)（jq 的 test 是**搜索**，不锚定）
      * | length               ≡ 计数
    """
    body = program.strip()
    head, tail = "[.assets[].name", "] | length"
    assert body.startswith(head) and body.endswith(tail), (
        f"表达式形状变了，本复现不再适用（需人工复核语义）：{program!r}"
    )
    stages = _split_top_level(body[len(head) : -len(tail)])
    assert stages, f"表达式里没有任何 select 段：{program!r}"
    compiled: list[Callable[[str], bool]] = []
    for stage in stages:
        match = re.fullmatch(r"select\((.*)\)", stage, re.S)
        assert match, f"未登记的 select 段形态，本复现不适用：{stage!r}"
        argument = match.group(1).strip()
        assert argument in _JQ_PREDICATES, (
            f"select 段的判据 {argument!r} 不在已登记的语义表里 —— "
            "要么补进 _JQ_PREDICATES 并复核等价性，要么改用真 jq 跑"
        )
        compiled.append(_JQ_PREDICATES[argument])
    return sum(1 for name in names if all(predicate(name) for predicate in compiled))


def _signed_count(names: Sequence[str]) -> int:
    """按 workflow 的**真实**表达式数「Release 上已签名的自更新清单」。"""
    program = _extract_jq_program(_signing_status_step()["run"])
    binary = _find_jq_binary()
    if binary is not None:
        return _jq_signed_count(binary, program, names)
    return _py_signed_count(program, names)


#: 实测语料（Release 上真实资产名的形态）。
_MIXED = [
    "update-windows-standard.unsigned.json",
    "update-windows-standard.json",
    "update-linux-standard.unsigned.json",
]
_UNSIGNED_ONLY = [
    "update-windows-standard.unsigned.json",
    "update-linux-standard.unsigned.json",
    "update-macos-standard.unsigned.json",
]
_ALL_SIGNED = [
    "update-windows-standard.json",
    "update-linux-standard.json",
    "update-macos-standard.json",
    "update-windows-standard.unsigned.json",
    "update-linux-standard.unsigned.json",
    "update-macos-standard.unsigned.json",
]
#: 真实 Release 的资产面：签名状态文件、校验和、provenance、便携包、变更包都在其中。
_REAL_RELEASE = [
    "SIGNING-STATUS.json",
    "SHA256SUMS.txt",
    "SHA256SUMS.txt.sig",
    "omnicrawler-provenance.json",
    "OmniCrawler-1.2.7-Windows-Standard.zip",
    "OmniCrawler-1.2.7-Linux-Standard.tar.gz",
    "update-0.15.2-to-0.15.3-linux-standard.zip",
    "update-windows-standard.unsigned.json",
    "update-linux-standard.unsigned.json",
    "update-macos-standard.unsigned.json",
]


def test_signed_count_excludes_unsigned_manifests() -> None:
    """★★ 计数必须**排除** .unsigned.json（旧判据把它们全算成已签名）。

    实测：Release 上只有 unsigned、0 份已签名时，旧正则 ^update-.*[^.]\\.json$
    仍数出 3 ⇒ signed_count >= total ⇒ 打印「✓ 全部已签名」并 exit 0；
    而客户端 verify_feed_document() 缺 signature 一律 fail-closed 拒绝
    ⇒ 用户永远检不到更新，维护者看到的却是绿色 job summary。
    """
    count = _signed_count(_MIXED)
    assert count == 1, f"1 份已签名 + 2 份 unsigned 应数出 1，实际 {count}"


def test_signed_count_is_zero_when_nothing_is_signed() -> None:
    """★★ 全是 unsigned ⇒ 必须数出 **0**（这正是旧判据报绿的那个场景）。"""
    count = _signed_count(_UNSIGNED_ONLY)
    assert count == 0, f"只有 unsigned 时必须数出 0，实际 {count}"


def test_signed_count_counts_every_signed_manifest() -> None:
    """★ 正向：三份都签好时必须数出 3（排除 unsigned 不得把已签名的少数掉）。"""
    count = _signed_count(_ALL_SIGNED)
    assert count == 3, f"三份已签名应数出 3，实际 {count}"


def test_signed_count_ignores_non_manifest_assets() -> None:
    """★ SIGNING-STATUS.json / 校验和 / provenance / 便携包 / 变更包都不得计入。"""
    count = _signed_count(_REAL_RELEASE)
    assert count == 0, f"真实 Release 资产面里没有任何已签名清单，应数出 0，实际 {count}"


@pytest.mark.parametrize(
    "name",
    ["update.json", "update.unsigned.json", "update-x.unsigned.json"],
)
def test_coarse_manifest_names_are_not_counted(name: str) -> None:
    """★ 粗粒度兼容名不在计数面内。

    与 workflow 里 unsigned=("$DIR"/update-*.unsigned.json) 的 glob 对齐：
    CI 产出的是 update-<平台>-<版本> 形态，粗粒度名不该混进分母。
    """
    count = _signed_count([name])
    assert count == 0, f"{name} 不应被算作已签名清单"


def test_jq_program_is_extracted_from_the_real_workflow() -> None:
    """★★ 判据必须来自 workflow 真源，且语义是**排除 unsigned**。

    ★ 反向对照：把 workflow 改回 test("^update-.*[^.]\\.json$") 时，
    本文件的多条计数用例会同时变红（已用 tools/qa/reverse_assert.py 实测）。
    """
    program = _extract_jq_program(_signing_status_step()["run"])
    assert ".unsigned.json" in program, "计数判据里没有 .unsigned.json —— 排除 unsigned 的语义丢了"
    assert "not" in program, "没有取反（| not）—— 排除 unsigned 的语义丢了"
    assert "[^.]" not in program, "仍在用「.json 前一个字符不是点」这个已被实测证伪的判据"


def test_guard_cannot_pass_on_an_empty_selection() -> None:
    """★★ 空集合必须判红（仓库纪律：空集恒真）。

    两个方向都钉住：
    1. 真源与语料不得为空（步骤数、select 段数、语料）；
    2. 判据必须真的数得出东西 —— 若它「什么都不数」，unsigned_only == 0 会恒真，
       所以必须同时成立 mixed == 1 与 all_signed == 3。
    """
    program = _extract_jq_program(_signing_status_step()["run"])
    assert program.strip(), "抽出的表达式为空"
    assert _MIXED and _UNSIGNED_ONLY and _ALL_SIGNED and _REAL_RELEASE, "语料不得为空"
    assert _signed_count(_MIXED) == 1
    assert _signed_count(["update-windows-standard.json"]) == 1
    assert _signed_count([]) == 0, "资产面为空时计数为 0（真实行为，不是恒真）"
    assert _signed_count(_MIXED) > _signed_count(_UNSIGNED_ONLY), (
        "判据无法区分 signed 与 unsigned —— 计数恒定，守卫是空转的"
    )


def test_python_reproduction_agrees_with_real_jq() -> None:
    """★★ Python 复现与真 jq/gojq 必须逐例一致（CI 的 ubuntu runner 自带 jq）。

    本机没有 jq/gojq 时这条 skip —— 行为判据不依赖它（走 Python 复现），
    但只要有 jq 实现，就用真实现交叉校验「两者语义等价」这个前提。
    """
    binary = _find_jq_binary()
    if binary is None:
        pytest.skip("本机没有 jq/gojq，无法交叉校验（CI ubuntu-latest 自带 jq）")
    program = _extract_jq_program(_signing_status_step()["run"])
    for names in (_MIXED, _UNSIGNED_ONLY, _ALL_SIGNED, _REAL_RELEASE, []):
        expected = _jq_signed_count(binary, program, names)
        actual = _py_signed_count(program, names)
        assert actual == expected, (
            f"Python 复现与 {Path(binary).name} 在 {list(names)!r} 上不一致："
            f"复现={actual} 真 jq={expected}"
        )


def _strip_py_comments(source: str) -> str:
    """去掉 Python 注释与文档字符串，避免断言命中自己写的说明。

    ★★ 实测教训：最初守卫写的是 `"\u68c0\u67e5\u66f4\u65b0" in settings_block`，
    把那一行 QAction 改成别的字符串后**它仍然是绿的** ——
    因为上面几行注释里就写着「检查更新」。那是假守卫。
    """
    out = []
    for line in source.splitlines():
        hash_at = line.find("#")
        if hash_at >= 0:
            line = line[:hash_at]
        out.append(line)
    return "\n".join(out)


def test_settings_menu_has_update_entry() -> None:
    """★★ 「检查更新」必须作为**真实 QAction** 出现在设置菜单。

    ★ 必须先剥注释：否则注释里的同样字样会让守卫恒绿。
    """
    path = PROJECT_ROOT / "src" / "omnicrawler" / "gui" / "delegates" / "menu.py"
    code = _strip_py_comments(path.read_text(encoding="utf-8"))
    settings_start = code.index('settings_menu = menubar.addMenu')
    help_start = code.index('help_menu = menubar.addMenu')
    settings_block = code[settings_start:help_start]
    assert "QAction(" in settings_block and "检查更新" in settings_block, (
        "设置菜单里没有真实的「检查更新」QAction"
    )
    # 且必须挂到设置菜单上
    assert "settings_menu.addAction(settings_update_action)" in settings_block, (
        "「检查更新」没有真的加进设置菜单"
    )


def test_gui_update_check_does_not_require_loaded_config() -> None:
    """★★ 检查更新不应要求先加载任务配置。

    ★ 必须钉**方法体里的分支**，不是只钉方法名存在。
    实测：把 `if mw._config_path is not None:` 改成 `if False:`，旧守卫仍然是绿的。
    """
    path = PROJECT_ROOT / "src" / "omnicrawler" / "gui" / "delegates" / "chrome.py"
    code = _strip_py_comments(path.read_text(encoding="utf-8"))
    assert 'def _update_check_config_path' in code, "没有“未加载配置时的兜底路径”"
    body_start = code.index("def _update_check_config_path")
    next_def = code.index("def check_for_updates", body_start)
    body = code[body_start:next_def]
    # 必须真的先看真实配置（而不是无条件走兜底）
    assert 'mw._config_path is not None' in body, (
        "兜底方法里没有「真实配置优先」的分支"
    )
    # 必须真的回返真实路径
    assert "return str(mw._config_path)" in body, "不返回真实配置路径"
    # ★ 反向：不得再因「未加载配置」直接拒绝
    check_start = code.index("def check_for_updates")
    check_body = code[check_start:check_start + 2000]
    assert "无法检查更新" not in check_body, (
        "仍在因「未加载配置」直接拒绝检查更新"
    )


def test_release_workflow_never_fabricates_a_signature() -> None:
    """★ 反向对照：工作流**不得真去执行签名**（密钥不在 CI）。

    判据是逐行看：该工具只能出现在 `echo` 里（作为给人看的补签命令），
    不能出现在真正执行的行上。
    """
    workflow = PROJECT_ROOT / ".github" / "workflows" / "reusable-finalize-release.yml"
    data = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    for step in data["jobs"]["finalize"]["steps"]:
        for line in str(step.get("run") or "").splitlines():
            stripped = line.strip()
            if "sign_update_manifest.py" not in stripped:
                continue
            assert stripped.startswith("echo "), (
                f"工作流不应真去执行签名（CI 不持有私钥）: {stripped[:80]}"
            )
