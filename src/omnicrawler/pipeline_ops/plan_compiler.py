from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..core.plugin_references import required_data_plugin_roles
from ..security.redaction import redact_log_text
from .task_ir import TASK_IR_VERSION, TaskIR, source_domains


@dataclass(frozen=True, slots=True)
class TaskPlan:
    plan_version: int
    ir: dict[str, Any]
    config: dict[str, Any]
    capabilities: tuple[str, ...]
    permissions: dict[str, Any]
    estimates: dict[str, Any]
    conflicts: tuple[str, ...]
    warnings: tuple[str, ...]
    explanation: tuple[str, ...]
    plan_hash: str
    nodes: tuple[dict[str, Any], ...] = ()
    environment_lock: dict[str, Any] = field(default_factory=dict)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "plan_version": self.plan_version, "ir": copy.deepcopy(self.ir),
            "config": copy.deepcopy(self.config), "capabilities": list(self.capabilities),
            "permissions": copy.deepcopy(self.permissions), "estimates": copy.deepcopy(self.estimates),
            "conflicts": list(self.conflicts), "warnings": list(self.warnings),
            "explanation": list(self.explanation), "plan_hash": self.plan_hash,
            "nodes": copy.deepcopy(list(self.nodes)),
            "environment_lock": copy.deepcopy(self.environment_lock),
        }


#: 「入口不由 `source.seeds` 表达」的源类型。
#:
#: ★ 2026-12-03（实测）：`core/config.validate_config()` 早就放行这些，
#: 而 `compile_task_plan()` 仍按「没有 seeds = 没有入口」判红 —— 于是：
#:
#:     validate  ⇒ ok=True
#:     plan/run  ⇒ conflicts=["至少需要一个数据源入口"]
#:
#: 同一份配置两个命令结论相反，而用户看到的就是「校验说没问题，
#: 一跑就报没数据源」。实测三个都中招：`file`+`local_files`、`redis`、`scrapy`。
#:
#: 判据：**校验与编译必须对「什么算入口」有同一个看法**。
_SEEDLESS_KINDS = frozenset({"redis", "scrapy"})


def _has_non_seed_entry(ir: TaskIR) -> bool:
    """该 IR 是否有 `seeds` 之外的真实入口。

    与 `core/config.validate_config()` 的 `seedless` 口径保持一致（它是校验层的唯一真源）：

    - `source.kind` 是 `redis` / `scrapy` —— 它们自带入口；
    - `source.local_files` 非空 —— `file` 类源的入口。

    ★ **不看文件系统**：与校验层一致，只判形状。路径合法性由
    `sources/local_files.declared_files()` 在真正读取时判。
    """
    kind = str(ir.source.get("kind") or "").strip().casefold()
    if kind in _SEEDLESS_KINDS:
        return True
    local_files = ir.source.get("local_files")
    return isinstance(local_files, list) and bool(local_files)

