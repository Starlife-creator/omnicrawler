"""Cost and privacy preflight for one reviewed date fragment. No default repair settings change."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

from ..core.ai_env import ai_config_sidecar_path
from ..core.config import AppConfig
from ..quality.shadow_repair import config_digest
from .ai_providers import OpenAICompatibleProvider
from .ai_safety import AIBudget
from .delivery_views import load_unique_json
from .revision_materials import read_local_input

_RATES = ("input_per_million", "output_per_million", "cached_input_per_million", "cache_write_per_million")
_INTEGER = ("maximum_tokens", "maximum_requests", "maximum_input_characters", "max_tokens_per_request")
_COST = ("max_cost", "maximum_cost")


class DeadlinePolicyError(ValueError):
    """Only static, safe diagnostic messages for reviewed sends."""


def _mapping(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DeadlinePolicyError("请核对日期纠正的工作区、隐私及预算设置")
    return value


def _workspace(config: AppConfig) -> dict[str, Any]:
    path = ai_config_sidecar_path(config.workspace)
    if not path.exists():
        return {}
    try:
        return _mapping(load_unique_json(read_local_input(path, 1024**2).decode("utf-8")))
    except (ValueError, OSError, RecursionError):
        raise DeadlinePolicyError("工作区 AI 设置缺损、含重复键或不是本地文件") from None


def consent_context(config: AppConfig, side: dict[str, Any] | None = None) -> str:
    """Bind only the relevant non-secret workspace controls, never model credentials."""
    identity = _direct_workspace(config)
    side = _workspace(config) if side is None else side
    name = config.section("ai").get("default_provider", "")
    entry = _mapping(_mapping(side.get("providers", {})).get(name, {}))
    controls = ("privacy", "budget", "pricing", "currency", "mode", "default_provider", "fallback", "routing")
    return config_digest(
        {
            "workspace_identity": identity,
            "workspace": {k: side[k] for k in controls if k in side},
            "provider": {
                k: entry[k]
                for k in ("model", "base_url", "pricing", "currency", "budget", "privacy", "mode")
                if k in entry
            },
        }
    )


def _direct_workspace(config: AppConfig) -> tuple[int, int, int] | None:
    """Check the declared, not just resolved, path; pin the physical local workspace, not its name."""
    try:
        raw = str(config.section("project").get("workspace", "work/default"))
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = config.root / path
        if path != config.workspace or raw.startswith(("//", "\\")) or ".." in path.parts:
            raise ValueError
        if sys.platform == "win32":
            import ctypes

            if len(path.drive) != 2 or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3):
                raise ValueError
            if any(os.path.isreserved(part) for part in path.parts[1:]):
                raise ValueError
        for directory in (*reversed(path.parents), path):
            try:
                info = directory.lstat()
            except FileNotFoundError:
                return None  # An offline draft can exist before setup; it cannot authorize a new workspace.
            if not stat.S_ISDIR(info.st_mode) or _reparse(info):
                raise ValueError
        if not info.st_ino:
            raise ValueError
        return _identity(info)
    except (OSError, ValueError, RuntimeError):
        raise DeadlinePolicyError("请使用受信任的本机直连工作区，核对工作区身份") from None


def _identity(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", 0)


def _reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def consume_approval(config: AppConfig, context: str, approval: str) -> None:
    """Inside the session lease, after preflight and before generation. Never release on failure."""
    if not re.fullmatch("[0-9a-f]{64}", approval):
        raise DeadlinePolicyError("缺少可占用的日期核验声明")
    root = config.workspace
    name = f".deadline-consent-{approval}.used"
    path = root / name
    payload = b"deadline-claim-v1\n"
    parent = None
    try:
        expected = _direct_workspace(config)
        if expected is None or consent_context(config) != context:
            raise ValueError
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        if sys.platform != "win32":
            parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            if _identity(os.fstat(parent)) != expected:
                raise ValueError
            fd = os.open(name, flags, 0o600, dir_fd=parent)
        else:
            # Windows has no dir_fd. Create-new never follows an occupied leaf;
            # recheck both the directory and the open file before writing and before sending.
            fd = os.open(path, flags, 0o600)
        try:
            opened = os.fstat(fd)
            if (
                _direct_workspace(config) != expected
                or not os.path.samestat(opened, path.lstat())
                or not stat.S_ISREG(opened.st_mode)
                or opened.st_nlink != 1
                or _reparse(opened)
            ):
                raise ValueError
            if os.write(fd, payload) != len(payload):
                raise ValueError
            os.fsync(fd)
        finally:
            os.close(fd)
        if parent is not None:
            os.fsync(parent)
        end = path.lstat()
        if (
            not os.path.samestat(opened, end)
            or end.st_nlink != 1
            or _reparse(end)
            or end.st_size != len(payload)
            or _direct_workspace(config) != expected
            or consent_context(config) != context
        ):
            raise ValueError
    except (OSError, ValueError, RuntimeError):
        raise DeadlinePolicyError("本次授权已占用或无法安全占用；请核实原记录，勿重试外发") from None
    finally:
        if parent is not None:
            os.close(parent)


def _amount(raw: Any) -> Fraction:
    if type(raw) not in (int, float) or not 0 <= raw <= 10**15:
        raise DeadlinePolicyError("价格和预算须是有限非负数字")
    return Fraction(str(raw))


def _intersection(
    config: AppConfig,
    provider: OpenAICompatibleProvider,
    side: dict[str, Any],
    messages: list[dict[str, str]],
) -> tuple[AIBudget, int, dict[str, Any]]:
    task = config.section("ai")
    name = task.get("default_provider", "")
    extra = _mapping(_mapping(side.get("providers", {})).get(name, {}))
    selected = _mapping(_mapping(task.get("providers", {})).get(name, {}))
    if (
        provider.name != name
        or side.get("default_provider", name) != name
        or extra.get("model", provider.model) != provider.model
        or str(extra.get("base_url", provider.base_url)).rstrip("/") != provider.base_url
        or _mapping(side.get("routing", {})).get("", name) != name
        or "ai" in side
        or side.get("mode", task.get("mode")) != task.get("mode")
        or str(side.get("mode", "")).casefold() == "disabled"
        or str(extra.get("mode", "")).casefold() == "disabled"
    ):
        raise DeadlinePolicyError("任务与工作区的模型、服务或启用状态不一致")
    prices = [_mapping(provider.accounting.pricing)]
    sources = (task, side, selected, extra)
    budgets = [_mapping(source.get("budget", {})) for source in sources]
    for source in sources:
        if "privacy" in source and _mapping(source["privacy"]).get("allow_page_text") is not True:
            raise DeadlinePolicyError("提供方的公开日期传输权限未明确开启")
        if source.get("fallback") not in (None, [], ["deterministic"]) or set(source).intersection(
            (*_COST, *_INTEGER)
        ):
            raise DeadlinePolicyError("不得设置模型回退；各项限额只支持 budget 内的明确字段")
        if "pricing" in source:
            prices.append(_mapping(source["pricing"]))
    currency = prices[0].get("currency")
    if currency not in ("USD", "CNY", "EUR", "JPY", "GBP") or any(
        m.get("currency", currency) != currency for m in [*sources, *budgets]
    ):
        raise DeadlinePolicyError("请使用一致的明确币种（USD、CNY、EUR、JPY 或 GBP）")
    for price in prices:
        if (
            price.get("currency") != currency
            or set(price) - {*_RATES, "currency", "updated_at"}
            or not all(k in price for k in _RATES)
            or any(_amount(price[k]) <= 0 for k in _RATES[:2])
        ):
            raise DeadlinePolicyError("需明确同币种输入、输出、缓存读写费率，不得按未知费用发送")
    previous = provider.budget
    caps = [_amount(previous.maximum_cost)]
    for limit in budgets:
        if set(limit) - {*_INTEGER, *_COST, "currency", "log_calls"} or any(
            type(limit.get(k, 0)) is not int or limit.get(k, 0) < 0 for k in _INTEGER
        ):
            raise DeadlinePolicyError("预算含未知字段或非整数的用量上限")
        caps.extend(_amount(limit.get(k, 0)) for k in _COST)
    ceiling = min((v for v in caps if v > 0), default=None)
    if ceiling is None:
        raise DeadlinePolicyError("日期纠正外发需明确、有限且为正的单次费用上限")

    def lowest(key: str, default: int) -> int:
        return min([default, *(b[key] for b in budgets if b.get(key, 0) > 0)])

    if len(messages[0]["content"]) > lowest("maximum_input_characters", 65536):
        raise DeadlinePolicyError("训练日期和指令超出字符预算，不能截断")
    output = lowest("max_tokens_per_request", min(256, provider.max_tokens or 256))
    if output < 64:
        raise DeadlinePolicyError("回复上限不足以容纳完整日期规则")
    # Bound the whole serialized request (not character count), protocol margin and the full allowed reply.
    # This is a local reservation under the provider's token contract, not a verified invoice.
    envelope = {"model": provider.model, "messages": messages, "temperature": 0.0, "max_tokens": output}
    incoming = len(json.dumps(envelope, ensure_ascii=False).encode("utf-8")) + 256
    total = incoming + output
    if total > lowest("maximum_tokens", previous.maximum_tokens or total):
        raise DeadlinePolicyError("完整训练请求和最大回复超出 Token 预算")
    # Input categories are disjoint in AIRequestAccounting. Reserve the highest declared rate, including cache writes.
    rates: dict[str, Any] = {k: max((p[k] for p in prices), key=_amount) for k in _RATES}
    rates["currency"] = currency
    input_rate = max(_amount(rates[k]) for k in _RATES if k != "output_per_million")
    output_rate = _amount(rates["output_per_million"])
    if incoming * input_rate + output * output_rate > 1_000_000 * ceiling:
        raise DeadlinePolicyError("按保守输入上界和最大回复计算，费用超出授权预算")
    return AIBudget(maximum_requests=1, maximum_tokens=total, maximum_cost=float(ceiling)), output, rates


def authorize(config: AppConfig, provider: Any, context: str, messages: list[dict[str, str]]) -> None:
    if type(provider) is not OpenAICompatibleProvider:
        raise DeadlinePolicyError("日期纠正只支持一个明确的提供方，不能回退")
    side = _workspace(config)
    if any(
        _mapping(source.get("privacy", {})).get("allow_page_text") is not True
        for source in (config.section("ai"), side)
    ):
        raise DeadlinePolicyError("任务与工作区都须明确将 privacy.allow_page_text 设为布尔 true")
    budget, output, rates = _intersection(config, provider, side, messages)
    if consent_context(config, side) != context:
        raise DeadlinePolicyError("工作区授权已变化，请重新核对纠正")
    try:
        provider.check_content_allowed("allow_page_text", "选定的两项公开训练日期")
    except Exception:
        raise DeadlinePolicyError("提供方未授权发送训练日期") from None
    if consent_context(config) != context:
        raise DeadlinePolicyError("工作区授权已变化，请重新核对纠正")
    provider.budget = budget
    # Reserve and settle on this single fresh provider with the very same conservative rates.
    provider.accounting.pricing = rates
    provider.max_tokens = output
    provider.single_attempt_only = True
