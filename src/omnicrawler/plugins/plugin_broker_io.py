"""CapabilityBroker 的外部 I/O 能力域 —— 由 plugin_broker.py 抽出的 Mixin（P1-3 第五批）。

含两个能力域：
- ``BrokerFilesMixin``：temp.open / files.read / resources.{describe,enumerate,read}
- ``BrokerNetworkMixin``：network.fetch（经 egress 策略与日配额）+ 读写共现审计

以普通 Mixin 形式保留 ``self`` 语义（broker 经 ``dispatch`` 的 getattr 路由调用
``_cap_*``），宿主属性与调用点不变。``_require_resource_broker`` 等共享守卫留在宿主。
"""
from __future__ import annotations

import base64
import logging
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .plugin_broker_contracts import (
    E_CONTRACT,
    E_EGRESS_BLOCKED,
    E_INTERNAL,
    E_PERMISSION,
    E_QUOTA,
    E_RESOURCE,
    CapabilityError,
)

LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .plugin_quota import DailyNetworkQuota

#: 注入头名白名单（避免插件把密钥塞进任意头造成外泄面扩大）。
_AUTH_HEADER_ALLOWED = frozenset({"authorization", "x-api-key", "api-key", "x-auth-token"})

#: 默认注入头名（契约：``auth.header`` 缺省时用 ``Authorization``）。
_AUTH_HEADER_DEFAULT = "Authorization"


def resolve_auth_header(
    auth: Any,
    *,
    resolver: Any,
    allowlist: set[str],
) -> tuple[str, str] | None:
    """把 ``network.fetch`` 的 ``auth: {secret_ref, header}`` 解析成待注入的 (头名, 值)。

    安全语义（与 ``secrets.get`` 同一口径，唯一区别＝**值不回给插件**）：

    * ``auth`` 缺失/非映射 ⇒ 返回 ``None``（**无规则不注入**）；
    * ``secret_ref`` 必须在 manifest 的 secrets 白名单内，否则 ``E_PERMISSION``；
    * 头名只允许 ``_AUTH_HEADER_ALLOWED`` 内的少数几个，其余 ``E_CONTRACT``
      （防止插件借"任意头名"把密钥投递到非标准通道）；
    * 解析器缺失 ⇒ ``E_INTERNAL``；密钥不存在 ⇒ ``E_RESOURCE``。

    ★ 本函数是**纯函数**（不审计、不落盘）⇒ 可单测；审计与头值脱敏由调用方负责。
    """
    if not isinstance(auth, dict) or not auth:
        return None
    ref = str(auth.get("secret_ref", "")).strip()
    if not ref:
        raise CapabilityError(E_CONTRACT, "network.fetch 的 auth 需要 secret_ref")
    if resolver is None:
        raise CapabilityError(E_INTERNAL, "宿主未提供密钥解析器（auth 注入不可用）")
    if ref not in allowlist:
        raise CapabilityError(E_PERMISSION, f"auth secret_ref 不在 manifest 白名单: {ref}")
    header = str(auth.get("header") or _AUTH_HEADER_DEFAULT).strip()
    if header.casefold() not in _AUTH_HEADER_ALLOWED:
        raise CapabilityError(
            E_CONTRACT,
            f"auth.header 只允许 {'/'.join(sorted(_AUTH_HEADER_ALLOWED))}，收到 {header!r}",
        )
    value = resolver(ref)
    if value is None:
        raise CapabilityError(E_RESOURCE, f"密钥不存在或不可读: {ref}")
    text = str(value)
    # 含换行/回车的值会被 HTTP 库拆成多个头（头注入），直接拒绝而不是静默清洗
    if "\r" in text or "\n" in text:
        raise CapabilityError(E_CONTRACT, f"密钥 {ref} 含换行，拒绝注入请求头")
    return header, text


