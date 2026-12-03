"""计划输出的两条路径（stdout / `--output`）都不得带凭据；
且扫描器必须认得自己的脱敏占位符。

## 为什么

用带凭据的种子 URL 跑 `plan --json`：

    seeds: ["https://alice:tok_PLAN888@127.0.0.1:1/x"]

实测 stdout 里 **3 处明文**：

    .ir.source.seeds[0]
    .ir.extensions.config_passthrough.source.seeds[0]
    .config.source.seeds[0]

而同一个文件在 `--output` 时已经会先脱敏再扫描、命中就拒绝写入。
**stdout 路径漏在了那一步前面** —— 两条路径应该同一个安全级别。

## 三层原因（每一层都需要单独修）

1. **stdout 没脱敏**：`service.compile()` 的结果直接返回 ⇒ 加 `redact_plan_output()`；
2. **只按 key 名脱敏不够**：`seeds` 不是敏感 key，种子 URL 里的密码照样漏 ⇒
   字符串也过 `redact_url()`（两层都要）；
3. **扫描器不认自己的占位符**：`<redacted>` 被 `_PROXY_CREDENTIAL_PATTERN` 当成密码 ⇒
   `plan --output` **永远拒绝写入**（脱敏得越干净、越写不出去）。

第 3 层最险：它让「正确的修法」变成「路径不可用」，
而错误信息只说「含明文凭据」。

## 守卫

- 带凭据的种子 ⇒ `plan --json` 的 stdout 不得含密码；
- 同一份 ⇒ `--output` 得**能写出去**，且文件里也不含密码；
- 扫描器对 `<redacted>` 不得判红，对真密码必须判红（**防止脱敏器被彻底弄失效**）；
- **反向对照**：不带凭据的 URL 原样保留。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from omnicrawler.security.security_audit import scan_config_text
from tools.child_env import utf8_env

_REPO = Path(__file__).resolve().parents[3]
_CRED = "tok_PLAN888"


def _config(tmp_path: Path) -> Path:
    cfg = tmp_path / "t.yaml"
    cfg.write_text(
        "project: {name: t, workspace: work}\n"
        "source:\n"
        "  kind: static_html\n"
        f'  seeds: ["https://alice:{_CRED}@127.0.0.1:1/x"]\n'
        'http: {user_agent: "t@example.com", resolve_dns: false}\n',
        encoding="utf-8",
    )
    return cfg


def _run(tmp_path: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "omnicrawler", "plan", "--config", str(_config(tmp_path)), "--json", *extra],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, check=False, cwd=str(_REPO), env=utf8_env(),
    )


def test_scan_recognises_its_own_redaction_placeholder() -> None:
    """★ 最早一层守卫：扫描器必须与脱敏器对齐。"""
    redacted = 'source: {seeds: ["https://alice:<redacted>@h:1/x"]}'
    assert scan_config_text(redacted)["ok"] is True, "\u5df2脱敏的文本被判成明文凭据"
    # 反向：真密码必须仍然被抓。
    assert scan_config_text('source: {seeds: ["https://alice:realpw@h:1/x"]}')["ok"] is False


def test_plan_stdout_has_no_credential(tmp_path: Path) -> None:
    """★ `plan --json` 的 stdout 不得带种子 URL 里的密码。"""
    completed = _run(tmp_path)
    assert completed.returncode == 0, completed.stderr[-800:]
    assert _CRED not in completed.stdout, f"凭据进了 stdout：{completed.stdout[:400]}"
    # 但仍得能看出是哪个主机。
    assert "127.0.0.1" in completed.stdout


def test_plan_output_file_is_writable_and_clean(tmp_path: Path) -> None:
    """★ 反向保护：脱敏不能把 `--output` 变成永远拒绝写入。"""
    target = tmp_path / "plan.json"
    completed = _run(tmp_path, "--output", str(target))
    assert completed.returncode == 0, (
        f"--output 被拒绝了（脱敏后仍被判成明文凭据？）：{completed.stdout[:500]}"
    )
    assert target.is_file()
    text = target.read_text(encoding="utf-8")
    assert _CRED not in text
    assert json.loads(text)


_QUERY_CRED = "tok_PLAN_Q1"


def _query_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "q.yaml"
    cfg.write_text(
        "project: {name: t, workspace: work}\n"
        "source:\n"
        "  kind: static_html\n"
        f'  seeds: ["https://example.com/x?api_key={_QUERY_CRED}"]\n'
        'http: {user_agent: "t@example.com"}\n',
        encoding="utf-8",
    )
    return cfg


def test_plan_masks_query_parameter_credentials(tmp_path: Path) -> None:
    r"""★★ 查询参数里的凭据也必须遮 —— 上一层修法没盖住这一类。

    实测：用 `redact_url()` 时，

        seeds: ["https://example.com/x?api_key=tok_PLAN_Q1"]
          plan --json           -> 带明文
          plan --output <file>  -> 文件带明文

    两条路径都漏。原因：`redact_url` 只管 `user:pass@host`。
    """
    cfg = _query_config(tmp_path)
    stdout_run = subprocess.run(
        [sys.executable, "-m", "omnicrawler", "plan", "--config", str(cfg), "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, check=False, cwd=str(_REPO), env=utf8_env(),
    )
    assert _QUERY_CRED not in stdout_run.stdout, f"stdout 漏了查询参数凭据：{stdout_run.stdout[:400]}"

    out_file = tmp_path / "plan.json"
    # 不断言返回值：判据是**文件内容**，不是命令退码。
    subprocess.run(
        [sys.executable, "-m", "omnicrawler", "plan", "--config", str(cfg),
         "--output", str(out_file)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, check=False, cwd=str(_REPO), env=utf8_env(),
    )
    payload = out_file.read_text(encoding="utf-8") if out_file.is_file() else ""
    assert _QUERY_CRED not in payload, f"--output 漏了查询参数凭据：{payload[:400]}"


def test_harmless_query_parameters_survive_in_plan(tmp_path: Path) -> None:
    """★ 反向对照：无密钥的参数必须保留。"""
    cfg = tmp_path / "p.yaml"
    cfg.write_text(
        "project: {name: t, workspace: work}\n"
        "source: {kind: static_html, seeds: [\"https://example.com/x?page=2\"]}\n"
        'http: {user_agent: "t@example.com"}\n',
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, "-m", "omnicrawler", "plan", "--config", str(cfg), "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, check=False, cwd=str(_REPO), env=utf8_env(),
    )
    assert "page=2" in completed.stdout


def test_hyphenated_header_credentials_are_redacted(tmp_path: Path) -> None:
    r"""★★ 真实 HTTP 头名是**连字符**的（`x-api-key`），而敏感词表写的是下划线。

    实测：

        source.headers = {"x-api-key": "sk-PLAN-HDR-77"}
          plan --json -> source.headers["x-api-key"] = "sk-PLAN-HDR-77"   ← 原样

    原因：敏感词表里只有 `api_key` / `apikey`，做子串匹配命中不了 `x-api-key`。
    """
    config = tmp_path / "h.yaml"
    config.write_text(
        "project: {name: t, workspace: work}\n"
        "source:\n"
        "  kind: static_html\n"
        '  seeds: ["https://example.com/"]\n'
        '  headers: {"x-api-key": "sk-PLAN-HDR-77"}\n'
        'http: {user_agent: "t@example.com"}\n',
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, "-m", "omnicrawler", "plan", "--config", str(config), "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, check=False, cwd=str(_REPO), env=utf8_env(),
    )
    assert "sk-PLAN-HDR-77" not in completed.stdout, (
        f"连字符形式的凭据头没被遮：{completed.stdout[:400]}"
    )


def test_hyphenated_keys_are_redacted_in_unit_layer() -> None:
    """★ 单元层对照：`api-key` / `access-key` 这些真实头名必须都遮。"""
    from omnicrawler.pipeline_ops.plan_compiler import redact_plan_output

    for key in ("api-key", "x-api-key", "access-key", "client-secret"):
        out = redact_plan_output({key: "sk-secret-value"})
        assert out[key] == "<redacted>", f"{key} 没被遮：{out[key]}"


def test_plain_keys_stay_verbatim() -> None:
    """★ 反向对照：不敏感的键不能被一刀切。"""
    from omnicrawler.pipeline_ops.plan_compiler import redact_plan_output

    out = redact_plan_output({"seeds": ["https://example.com/"], "max_pages": 10})
    assert out["seeds"] == ["https://example.com/"]
    assert out["max_pages"] == 10