def compile_task_plan(ir: TaskIR, *, available_capabilities: Iterable[str] | None = None) -> TaskPlan:
    config = ir.to_config()
    # 审计（W6.4）：此前 `str(item)` 会把 dict/list 变成 "{'url': ...}" 这种垃圾种子，
    # 而原始 TaskIR 路径没有校验 ⇒ 显式拒绝非法类型，不再静默转换。
    seeds: list[str] = []
    for item in ir.source.get("seeds", []) or []:
        if not isinstance(item, str):
            raise ValueError(f"种子元素必须是字符串，收到 {type(item).__name__}: {item!r}")
        seeds.append(item)
    conflicts: list[str] = []
    warnings: list[str] = []
    if ir.ir_version != TASK_IR_VERSION:
        conflicts.append(f"不支持的Task IR版本: {ir.ir_version}")
    if not seeds and not _has_non_seed_entry(ir):
        conflicts.append("至少需要一个数据源入口")
    # Only the effective config survives recipe/IR merges. Do not grant permissions,
    # load plugins or carry inferred roles from a discarded template passthrough.
    roles = required_data_plugin_roles(config)
    # Keep the source IR editable: persisting inferred roles as explicit capabilities
    # would retain a phantom requirement after removing the last consumer.
    requirements = set(ir.capabilities)
    if roles:
        requirements.add("plugin")
    required = tuple(sorted(requirements))
    if available_capabilities is not None:
        missing = sorted(set(required) - set(available_capabilities))
        if missing:
            conflicts.append("缺少运行能力: " + ", ".join(missing))
    domains = source_domains(ir)
    egress = config.get("egress", {}) if isinstance(config.get("egress"), dict) else {}
    allowed = {str(item).casefold() for item in egress.get("allowed_domains", [])}
    if allowed and any(not any(domain == item or domain.endswith("." + item) for item in allowed) for domain in domains):
        conflicts.append("入口域名与egress.allowed_domains冲突")
    pages = max(1, int(ir.scope.get("max_pages", config.get("crawl", {}).get("max_pages", 100))))
    per_response = int(config.get("http", {}).get("max_response_bytes", 50_000_000))
    estimates = {"maximum_pages": pages, "estimated_requests": pages, "upper_bound_bytes": pages * per_response}
    auth = bool(ir.authorization.get("provider") or ir.authorization.get("options") or ir.authorization.get("url"))
    ai = config.get("ai", {}) if isinstance(config.get("ai"), dict) else {}
    storage = config.get("storage", {}) if isinstance(config.get("storage"), dict) else {}
    environment_lock = _environment_lock(config)
    permissions = {
        "network_domains": domains,
        "credentials": {"required": auth, "domains": egress.get("credential_domains", domains if auth else [])},
        "ai": {"enabled": ai.get("mode", "disabled") != "disabled", "providers": sorted((ai.get("providers") or {}).keys())},
        "components": list(required),
        "storage": storage,
        "plugins": _plugin_pins(config),
    }
    # ★ 2026-12-03：「入口数」不能只数 `seeds`。实测（同一坑的第二形态）：
    #
    #     file + local_files: [a.html, b.html]  ->  "从0个入口开始，最多处理 100 个页面"
    #     redis                                ->  "从0个入口开始..."
    #
    #   它们都有真实入口。「0 个入口」不仅不准，还会让人以为任务没配对。
    entry_count = len(seeds)
    if not seeds:
        local_files = ir.source.get("local_files")
        if isinstance(local_files, list) and local_files:
            entry_count = len(local_files)
            explanation_entry = f"从{entry_count}个本地文件开始，最多处理{pages}个页面。"
        else:
            # redis / scrapy 自带入口，数量由对端决定，不猜。
            kind = str(ir.source.get("kind") or "?")
            explanation_entry = f"入口由{kind}源自带（数量未在本地预知），最多处理{pages}个页面。"
    else:
        explanation_entry = f"从{entry_count}个入口开始，最多处理{pages}个页面。"
    explanation = [explanation_entry]
    if domains:
        explanation.append("仅访问任务声明的域名边界：" + "、".join(domains) + "。")
    if "browser" in required:
        explanation.append("使用浏览器执行动态渲染或已录制动作，并检查每个可见子请求。")
    if ir.attachments.get("enabled"):
        explanation.append("下载获准类型的附件；PDF按任务配置进入文本提取或OCR。")
    if ai.get("mode", "disabled") != "disabled":
        explanation.append("AI只执行声明的增强步骤，网络和费用仍受任务预算约束。")
    if roles:
        explanation.append("数据处理需要插件的位置：" + "、".join(roles) + "。尚未核验提供者、版本或授权。")
    if conflicts:
        warnings.append("计划存在冲突，解决前不能正式运行。")
    # Hash executable settings once. Translated text, estimates and a duplicated IR
    # snapshot cannot affect execution. This public identifier is NOT authorization.
    payload = {"binding_version": 3, "config": _redact_for_hash(config),
               "capabilities": required, "environment_lock": environment_lock}
    plan_hash = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":"), default=str).encode()).hexdigest()
    return TaskPlan(1, ir.to_mapping(), config, required, permissions, estimates, tuple(conflicts),
                    tuple(warnings), tuple(explanation), plan_hash, _task_nodes(ir, config), environment_lock)