class BrokerFilesMixin:
    """temp / files / resources 能力域。"""

    # ---- 宿主契约：实例属性 ----
    _input_files: tuple[str, ...]
    _exact_project_inputs: bool
    _temp_dir: Path | None
    _temp_root: Path
    #: 会话 temp 总量配额（``plugin_defense.TempQuota``）；None = 不设限。
    _temp_quota: Any
    temp_files_written: list[str]

    # ---- 宿主契约：方法（broker 级别的共享守卫）----
    if TYPE_CHECKING:
        def _require_resource_broker(self) -> Any: ...
    def _cap_temp_open(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._temp_dir is None:
            self._temp_dir = Path(
                tempfile.mkdtemp(prefix="omnicrawler-plugin-", dir=self._temp_root)
            )
        name = str(payload.get("name", "")).strip()
        if not name or "/" in name or "\\" in name or name.startswith(".."):
            raise CapabilityError(E_CONTRACT, "temp.open 文件名非法")
        target = self._temp_dir / name
        if payload.get("content_b64") is not None:
            import base64

            data = base64.b64decode(str(payload["content_b64"]))
            # ---- D4.5：会话 temp 总量配额（方案 Phase 2a）----
            #
            # 单个文件名有校验、单个工件流有 1 MiB/会话上限，但 ``temp.open``
            # 此前**没有总量口径**：一个插件可以开 100 万个不同文件名把宿主的
            # temp 分区写满，而每一步都「合法」。
            #
            # ★ 此前 ``plugin_defense.TempQuota`` 只有单测、零调用。
            self._account_temp_bytes(len(data))
            target.write_bytes(data)
            self.temp_files_written.append(name)
        return {"path": str(target)}

    def _account_temp_bytes(self, nbytes: int) -> None:
        """把本次写入计入会话 temp 配额；超限抛 E_QUOTA（不写盘）。"""
        quota = self._temp_quota
        if quota is None:
            return
        try:
            quota.account(nbytes)
        except Exception as exc:  # 配额异常 → 协议错误码，不泄漏异常类型
            from .plugin_defense import QuotaExceededError

            if isinstance(exc, QuotaExceededError):
                raise CapabilityError(E_QUOTA, str(exc)) from exc
            raise

    def _cap_files_read(self, payload: dict[str, Any]) -> dict[str, Any]:
        """files:read（Phase 2b 正式化）：manifest input_files 白名单 + 逃逸拒绝。

        - 请求路径必须命中白名单（精确文件条目 或 目录条目前缀）
        - 解析（含符号链接）后目标必须仍落在白名单根内——链接指向库外 → 拒
        """
        path = str(payload.get("path", ""))
        if not path:
            raise CapabilityError(E_CONTRACT, "files.read 需要 path 参数")
        allowed = [str(item) for item in self._input_files]
        # 白名单命中：精确文件 或 目录前缀（目录条目尾斜杠容忍）
        hit_root: str | None = None
        for item in allowed:
            if path == item:
                hit_root = item
                break
            if self._exact_project_inputs:
                continue
            if path.startswith(item.rstrip("/\\") + "/") or path.startswith(
                item.rstrip("/\\") + "\\"
            ):
                hit_root = item
                break
        if hit_root is None:
            raise CapabilityError(E_PERMISSION, f"路径不在 input_files 白名单: {path}")
        try:
            candidate = Path(path).resolve(strict=True)
        except OSError as exc:
            raise CapabilityError(E_RESOURCE, f"路径解析失败: {exc}") from exc
        # 逃逸校验：解析后目标必须在命中白名单根的解析目录内
        root = Path(hit_root) if self._exact_project_inputs else Path(hit_root).resolve(strict=False)
        if self._exact_project_inputs and (candidate != root or not candidate.is_file()):
            raise CapabilityError(E_PERMISSION, "本次授权的输入文件已发生变化或不是普通文件")
        if candidate != root and root not in candidate.parents:
            raise CapabilityError(
                E_PERMISSION,
                f"路径经解析后逃逸白名单: {path} → {candidate}（命中 {hit_root}）",
            )
        try:
            data = candidate.read_bytes()
        except OSError as exc:
            raise CapabilityError(E_RESOURCE, f"读取失败: {exc}") from exc
        import base64

        return {"content_b64": base64.b64encode(data).decode("ascii"), "size": len(data)}

    def _cap_resources_describe(self, payload: dict[str, Any]) -> dict[str, Any]:
        broker = self._require_resource_broker()
        try:
            return broker.describe(str(payload.get("handle", "")))
        except ValueError as exc:
            raise CapabilityError(E_RESOURCE, str(exc)) from exc

    def _cap_resources_enumerate(self, payload: dict[str, Any]) -> dict[str, Any]:
        broker = self._require_resource_broker()
        try:
            items = broker.enumerate(
                str(payload.get("handle", "")),
                relative=str(payload.get("relative", "")),
                recursive=bool(payload.get("recursive", False)),
                limit=int(payload.get("limit", 500)),
            )
        except (TypeError, ValueError) as exc:
            raise CapabilityError(E_RESOURCE, str(exc)) from exc
        return {"items": items, "count": len(items)}

    def _cap_resources_read(self, payload: dict[str, Any]) -> dict[str, Any]:
        broker = self._require_resource_broker()
        try:
            data = broker.read(
                str(payload.get("handle", "")),
                str(payload.get("relative", "")),
                maximum_bytes=int(payload.get("maximum_bytes", 4 * 1024 * 1024)),
            )
        except (TypeError, ValueError) as exc:
            raise CapabilityError(E_RESOURCE, str(exc)) from exc
        return {"content_b64": base64.b64encode(data).decode("ascii"), "size": len(data)}


class BrokerNetworkMixin:
    """network 能力域：egress 策略 + 日配额 + 读写共现审计。"""

    # ---- 宿主契约：实例属性 ----
    _audit_hook: Any
    _daily_quota: DailyNetworkQuota | None
    _egress_policy: str
    _network: Any
    _plugin_id: str
    op_counts: dict[str, int]
    # ---- 宿主契约：密钥注入（与 BrokerSecretsMixin 同源，见 plugin_broker.py 装配） ----
    _secret_resolver: Any
    _secrets_allowlist: set[str]
    if TYPE_CHECKING:
        def _warn_audit_missing_once(self) -> None: ...
    def _cap_network_fetch(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._network is None:
            raise CapabilityError(E_PERMISSION, "会话未授予网络能力（domains 未声明？）")
        url = str(payload.get("url", ""))
        if not url.startswith(("http://", "https://")):
            raise CapabilityError(E_CONTRACT, "network.fetch 仅支持 http(s) URL")
        from ..core.errors import EgressBudgetExceededError, EgressDisabledError

        # Phase 2b D4.4：日级配额检查（E_QUOTA）——与 EgressBroker maximum_requests
        # 会话级配额构成双层量约束。
        if self._daily_quota is not None:
            from .plugin_quota import QuotaExceededError

            try:
                self._daily_quota.check(self._plugin_id)
            except QuotaExceededError as exc:
                raise CapabilityError(E_QUOTA, str(exc)) from exc

        # Phase 2b J2：data_egress_policy 共现检测——records.read 后 fetch 即
        # 潜在数据外传；默认 prompt 提示，block 档阻断（E_EGRESS_BLOCKED）。
        read_calls = (
            self.op_counts.get("records.read", 0)
            + self.op_counts.get("records.page", 0)
            + self.op_counts.get("responses.page", 0)
            + self.op_counts.get("responses.payload", 0)
        )
        if read_calls > 0:
            if self._egress_policy == "block":
                raise CapabilityError(
                    E_EGRESS_BLOCKED,
                    f"data_egress_policy=block：插件在读取 records 后请求网络"
                    f"（共现次数 {read_calls}），阻断数据外传通道",
                )
            self._audit_call_cooccurrence(read_calls)

        # 密钥注入（契约：auth:{secret_ref, header}）——宿主代理侧解析并注入请求头，
        # 插件进程永远看不到明文；注入头值不进审计/日志（只记 ref 与头名）。
        headers = {str(k): str(v) for k, v in (payload.get("headers") or {}).items()}
        injected = resolve_auth_header(
            payload.get("auth"),
            resolver=self._secret_resolver,
            allowlist=self._secrets_allowlist,
        )
        if injected is not None:
            header_name, header_value = injected
            headers[header_name] = header_value
            self._audit_auth_injected(header_name)

        try:
            result = self._network.fetch(
                url,
                method=str(payload.get("method", "GET")),
                headers=headers,
            )
        except (EgressDisabledError, EgressBudgetExceededError) as exc:
            raise CapabilityError(E_PERMISSION, f"egress 策略拒绝: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 - 网络异常收敛为协议错误
            raise CapabilityError(E_RESOURCE, f"请求失败: {exc}") from exc
        finally:
            # 成功/失败都计配额（防恶意重试刷配额；字节仅成功时计）
            if self._daily_quota is not None:
                self._daily_quota.account(
                    self._plugin_id, requests=1, bytes_=0
                )
        import base64

        if self._daily_quota is not None:
            self._daily_quota.account(self._plugin_id, requests=0, bytes_=len(result.body))

        return {
            "status": result.status,
            "url": result.final_url,
            "body_b64": base64.b64encode(result.body).decode("ascii"),
        }

    def _audit_call_cooccurrence(self, read_calls: int) -> None:
        """共现风险留痕（H1 egress_cooccurrence_risk_total 口径的 broker 侧）。"""
        if self._audit_hook is None:
            self._warn_audit_missing_once()
            return
        try:
            self._audit_hook(
                "plugin.egress_cooccurrence",
                    {
                        "plugin_id": self._plugin_id,
                        "decision": "cooccurrence_risk",
                    "records_read_before": read_calls,
                },
            )
        except Exception:  # noqa: BLE001 - 审计失败不阻断
            LOGGER.warning(
                "共现风险审计写入失败: plugin=%s reads=%s", self._plugin_id, read_calls
            )

    def _audit_auth_injected(self, header_name: str) -> None:
        """auth 注入留痕：只记**头名**与 decision，**绝不记头值**（密钥不外泄）。"""
        if self._audit_hook is None:
            self._warn_audit_missing_once()
            return
        try:
            self._audit_hook(
                "plugin.auth_injected",
                    {
                        "plugin_id": self._plugin_id,
                        "decision": "auth_injected",
                    "header": header_name,
                },
            )
        except Exception:  # noqa: BLE001 - 审计失败不阻断
            LOGGER.warning(
                "auth 注入审计写入失败: plugin=%s header=%s", self._plugin_id, header_name
            )
