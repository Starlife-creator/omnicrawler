"""S2.5.22：doctor 探测走 EgressBroker（策略约束，不探测私有目标）。"""

from __future__ import annotations

from pathlib import Path

from omnicrawler.core.config import load_config
from omnicrawler.services.doctor import _probe_models


def _config(tmp_path: Path, *, base_url: str) -> Path:
    path = tmp_path / "task.yaml"
    path.write_text(
        "project: {name: doctor, workspace: work}\n"
        f"source: {{kind: static_html, seeds: [https://example.org/]}}\n"
        f"ai: {{providers: {{default: {{base_url: {base_url!r}}}}}}}\n",
        encoding="utf-8",
    )
    return path


def test_probe_without_config_still_validates_url() -> None:
    result = _probe_models("not-a-url", "", "model")
    assert result["ok"] is False
    assert "base_url 无效" in result["detail"]


def test_probe_valid_url_without_config_refuses_fail_closed(monkeypatch) -> None:
    """P0 fail-closed（优化方案 §14.2）：合法 URL 但缺 config 时不得退回默认 opener 直连。"""
    import urllib.request

    def _boom(*_a, **_k):  # 任何直连构造都视为回归
        raise AssertionError("config=None 时不得构造默认 opener")

    monkeypatch.setattr(urllib.request, "build_opener", _boom)
    result = _probe_models("https://llm.example.invalid/v1", "key", "model")
    assert result["ok"] is False
    assert "fail-closed" in result["detail"]


def test_probe_private_target_rejected_by_policy(tmp_path: Path) -> None:
    config = load_config(_config(tmp_path, base_url="http://127.0.0.1:9999"))
    result = _probe_models("http://127.0.0.1:9999/v1", "key", "model", config=config)
    assert result["ok"] is False
    # 策略拦截（私有地址）而不是网络直连失败
    assert "探活失败" in result["detail"]


def test_probe_public_target_failure_is_graceful(tmp_path: Path, monkeypatch) -> None:
    import urllib.error

    from omnicrawler.fetching.http_client import build_safe_opener

    def _fake_opener(*_a, **_k):
        class _Opener:
            def open(self, *_a, **_k):
                raise urllib.error.URLError("mock network failure")

        return _Opener()

    # 用假 opener 替代真实 HTTP 探测，避免单元测试依赖 DNS/网络
    monkeypatch.setattr(build_safe_opener.__module__ + ".build_safe_opener", _fake_opener)
    config = load_config(_config(tmp_path, base_url="https://llm.example.invalid"))
    result = _probe_models("https://llm.example.invalid/v1", "key", "model", config=config)
    assert result["ok"] is False
    assert result["detail"]

def test_ai_health_excludes_credentials_from_shareable_output(monkeypatch):
    import json

    from omnicrawler.core import ai_env
    from omnicrawler.services.doctor import ai_health

    monkeypatch.setattr(ai_env, "load_ai_env", lambda _root: {
        "OMNICRAWL_AI_PROVIDER": "openai",
        "OMNICRAWL_AI_MODEL": "example-model",
        "OMNICRAWL_AI_BASE_URL": "https://sample-user:fixture-pass@example.org/private-path?token=one-time#frag",
        "OMNICRAWL_AI_API_KEY": "new-key-fixture",
        "PDFX_LLM_API_KEY": "old-key-fixture",
    })
    report = ai_health(probe=False)
    wire = json.dumps(report, ensure_ascii=False)
    for value in ("fixture-pass", "private-path", "one-time", "new-key-fixture", "old-key-fixture"):
        assert value not in wire
    assert report["base_url"] == "https://example.org"
    assert report["api_key_set"]
    assert any("OMNICRAWL_AI_API_KEY" in line and "PDFX_LLM_API_KEY" in line for line in report["warnings"])