def _task_nodes(ir: TaskIR, config: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    """Stable logical execution nodes for this compiled plan.

    Field freshness is a property of one field projection node only; changing it
    must not rewrite discovery, fetch, decode, parse or delivery nodes.
    """
    fields = ir.fields if isinstance(ir.fields, dict) else {}
    nodes: list[dict[str, Any]] = [
        {"id": "discover", "kind": "discover", "depends_on": [], "required": True,
         "outputs": ["candidates"], "failure": "stop_with_reason"},
        {"id": "fetch", "kind": "fetch", "depends_on": ["discover"], "required": True,
         "outputs": ["responses"], "failure": "retry_or_record_error"},
        {"id": "decode", "kind": "decode", "depends_on": ["fetch"], "required": True,
         "outputs": ["documents"], "failure": "record_error"},
        {"id": "parse", "kind": "parse", "depends_on": ["decode"], "required": True,
         "outputs": ["parsed_items"], "failure": "record_error"},
    ]
    field_ids: list[str] = []
    for name in sorted(fields):
        rule = fields[name] if isinstance(fields[name], Mapping) else {}
        node: dict[str, Any] = {"id": "project:" + str(name), "kind": "project", "field": str(name),
                "depends_on": ["parse"], "required": bool(rule.get("required", False)),
                "outputs": [str(name)], "failure": "review_low_confidence"}
        ttl = rule.get("freshness_seconds")
        if type(ttl) is int and ttl > 0:
            node["freshness_seconds"] = ttl
        nodes.append(node)
        field_ids.append(node["id"])
    nodes.append({"id": "merge", "kind": "merge", "depends_on": ["parse", *field_ids],
                  "required": True, "outputs": ["records"], "failure": "quarantine_conflict"})
    nodes.append({"id": "validate", "kind": "validate", "depends_on": ["merge"],
                  "required": True, "outputs": ["validated_records"], "failure": "review"})
    outputs = config.get("outputs", {}) if isinstance(config.get("outputs"), Mapping) else {}
    formats = [name for name in ("jsonl", "csv", "xlsx", "parquet", "duckdb")
               if outputs.get(name) is True]
    nodes.append({"id": "deliver", "kind": "deliver", "depends_on": ["validate"],
                  "required": True, "outputs": formats, "failure": "retain_previous"})
    return tuple(nodes)


JSONPATH_SEMANTICS_VERSION = 1


def _declared_plugins(config: Mapping[str, Any]) -> set[str]:
    raw_outputs = config.get("outputs")
    raw_extract = config.get("extract")
    outputs: Mapping[str, Any] = raw_outputs if isinstance(raw_outputs, dict) else {}
    extract: Mapping[str, Any] = raw_extract if isinstance(raw_extract, dict) else {}
    names: set[str] = set()
    for key in ("plugin_exporters",):
        for name in outputs.get(key, []) or []:
            if isinstance(name, str) and name.strip() and name.strip().casefold() != "default":
                names.add(name.strip())
    exporter = outputs.get("exporter")
    if isinstance(exporter, str) and exporter.strip() and exporter.strip().casefold() != "default":
        names.add(exporter.strip())
    for key in ("parser", "extractor"):
        name = extract.get(key)
        if isinstance(name, str) and name.strip() and name.strip().casefold() != "component-article":
            names.add(name.strip())
    for item in config.get("transformers", []) or []:
        name = item.get("name") if isinstance(item, Mapping) else item
        if isinstance(name, str) and name.strip():
            names.add(name.strip())
    return names


def _plugin_pins(config: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw_plugins = config.get("plugins")
    plugins: Mapping[str, Any] = raw_plugins if isinstance(raw_plugins, dict) else {}
    raw_grants = plugins.get("permission_grants")
    grants: Mapping[str, Any] = raw_grants if isinstance(raw_grants, dict) else {}
    pins: dict[str, dict[str, Any]] = {}
    for name in sorted(_declared_plugins(config)):
        raw_grant = grants.get(name)
        grant: Mapping[str, Any] = raw_grant if isinstance(raw_grant, dict) else {}
        pin = grant.get("artifact_sha256")
        version = grant.get("version")
        pins[name] = {
            "artifact_sha256": pin if isinstance(pin, str) and len(pin) == 64
            and all(c in "0123456789abcdef" for c in pin.casefold()) else None,
            "version": version if isinstance(version, str) and version.strip() else None,
        }
    return pins


def _environment_lock(config: Mapping[str, Any]) -> dict[str, Any]:
    from .._version import __version__

    return {
        "engine": {"name": "omnicrawler", "version": __version__},
        "jsonpath": {"semantics_version": JSONPATH_SEMANTICS_VERSION},
        "plugins": _plugin_pins(config),
    }


def read_execution_plan(value: Any) -> dict[str, Any]:
    """Keep only the public plan identifier and actually applied run limits."""
    if not isinstance(value, dict):
        return {}
    digest = value.get("plan_hash")
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        return {}
    fields = ("plan_version", "max_pages", "max_requests")
    if any(type(value.get(key)) is not int or value[key] < 1 for key in fields):
        return {}
    mode = value.get("mode")
    if mode not in ("standard", "read_only_trial"):
        return {}
    result = {key: value[key] for key in (*fields, "plan_hash", "mode")}
    nodes = value.get("nodes")
    if isinstance(nodes, list) and nodes and all(isinstance(item, str) and item for item in nodes):
        result["nodes"] = list(nodes)
    environment = value.get("environment_lock")
    if isinstance(environment, dict) and environment:
        result["environment_lock"] = copy.deepcopy(environment)
    return result


def diff_plans(before: TaskPlan, after: TaskPlan) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    _diff("", (), before.to_mapping(), after.to_mapping(), changes)
    return changes


_ABSENT = object()


def _diff(path: str, segments: tuple[str | int, ...], before: Any, after: Any,
          changes: list[dict[str, Any]]) -> None:
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after)):
            _diff(f"{path}.{key}".lstrip("."), (*segments, key),
                  before.get(key, _ABSENT), after.get(key, _ABSENT), changes)
    elif isinstance(before, list) and isinstance(after, list):
        for index in range(max(len(before), len(after))):
            _diff(f"{path}[{index}]", (*segments, index),
                  before[index] if index < len(before) else _ABSENT,
                  after[index] if index < len(after) else _ABSENT, changes)
    elif type(before) is not type(after) or before != after:
        presence = {"before_present": before is not _ABSENT, "after_present": after is not _ABSENT}
        before = None if before is _ABSENT else before
        after = None if after is _ABSENT else after
        # A diff row stores the original key in its path, outside the value
        # mapping where normal plan redaction would see it.
        if _sensitive_plan_key(path):
            before = "<redacted>" if before is not None else None
            after = "<redacted>" if after is not None else None
        else:
            before, after = redact_plan_output((before, after))
        changes.append({"path": path, "path_segments": list(segments),
                        "before": before, "after": after, **presence})


