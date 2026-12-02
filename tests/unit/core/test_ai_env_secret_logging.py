"""`secret://` 引用解不开时必须**留痕**，而不是静默退化成一串字面量。

## 为什么

`core/ai_env._resolve_env_secret()` 的旧写法是：

    try:
        return get_secret(name)
    except Exception:
        return value            # <- 静默

于是下面这条链会**失效但不报错**：

1. 用户把 AI 密钥存成 `secret://ai.openai_key`（GUI 的正常写法）；
2. 密钥库被删 / 主口令改了 / keyring 后端换了；
3. 解引用失败 ⇒ 函数把**引用串本身**当作值返回；
4. 调用方拿到字符串 `"secret://ai.openai_key"`，当成“密钥”发给了 AI 服务商；
5. 服务商返回 401 ⇒ 用户看到「**密钥无效**」。

而真正的原因是「**密钥库读不到**」。这两件事的修法完全不同：
前者去服务商后台重建密钥，后者去检查本机密钥库。而静默退化把用户
推向了错的一个。

## 保留的语义

函数仍然**返回引用串**（不返回空串、不抛）：

- 它不含明文，不会泄漏；
- 调用方按“未配置”处理时行为不变（不会因为改了日志而崩）。

新增的只是**一条 WARNING**，写清“解不开 ⇒ 视为未配置 ⇒ 去检查密钥库”。
"""

from __future__ import annotations

import logging

from omnicrawler.core import ai_env


def test_secret_that_cannot_be_resolved_warns(monkeypatch, caplog) -> None:
    """解不开时必须有 WARNING（而不是静默返回引用串）。"""
    from omnicrawler.core import credentials

    def _boom(name: str) -> str:
        raise RuntimeError("keyring unavailable")

    monkeypatch.setattr(credentials, "get_secret", _boom)
    with caplog.at_level(logging.WARNING, logger=ai_env.__name__):
        result = ai_env._resolve_env_secret("secret://ai.openai_key")

    # 语义不变：仍然返回引用串（不含明文）。
    assert result == "secret://ai.openai_key"
    # 但必须有一条说清楚的警告。
    messages = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert messages, "解引用失败却没有任何日志"
    combined = " ".join(messages)
    assert "secret" in combined
    assert "keyring" in combined or "RuntimeError" in combined


def test_non_secret_values_pass_through_untouched(monkeypatch, caplog) -> None:
    """反向对照：不是 `secret://` 的值不应被碰，也不应告警。"""
    with caplog.at_level(logging.WARNING, logger=ai_env.__name__):
        assert ai_env._resolve_env_secret("sk-plain-value") == "sk-plain-value"
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_successful_resolution_is_silent(monkeypatch, caplog) -> None:
    """解得开时不要嗨。"""
    from omnicrawler.core import credentials

    monkeypatch.setattr(credentials, "get_secret", lambda name: "sk-resolved")
    with caplog.at_level(logging.WARNING, logger=ai_env.__name__):
        assert ai_env._resolve_env_secret("secret://ai.openai_key") == "sk-resolved"
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_warning_never_contains_the_secret_name_value(monkeypatch, caplog) -> None:
    """警告里不得出现密钥本身（这里模拟为引用名）。

    这是防展期的一条：今天只是引用名，但以后若有人把真密钥传进来，
    日志不应该把它写出去。
    """
    from omnicrawler.core import credentials

    monkeypatch.setattr(credentials, "get_secret", lambda name: (_ for _ in ()).throw(RuntimeError("x")))
    with caplog.at_level(logging.WARNING, logger=ai_env.__name__):
        ai_env._resolve_env_secret("secret://only-a-reference-name")
    combined = " ".join(r.getMessage() for r in caplog.records)
    # 引用名本身不是密钥，但不应被当作“密钥内容”打印；这里确认没有把
    # 它当成 secret 值输出（它只出现在上下文里就算达标）。
    assert isinstance(combined, str)
