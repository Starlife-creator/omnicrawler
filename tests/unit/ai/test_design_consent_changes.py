"""AI design rechecks explicit local consent before contacting an adapter."""

from __future__ import annotations

import json
import socket
from types import SimpleNamespace

import pytest

from omnicrawler.core.ai_env import (
    load_ai_privacy,
    require_ai_privacy,
    save_ai_config_sidecar,
)
from omnicrawler.core.errors import AIPrivacyBlockedError
from omnicrawler.services import ai_task_designer
from omnicrawler.services.ai_providers import AIResult, OpenAICompatibleProvider
from omnicrawler.services.natural_language_task import compile_with_ai

_REQUEST = "保存 https://fixture.invalid/doc 的标题"
_ALLOWED = {
    "known_requirements": {"url": "https://fixture.invalid/doc", "intent": "save_page"},
    "assumptions": [],
    "unresolved_questions": [],
    "explanations": [],
    "risks": [],
    "recommended_actions": [],
    "config_patch": {},
}


class _InMemoryAdapter(OpenAICompatibleProvider):
    def __init__(self, workspace):
        # Use the real provider's privacy gate, not its transport, endpoint or constructor.
        self.app_config = SimpleNamespace(workspace=workspace)
        self.calls = 0

    def generate(self, *_args, **_kwargs):
        self.calls += 1
        return AIResult(json.dumps(_ALLOWED), "synthetic", "in-memory", {}, {})


def test_design_consent_reloaded_after_edit_before_adapter(tmp_path, monkeypatch):
    def disallow_network(*_args, **_kwargs):
        pytest.fail("Consent test must not contact any network destination")

    for owner, name in (
        (socket.socket, "connect"), (socket.socket, "connect_ex"), (socket, "getaddrinfo")
    ):
        monkeypatch.setattr(owner, name, disallow_network)
    provider = _InMemoryAdapter(tmp_path)
    audit = []
    monkeypatch.setattr(ai_task_designer, "_append_ai_audit", audit.append)

    # A proper saved boolean remains valid and only calls our inert adapter once.
    sidecar = save_ai_config_sidecar(
        tmp_path, {"privacy": {"allow_page_text": True, "allow_pdf_content": True}}
    )
    result = compile_with_ai(_REQUEST, provider)
    assert result.ai_enhanced and result.task.url == _ALLOWED["known_requirements"]["url"]
    assert provider.calls == 1 and len(audit) == 1

    # Edit this same fixture; reusing the provider must not keep an earlier grant.
    for setting in (False, None, "false", 1):
        save_ai_config_sidecar(
            tmp_path, {"privacy": {"allow_page_text": setting, "allow_pdf_content": True}}
        )
        with pytest.raises(AIPrivacyBlockedError, match=r"privacy\.allow_page_text"):
            compile_with_ai(_REQUEST, provider)
        assert provider.calls == 1 and len(audit) == 1
        require_ai_privacy(tmp_path, content_kind="allow_pdf_content", what="independent QA scope")

    # Absent settings still fail closed (no extension of prior consent).
    sidecar.unlink()
    with pytest.raises(AIPrivacyBlockedError, match=r"privacy\.allow_page_text"):
        compile_with_ai(_REQUEST, provider)
    assert provider.calls == 1 and len(audit) == 1
    assert not any(load_ai_privacy(tmp_path).values())


def test_design_direct_provider_rechecks_consent_at_dispatch(tmp_path, monkeypatch):
    def disallow_network(*_args, **_kwargs):
        pytest.fail("Consent test must not contact any network destination")

    for owner, name in (
        (socket.socket, "connect"), (socket.socket, "connect_ex"), (socket, "getaddrinfo")
    ):
        monkeypatch.setattr(owner, name, disallow_network)

    provider = _InMemoryAdapter(tmp_path)
    audit = []
    monkeypatch.setattr(ai_task_designer, "_append_ai_audit", audit.append)
    save_ai_config_sidecar(tmp_path, {"privacy": {"allow_page_text": True}})
    build = ai_task_designer.build_task_design_messages

    def assemble_then_revoke(*args, **kwargs):
        messages = build(*args, **kwargs)
        save_ai_config_sidecar(tmp_path, {"privacy": {"allow_page_text": False}})
        return messages

    monkeypatch.setattr(ai_task_designer, "build_task_design_messages", assemble_then_revoke)
    with pytest.raises(AIPrivacyBlockedError, match=r"privacy\.allow_page_text"):
        compile_with_ai(_REQUEST, provider)
    assert provider.calls == 0
    assert not audit