_REDACT_TOKENS = (
    "password", "passwd", "secret", "token", "api_key", "apikey",
    "authorization", "bearer", "cookie",
    # ★★ 2026-12-03（实测）：上面那些全是**下划线**写法，而真实的 HTTP 头名
    #   是**连字符**：`x-api-key` / `api-key` / `access-key`。这里做子串匹配，
    #   所以 `api_key` 命中不了它们：
    #
    #       plan --json -> source.headers["x-api-key"] = "sk-PLAN-HDR-77"   ← 原样输出
    #
    #   和 `plugins/market_client.py` 的 `_SENSITIVE`（已含 `api-key`/`access_key`）对齐。
    "api-key", "apikey-", "access_key", "access-key", "client_secret",
    "密码", "口令", "密钥", "令牌", "凭据", "授权",
)


def _sensitive_plan_key(key: object) -> bool:
    name = str(key).casefold()
    return any(token in name for token in _REDACT_TOKENS)


def redact_plan_output(value: Any) -> Any:
    """对**应用面输出**的计划做脱敏（与算哈希用的那份同一规则）。

    ★ 2026-12-03（实测）：`plan --json` 直接返回 `service.compile()`。
    即使用户把密码写在种子 URL 里，`ir.source.seeds[0]` 与
    `config.source.seeds[0]` 也会**原样进 stdout**（实测 3 处）。

    而同一个文件在 `--output` 时已经会先脱敏再扫描、命中就拒绝写入 ——
    **stdout 路径漏在了那一步前面**。两条路径应该同一个安全级别。

    不在这里另写规则：直接复用算哈希时的那份脱敏（`_redact_for_hash`），
    否则「哪些 key 算敏感」会漂成两份。
    """
    return _redact_plan_value(value)


def _redact_plan_value(value: Any) -> Any:
    """递归脱敏计划值：字典按 **key 名**，字符串按 **URL 内嵌凭据**。

    ★ 两层都必须有（实测发现）：

    * 只按 key 名脱敏 ⇒ `seeds: ["https://u:pass@h"]` 照样漏（`seeds` 不是敏感 key）；
    * 只按 URL 脱敏 ⇒ `password: "xxx"` 这类非 URL 的敏感值照样漏。

    ★★ 2026-12-03（第三层，实测）：用 `redact_url()` 只能挡 `user:pass@host`，
    **查询参数里的 `?api_key=` 照样原样进 stdout 与 `--output` 文件**：

        seeds: ["https://example.com/x?api_key=tok_PLAN_Q1"]
          redact_url      -> …?api_key=tok_PLAN_Q1        ← 漏
          redact_log_text -> …?api_key=<redacted>         ← 对

    调用点必须用严格的那个。
    """
    if isinstance(value, Mapping):
        return {
            key: ("<redacted>" if _sensitive_plan_key(key) else _redact_plan_value(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_plan_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_plan_value(item) for item in value)
    if isinstance(value, str):
        return redact_log_text(value)
    return value


def _redact_for_hash(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: ("<redacted>" if _sensitive_plan_key(key) else _redact_for_hash(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_for_hash(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_for_hash(item) for item in value)
    return value
