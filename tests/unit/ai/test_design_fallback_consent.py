"""Test only the built-in task-design fallback authorization path."""

from __future__ import annotations

import json
import socket
from types import SimpleNamespace

import pytest

from omnicrawler.core.ai_env import save_ai_config_sidecar
from omnicrawler.core.errors import AIPrivacyBlockedError
from omnicrawler.services import ai_task_designer
from omnicrawler.services.ai_providers import (
    AIResult,
    FallbackProvider,
    OpenAICompatibleProvider,
)
from omnicrawler.services.natural_language_task import compile_with_ai

_REQUEST = "保存 https://fixture.invalid/doc 的标题"
_REPLY = json.dumps({
    "known_requirements": {"url": "https://fixture.invalid/doc", "intent": "save_page"},
    "assumptions": [],
    "unresolved_questions": [],
    "explanations": [],
    "risks": [],
    "recommended_actions": [],
    "config_patch": {},
})


class _Adapter:
    def __init__(self, *, failure=False):
        self.failure = failure
        self.calls = 0
        self.checks = 0

    def generate(self, *_args, **_kwargs):
        self.calls += 1
        if self.failure:
            raise OSError("synthetic adapter unavailable")
        return AIResult(_REPLY, "synthetic", "in-memory", {}, {})


class _CheckedAdapter(_Adapter, OpenAICompatibleProvider):
    def __init__(self, workspace, *, failure=False):
        # The real license hook, but no endpoint, key, live model or provider setup.
        super().__init__(failure=failure)
        self.app_config = SimpleNamespace(workspace=workspace)

    def check_content_allowed(self, kind, what):
        self.checks += 1
        return OpenAICompatibleProvider.check_content_allowed(self, kind, what)


@pytest.fixture
def audit(monkeypatch):
    def deny(*_args, **_kwargs):
        pytest.fail("Fallback consent fixture may never use the network")

    for owner, key in (
        (socket.socket, "connect"), (socket.socket, "connect_ex"), (socket, "getaddrinfo"),
    ):
        monkeypatch.setattr(owner, key, deny)
    results = []
    monkeypatch.setattr(ai_task_designer, "_append_ai_audit", results.append)
    return results


def _permission(workspace, value):
    save_ai_config_sidecar(workspace, {"privacy": {"allow_page_text": value}})


@pytest.mark.parametrize("primary_failure", [False, True])
def test_only_an_actual_branch_needs_permission(tmp_path, audit, primary_failure):
    primary_root, standby_root = tmp_path / "primary", tmp_path / "standby"
    _permission(primary_root, True)
    # An unused standby without consent must not prevent a healthy primary.
    _permission(standby_root, primary_failure)
    primary = _CheckedAdapter(primary_root, failure=primary_failure)
    standby = _CheckedAdapter(standby_root)
    draft = compile_with_ai(_REQUEST, FallbackProvider([primary, standby]))
    assert draft.ai_enhanced and primary.calls == 1 and primary.checks == 2
    expected_standby = int(primary_failure)
    assert standby.calls == standby.checks == expected_standby
    assert len(audit) == 1


def test_global_revocation_blocks_before_prompt_or_either_branch(tmp_path, monkeypatch, audit):
    provider = FallbackProvider([_CheckedAdapter(tmp_path), _CheckedAdapter(tmp_path)])
    _permission(tmp_path, True)
    _permission(tmp_path, False)

    def no_prompt(*_args, **_kwargs):
        pytest.fail("a revoked design request must not build a prompt")

    monkeypatch.setattr(ai_task_designer, "build_task_design_messages", no_prompt)
    with pytest.raises(AIPrivacyBlockedError):
        compile_with_ai(_REQUEST, provider)
    assert [item.calls for item in provider._providers] == [0, 0]
    assert [item.checks for item in provider._providers] == [1, 0]
    assert not audit


@pytest.mark.parametrize("standby_hook", ["denied", "missing"])
def test_first_failure_does_not_authorize_standby(tmp_path, audit, standby_hook):
    primary_root, standby_root = tmp_path / "primary", tmp_path / "standby"
    _permission(primary_root, True)
    primary = _CheckedAdapter(primary_root, failure=True)
    if standby_hook == "denied":
        _permission(standby_root, False)
        standby = _CheckedAdapter(standby_root)
    else:
        standby = _Adapter()
    with pytest.raises(AIPrivacyBlockedError):
        compile_with_ai(_REQUEST, FallbackProvider([primary, standby]))
    assert primary.calls == 1 and standby.calls == 0 and not audit
    assert standby.checks == int(standby_hook == "denied")


def test_custom_single_adapter_compatibility_is_unchanged(audit):
    provider = _Adapter()
    assert compile_with_ai(_REQUEST, provider).ai_enhanced
    assert provider.calls == 1 and len(audit) == 1
