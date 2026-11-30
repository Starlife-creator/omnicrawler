"""发布集收敛与合并校验清单（2026-11-28）。

## 缺陷

v1.2.0 的 Release 挂了 **20 个资产**，其中 9 个是同一件事的分平台残片：

| 资产 | 份数 | 对用户的意义 |
|---|---|---|
| `SHA256SUMS-<platform>.txt` | 3 | 用户只需要「我下载的这个包对不对」，不需要分平台三份 |
| `artifact-size-report-<platform>.json` | 3 | **CI 证据**，不是交付物 |
| `portable-smoke-<platform>.json` | 3 | **CI 证据**，不是交付物 |

## 修法

finalize 阶段**先把 CI 证据移出发布集**（仍留在 Actions artifacts），
再生成**一份**覆盖全部待发布资产的 `SHA256SUMS.txt`。

## 为什么顺序不能反

必须在**生成 provenance 之前**收敛 —— 否则 provenance 会把已经不发布的文件
也记进清单，等于「证明了一个没发出去的东西」。
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[3]
FINALIZE = PROJECT_ROOT / ".github" / "workflows" / "reusable-finalize-release.yml"


def _steps() -> list[dict]:
    data = yaml.safe_load(FINALIZE.read_text(encoding="utf-8"))
    return data["jobs"]["finalize"]["steps"]


def _step_by_name(fragment: str) -> dict:
    for step in _steps():
        if fragment in (step.get("name") or ""):
            return step
    raise AssertionError(f"finalize 里没有名字含「{fragment}」的步骤")


def _names() -> list[str]:
    return [step.get("name") or "" for step in _steps()]


def test_ci_only_sidecars_are_moved_out_of_the_release_set() -> None:
    """★ 核心判据：size-report / smoke manifest 必须被移出发布集。

    这两类文件在 v1.2.0 里各占 3 个资产，却只是 CI 证据 ——
    用户下载页面被它们占满，真正该看的包要往下翻。
    """
    script = _step_by_name("收敛发布集")["run"]
    assert "artifact-size-report-*.json" in script, "size-report 没被移出发布集"
    assert "portable-smoke-*.json" in script, "smoke manifest 没被移出发布集"
    assert "mv " in script, "只是列出来不算移出，必须真的 mv 走"


def test_merged_checksums_replace_per_platform_ones() -> None:
    """★ 三份 `SHA256SUMS-<platform>.txt` 必须移出，并合并成一份 `SHA256SUMS.txt`。"""
    prune = _step_by_name("收敛发布集")["run"]
    assert "SHA256SUMS-*.txt" in prune, "分平台校验和没有被移出"

    merged = _step_by_name("生成合并校验清单")["run"]
    assert "--output SHA256SUMS.txt" in merged, "合并后的清单没有生成"


def test_checksum_ordering_around_provenance() -> None:
    """★ 顺序判据（两个方向都要）：

    ① 收敛必须在 provenance **之前** —— 否则 provenance 会把已不发布的文件
       也记进清单，「证明了一个没发出去的东西」；
    ② 合并清单必须在 provenance **之后** —— 否则清单覆盖不到 provenance，
       证明链缺一环，而且是静默的。
    """
    names = _names()
    prune = next(i for i, n in enumerate(names) if "收敛发布集" in n)
    provenance = next(i for i, n in enumerate(names) if "生成 provenance" in n)
    merged = next(i for i, n in enumerate(names) if "生成合并校验清单" in n)
    assert prune < provenance, f"收敛（{prune}）必须在 provenance（{provenance}）之前"
    assert provenance < merged, f"合并清单（{merged}）必须在 provenance（{provenance}）之后"


def test_prune_happens_before_checksums_are_signed() -> None:
    """★ 签名必须在合并之后：签的必须是**最终发布的那份**清单。"""
    names = _names()
    prune = next(i for i, n in enumerate(names) if "收敛发布集" in n)
    signing = next(i for i, n in enumerate(names) if "GPG 签名" in n)
    assert prune < signing


def test_gpg_signing_glob_covers_the_merged_name() -> None:
    """★ 签名 glob 必须能命中合并后的 `SHA256SUMS.txt`。

    修前写的是 `SHA256SUMS-*.txt`（带横杠）—— 合并成 `SHA256SUMS.txt` 之后
    这个 glob **一个都匹配不到**，于是 GPG「配了却没生效」，
    而状态会如实登记成 signed=false（不算撒谎，但等于白配）。
    """
    script = _step_by_name("GPG 签名")["run"]
    globs = re.findall(r"\$ARTIFACTS\"/SHA256SUMS[^\s\"]*", script)
    assert globs, "签名步骤里找不到 SHA256SUMS glob"
    for glob in globs:
        assert "-*" not in glob, f"glob {glob} 匹配不到合并后的 SHA256SUMS.txt"


def test_sig_signed_is_defined_before_first_use() -> None:
    """★ `set -euo pipefail` 下引用未定义变量直接退出。

    修前 `SIG_SIGNED` 在「安全」小节**末尾**才求值，而小节开头就用它 ——
    发布说明根本生成不出来，整个发布中止在最后一步。
    """
    script = _step_by_name("组装发布说明")["run"]
    # ★ 必须先剥掉注释行：本步骤的注释里就写着 `if [ "$SIG_SIGNED" = "yes" ]`
    #   作为说明文字，按原文匹配会把它当成"一次使用"，判据直接失真。
    code_lines = [
        line for line in script.splitlines()
        if not line.strip().startswith("#")
    ]
    code = "\n".join(code_lines)
    definitions = [m.start() for m in re.finditer(r'^\s*SIG_SIGNED="', code, re.MULTILINE)]
    uses = [m.start() for m in re.finditer(r'if \[ "\$?\{?SIG_SIGNED\}?" = "yes" \]', code)]
    assert definitions, "SIG_SIGNED 没有定义"
    assert uses, "找不到对 SIG_SIGNED 的使用"
    assert min(definitions) < min(uses), "SIG_SIGNED 在定义之前就被使用了（set -u 会直接失败）"


def test_sig_signed_defines_exactly_once() -> None:
    """★ 只定义一次。重复赋值说明编辑时留下了死代码。"""
    script = _step_by_name("组装发布说明")["run"]
    definitions = re.findall(r'^\s*SIG_SIGNED="', script, re.MULTILINE)
    assert len(definitions) == 1, f"SIG_SIGNED 被赋值了 {len(definitions)} 次"


def test_release_body_no_longer_promises_per_platform_checksums() -> None:
    """★ 发布说明不能提已经不存在的 `SHA256SUMS-platform.txt`。"""
    script = _step_by_name("组装发布说明")["run"]
    # 注释里提到历史形态是允许的；只查真正会被 echo 出去的内容
    echoed = "\n".join(
        line for line in script.splitlines()
        if "echo " in line and not line.strip().startswith("#")
    )
    assert "SHA256SUMS-platform.txt" not in echoed, "发布说明仍在承诺分平台校验和"
    assert "SHA256SUMS.txt" in echoed, "发布说明没有提到合并后的清单"


def test_skipped_manifests_never_enter_the_checksum_manifest(tmp_path: Path) -> None:
    """★ `SKIPPED-<platform>.txt` 是记账，不是可下载资产。

    它在 finalize 阶段**留在**发布目录（后面「组装发布说明」与「缺席汇总告警」
    两步都要读它），所以生成合并清单时必须主动排除 —— 否则用户会照着哈希一个
    自己根本下不到的文件。
    """
    import subprocess
    import sys

    from tools.child_env import utf8_env

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    for name in (
        "OmniCrawler-9.9.9-Windows-Portable-Standard.zip",
        "OmniCrawler-9.9.9-Linux-Portable-Standard.tar.xz",
        "OmniCrawler-9.9.9-macOS-Portable-Standard.dmg",
        "omnicrawler-sbom-linux.cdx.json",
    ):
        (artifacts / name).write_bytes(b"x")
    (artifacts / "SKIPPED-linux.txt").write_text("Full 超限\n", encoding="utf-8")

    script = PROJECT_ROOT / "tools" / "releasing" / "generate_checksums.py"
    result = subprocess.run(
        [sys.executable, str(script), str(artifacts), "--output", "SHA256SUMS.txt"],
        capture_output=True, text=True, encoding="utf-8", env=utf8_env(),
    )
    assert result.returncode == 0, result.stderr
    manifest = (artifacts / "SHA256SUMS.txt").read_text(encoding="utf-8")
    assert "SKIPPED" not in manifest, "校验清单误收了 SKIPPED 记账文件"
    assert "Linux-Portable-Standard.tar.xz" in manifest, "清单漏了真实产物"

def test_public_key_is_committed_and_documented() -> None:
    """★ 公钥必须入库，且指纹必须出现在签名文档里。

    只把私钥配进 CI 而公钥不入库，用户拿到 `.sig` 也无法验证 ——
    「有签名但你验不了」和「没签名」对用户是一样的。
    """
    key = PROJECT_ROOT / "keys" / "release-signing.pub.asc"
    assert key.is_file(), "keys/release-signing.pub.asc 不存在 —— 用户无法验证 .sig"
    text = key.read_text(encoding="utf-8")
    assert "BEGIN PGP PUBLIC KEY BLOCK" in text
    assert "BEGIN PGP PRIVATE KEY" not in text, "私钥绝不能入库"

    doc = (PROJECT_ROOT / "docs" / "SIGNING.md").read_text(encoding="utf-8")
    # 指纹必须逐字出现在文档里，否则用户没有可比对的锚点
    fingerprint = "601E 4918 0F6C F626 5EFC  D4BD 7E22 F722 7C4D 9995"
    assert fingerprint in doc, "文档里没有可核对的公钥指纹"
    assert "SHA256SUMS.txt.sig" in doc, "文档没有说明签名文件叫什么"


def test_signing_doc_states_windows_is_unsigned() -> None:
    """★ 未签名必须**写明**，不能靠用户自己撞上 SmartScreen 才发现。"""
    doc = (PROJECT_ROOT / "docs" / "SIGNING.md").read_text(encoding="utf-8")
    assert "未签名" in doc, "文档没有说明 Windows 未签名"
    assert "SmartScreen" in doc, "没有提示用户会遇到什么"


def test_signing_doc_does_not_promise_paid_signing() -> None:
    """★ 文档不得声称已做 Authenticode / Developer ID（当前确实没做）。"""
    doc = (PROJECT_ROOT / "docs" / "SIGNING.md").read_text(encoding="utf-8")
    for claim in ("已做 Authenticode 签名", "已完成 Apple 公证", "已完成 Developer ID 签名"):
        assert claim not in doc, f"文档声称了未做的签名：{claim}"

def test_signing_status_is_written_before_merged_manifest() -> None:
    """★ `SIGNING-STATUS.json` 必须在生成合并清单**之前**写好。

    清单自称「覆盖**全部**发布资产」。SIGNING-STATUS.json 本身就是发布资产 ——
    它在清单之后才生成的话，就不在覆盖范围内。

    实测 v1.2.1 就是这个缺陷：13 个资产里 3 个不在清单中
    （SIGNING-STATUS.json、清单自身、清单的 .sig）。
    后两个不与自身互相引用是合理的；第一个不是。
    """
    names = _names()
    status = next(i for i, n in enumerate(names) if "登记签名状态" in n)
    merged = next(i for i, n in enumerate(names) if "生成合并校验清单" in n)
    assert status < merged, (
        f"签名状态（第 {status} 步）必须在合并清单（第 {merged} 步）之前 —— "
        "否则 SIGNING-STATUS.json 不在清单覆盖范围内"
    )


def test_gpg_signing_runs_after_merged_manifest() -> None:
    """★ 签名必须在清单生成**之后**：签的必须是最终发布的那份。"""
    names = _names()
    merged = next(i for i, n in enumerate(names) if "生成合并校验清单" in n)
    sign = next(i for i, n in enumerate(names) if "GPG 签名" in n)
    assert merged < sign, f"签名（第 {sign} 步）必须在清单（第 {merged} 步）之后"

def test_signing_step_hard_fails_when_glob_matches_nothing() -> None:
    """★ 配了 secret 却没产出任何 `.sig` 必须**硬失败**。

    bash 的 `for f in glob; do ... done` 在 glob **零匹配**时循环体一次都不执行，
    且整个脚本照样 `exit 0`（实测确认）。于是「secret 配了」+「一个 .sig 都没有」
    会让 step 显示成功，而状态登记只读 secret 是否存在 ⟹ `signed: true`。

    那正是最坏的一种：**发布了声称已签名、实际没签的清单**。
    现在加了按产出断言（`produced` 计数 + `.sig` 非空 + `gpg --verify`）。
    """
    script = _step_by_name("GPG 签名")["run"]
    assert "produced=0" in script, "没有产出计数器，无法发现零产出"
    assert '[ "$produced" -eq 0 ]' in script, "零产出没有判红"
    assert "gpg --batch --verify" in script, "产出了 .sig 但没有验证它能通过"
    assert '[ ! -s "$checksum.sig" ]' in script, "没有检查 .sig 是否为空文件"


def test_zero_produced_branch_actually_exits_nonzero(tmp_path: Path) -> None:
    """★ 反向验证那段 bash 逻辑：零产出分支必须真的 `exit 1`。

    只断言脚本里有 `exit 1` 这几个字符是不够的 —— 得证明它在**该走的时候真的走**。
    """
    import subprocess

    from tools.child_env import utf8_env

    bash = _find_bash()
    if bash is None:
        import pytest

        pytest.skip("本机没有可用的 bash")

    cases = [
        # (场景, 期望退出码)
        ("empty", 1),      # 配了 secret，目录里没有任何 SHA256SUMS*.txt
        ("nosig", 1),      # 有清单，但没有 .sig
    ]
    for scenario, expected in cases:
        workdir = tmp_path / scenario
        workdir.mkdir()
        if scenario == "nosig":
            (workdir / "SHA256SUMS.txt").write_text("deadbeef  x\n", encoding="utf-8")

        script = tmp_path / f"{scenario}.sh"
        script.write_text(
            "set -euo pipefail\n"
            f'ARTIFACTS="{workdir.as_posix()}"\n'
            "produced=0\n"
            'for checksum in "$ARTIFACTS"/SHA256SUMS*.txt; do\n'
            '  [ -e "$checksum" ] || continue\n'
            '  if [ ! -s "$checksum.sig" ]; then exit 1; fi\n'
            "  produced=$((produced + 1))\n"
            "done\n"
            'if [ "$produced" -eq 0 ]; then exit 1; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [bash, str(script)], capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=utf8_env(),
        )
        assert result.returncode == expected, (
            f"{scenario} 场景退出码 {result.returncode}（期望 {expected}）：{result.stdout}"
        )


def _find_bash() -> str | None:
    """找一个**真能执行**的 bash（Windows 上 Git for Windows 自带）。

    ★ 2026-11-30：原实现只判断**路径存在**，于是受限沙箱里 `bash.exe` 在、
    但一跑就崩（`couldn't create signal pipe, Win32 error 5`，退出码
    3221225794）—— 测试以 `AssertionError: empty 场景退出码 3221225794`
    报红，看起来像「那段发布脚本的零产出分支坏了」，实际是**环境禁止命名管道**。

    判据必须是「真的跑起来」：跑一次 `true`，退出码 0 才算可用。
    这与 `tests/unit/env_markers.bash_usable()` 同一条纪律（WSL 入口永远存在）。
    """
    import shutil
    import subprocess

    from tools.child_env import utf8_env

    def usable(candidate: str) -> bool:
        try:
            done = subprocess.run(
                [candidate, "-c", "exit 0"],
                capture_output=True,
                timeout=30,
                env=utf8_env(),
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return done.returncode == 0

    candidates = [
        r"E:\tool\biancheng\Git\bin\bash.exe",
        r"C:\Program Files\Git\bin\bash.exe",
        "/bin/bash",
        "/usr/bin/bash",
    ]
    found = shutil.which("bash")
    # WSL 的 C:\Windows\System32\bash.exe 在无发行版时不可用，不采用
    if found and "System32" not in found:
        candidates.append(found)
    for candidate in candidates:
        if Path(candidate).is_file() and usable(candidate):
            return candidate
    return None

def test_private_key_file_is_cleaned_up_on_every_exit_path() -> None:
    """★ 私钥落盘后必须保证**任何退出路径**都清理。

    `set -euo pipefail` 下，import 失败会直接退出 —— 末尾那句 `rm -f`
    根本执行不到，私钥文件就留在 runner 磁盘上。

    虽然 CI runner 是一次性的，但「失败时留痕」恰恰是最不该发生的时候。
    用 `trap ... EXIT` 而不是依赖顺序执行。
    """
    script = _step_by_name("GPG 签名")["run"]
    assert "gpg-import.key" in script, "这一步不再落盘私钥，判据需要更新"
    assert "trap" in script and "EXIT" in script, (
        "没有 trap EXIT —— 提前失败时私钥文件不会被清理"
    )


def test_secret_is_never_echoed_to_stdout() -> None:
    """★ 绝不能把 secret 的值回显到日志。

    GitHub 会尽力遮蔽已知 secret，但那是**兜底**，不是许可。
    回显一次就多一次泄露机会（日志被下载、被第三方 action 读到）。
    """
    import re as _re

    for step in _steps():
        script = step.get("run") or ""
        for line in script.splitlines():
            stripped = line.strip()
            if not stripped.startswith(("echo ", "printf ")):
                continue
            # 允许「未配置…」这类只说存在性的提示
            if "未配置" in stripped:
                continue
            # ★ 判据要区分「送到 stdout」与「送到程序」。
            #   下面两种都是**正确的**用法，把它们的算作泄露会让判据失真：
            #   - `printf '%s' "$GPG_PRIVATE_KEY" > gpg-import.key`（落成文件给 gpg 读）；
            #   - `printf '%s\n' "$GPG_PASSPHRASE" | gpg --passphrase-fd 0`（经管道给 gpg）。
            #   只有既没重定向、也没把输出交给 gpg 的，才是真的回显到日志。
            consumed = (
                _re.search(r">\s*[^&\s]", stripped) is not None
                or "| gpg" in stripped
            )
            if consumed:
                continue
            assert not _re.search(r"\$\{?GPG_(PRIVATE_KEY|PASSPHRASE)\}?(?!:)", stripped), (
                f"步骤 {step.get('name')!r} 疑似把 secret 值回显到日志：{stripped}"
            )
