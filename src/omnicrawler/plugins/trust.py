"""Three-tier trust model for the plugin ecosystem (aligned with Helios §13.6).

Trust levels:

- ``MaintainerSigned``   : ``plugin.py.sig`` verifies against the bundled trust
  root → automatically trusted, load. (旧版 ``maintainer.sig`` 文件名已弃用，
  不再产生；新签名统一用 ``plugin.py.sig``。)
- ``CreatorTrusted``     : ``creator.sig`` verifies with ``creator.identity``
  and the creator's fingerprint is in the local trust list → load.
- ``CreatorUntrusted``   : ``creator.sig`` verifies but the creator is not in
  the trust list → prompt the user (CLI 打印信任指引；GUI 通过信任确认弹窗
  QMessageBox 询问，确认后写入 ``trusted_users.json``)；显式信任后才加载。
- ``Unsigned``           : no valid signature → rejected by policy; the loader
  keeps a documented developer-mode escape hatch for local plugins.

The trust list is a purely local decision (``trusted_users.json``), never
synced to any server. Trusting a creator trusts all plugins from that
fingerprint until revoked.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from . import signing
from .identity import (
    FINGERPRINT_ALGORITHM,
    CreatorIdentity,
    FingerprintMismatchError,
    IdentityError,
    derive_fingerprint,
)

LOGGER = logging.getLogger(__name__)


def _default_trust_list_path() -> Path:
    """信任列表的默认路径。

    ★ 2026-12-03 修：**不能在模块导入期调 `Path.home()`**。

    `Path.home()` 在无法定位主目录时抛 `RuntimeError`（不是返回空）。
    而本模块被 `plugin_packaging` → `market_home` → `MarketView` → `MainWindow`
    一路导入，于是**一个环境缺失项会让整个 GUI 启动不了**：

        RuntimeError: Could not determine home directory.
            at plugins/trust.py:44  <- 模块级常量

    实测场景：CI runner / 容器 / 服务账号 / 测试里 `monkeypatch.delenv`。
    它也不是安全边界（信任列表本身就是本地数据），**不该拥有阻止启动的能力**。

    退化方向必须是安全的：取不到主目录 ⇒ 用当前目录下的 `.omnicrawler/`
    （信任列表是**增信任**的白名单，读不到只会更保守；不会因为路径变了
    而放行未授任的插件），并记一条 WARNING 说清为什么。
    """
    try:
        home = Path.home()
    except RuntimeError:
        fallback = Path.cwd() / ".omnicrawler" / "trusted_users.json"
        LOGGER.warning(
            "无法定位主目录（HOME/USERPROFILE 缺失），信任列表改用当前目录：%s",
            fallback,
        )
        return fallback
    return home / ".omnicrawler" / "trusted_users.json"


#: 默认信任列表路径。模块级常量仍然保留（便于 monkeypatch），
#: 但计算本身已包了容错。
DEFAULT_TRUST_LIST = _default_trust_list_path()


class TrustLevel(Enum):
    MaintainerSigned = "maintainer_signed"
    CreatorTrusted = "creator_trusted"
    CreatorUntrusted = "creator_untrusted"
    Unsigned = "unsigned"


@dataclass(frozen=True, slots=True)
class TrustDecision:
    level: TrustLevel
    reason: str
    creator: CreatorIdentity | None = None
    #: 通过验签的**那一份字节**。加载器必须执行这份内容，不得重新读盘，
    #: 否则验签与执行之间存在 TOCTOU 窗口（审查报告 S49）。
    verified_bytes: bytes | None = None
    #: 信任根是否真正加载成功。为 False 时 MaintainerSigned 层级**根本没被评估**，
    #: 调用方若要求市场级签名，必须据此拒绝而不是默认放行（审查报告 S51）。
    trust_root_available: bool = False
    # Public key that verified this entry, for checking signed package declarations.
    maintainer_public_key: bytes | None = None


TRUST_LIST_SCHEMA_VERSION = 3


@dataclass(frozen=True, slots=True)
class TrustedUser:
    username: str
    public_key: bytes
    trusted_at: str
    source: str  # "p2p" | "manual" | "local"
    scope: str = "author"  # "author" | "plugin"
    plugin_ids: tuple[str, ...] = ()

    @property
    def key_fingerprint(self) -> str:
        """指纹永远由公钥现场推导，列表里不存在"可被改写的指纹字段"。"""
        return derive_fingerprint(self.public_key)


class TrustedUserList:
    """本地信任列表：纯本地决策，不同步到任何服务器。

    **存储的是公钥，不是指纹。** 指纹只是公钥的展示形式，随取随算。
    这样即使有人手工编辑 ``trusted_users.json``，也无法造出一条
    "指纹 A、公钥 B" 的错位记录——载入时会当场发现并丢弃。
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_TRUST_LIST
        self._users: dict[str, TrustedUser] = {}  # key: 由公钥推导的指纹
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            LOGGER.warning("信任列表解析失败，按空列表处理: %s（%s）", self.path, exc)
            return
        version = int(data.get("schema_version", 1) or 1)
        for item in data.get("users", []):
            encoded = str(item.get("public_key", ""))
            declared = str(item.get("key_fingerprint", "")).strip().lower()
            if not encoded:
                # schema v1 只存指纹字符串，无公钥可校验 —— 无法证明这条记录
                # 对应哪把密钥，一律丢弃（硬断，不做兼容）。
                LOGGER.error(
                    "信任条目缺少 public_key，已丢弃（用户 %s / 指纹 %s）。"
                    "这是 v%d→v%d 的破坏性变更：请重新信任该创作者，"
                    "新记录会绑定公钥本身而非一串可伪造的指纹。",
                    item.get("username", "?"),
                    declared or "?",
                    version,
                    TRUST_LIST_SCHEMA_VERSION,
                )
                continue
            try:
                public_key = base64.b64decode(encoded, validate=True)
                user = TrustedUser(
                    username=str(item.get("username", "?")),
                    public_key=public_key,
                    trusted_at=str(item.get("trusted_at", "")),
                    source=str(item.get("source", "manual")),
                    scope=str(item.get("scope", "author")),
                    plugin_ids=tuple(str(value) for value in item.get("plugin_ids", [])),
                )
            except (ValueError, TypeError, IdentityError) as exc:
                LOGGER.error("信任条目公钥非法，已丢弃（%s）：%s", item.get("username", "?"), exc)
                continue
            if declared and declared != user.key_fingerprint:
                LOGGER.error(
                    "信任条目指纹与公钥不符，已丢弃：声明 %s，公钥实际 %s（文件疑似被篡改）",
                    declared,
                    user.key_fingerprint,
                )
                continue
            self._users[user.key_fingerprint] = user

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "schema_version": TRUST_LIST_SCHEMA_VERSION,
            "fingerprint_algorithm": FINGERPRINT_ALGORITHM,
            "users": [
                {
                    "username": user.username,
                    "public_key": base64.b64encode(user.public_key).decode("ascii"),
                    # 冗余写出便于人工核对；载入时以公钥为准，本字段仅做一致性校验
                    "key_fingerprint": user.key_fingerprint,
                    "trusted_at": user.trusted_at,
                    "source": user.source,
                    "scope": user.scope,
                    "plugin_ids": list(user.plugin_ids),
                }
                for user in sorted(self._users.values(), key=lambda u: u.key_fingerprint)
            ],
        }
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def contains(self, fingerprint: str) -> bool:
        return fingerprint in self._users

    def contains_key(self, public_key: bytes, *, plugin_id: str | None = None) -> bool:
        """按公钥判定信任（推荐入口）：调用方连指纹字符串都不必经手。"""
        try:
            user = self._users.get(derive_fingerprint(public_key))
        except IdentityError:
            return False
        if user is None:
            return False
        if user.scope == "author":
            return True
        return bool(plugin_id) and plugin_id in user.plugin_ids

    def add(
        self,
        creator: CreatorIdentity,
        *,
        source: str = "manual",
        path_hint: str = "",
        scope: str = "author",
        plugin_id: str | None = None,
    ) -> bool:
        # creator.key_fingerprint 是公钥的纯函数，构造 CreatorIdentity 时已校验公钥合法
        fingerprint = creator.key_fingerprint
        if scope not in ("author", "plugin"):
            raise ValueError(f"不支持的信任范围: {scope}")
        if scope == "plugin" and not plugin_id:
            raise ValueError("插件级信任必须提供 plugin_id")
        existing = self._users.get(fingerprint)
        if existing is not None:
            if existing.scope == "author":
                return False
            plugin_ids = set(existing.plugin_ids)
            if scope == "plugin" and plugin_id in plugin_ids:
                return False
            if scope == "author":
                plugin_ids.clear()
            elif plugin_id:
                plugin_ids.add(plugin_id)
        else:
            plugin_ids = {plugin_id} if plugin_id else set()
        self._users[fingerprint] = TrustedUser(
            username=creator.username,
            public_key=creator.public_key,
            trusted_at=datetime.now(UTC).isoformat(timespec="seconds"),
            source=source,
            scope=scope,
            plugin_ids=tuple(sorted(plugin_ids)),
        )
        self._save()
        LOGGER.info("已信任创作者 %s（指纹 %s）%s", creator.username, fingerprint, path_hint)
        return True

    def revoke(self, fingerprint: str) -> bool:
        removed = self._users.pop(fingerprint, None)
        if removed is not None:
            self._save()
        return removed is not None

    def list_users(self) -> list[TrustedUser]:
        return sorted(self._users.values(), key=lambda u: u.trusted_at)


def _load_creator_identity(plugin_dir: Path) -> CreatorIdentity | None:
    path = plugin_dir / "creator.identity"
    if not path.is_file():
        return None
    try:
        return CreatorIdentity.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except FingerprintMismatchError as exc:
        # 指纹与公钥对不上不是"格式坏了"，是有人在冒充别人 —— 按安全事件记录
        LOGGER.error("拒绝加载：creator.identity 身份伪造嫌疑 %s（%s）", path, exc)
        return None
    except (json.JSONDecodeError, KeyError, ValueError) as exc:
        LOGGER.warning("creator.identity 解析失败: %s（%s）", path, exc)
        return None


def _verify_sig_file(plugin_bytes: bytes, sig_path: Path, public_key: Any) -> bool:
    if not sig_path.is_file():
        return False
    try:
        public_key.verify(sig_path.read_bytes(), plugin_bytes)
    except Exception:  # noqa: BLE001 - 验签失败即视为不可信
        return False
    return True


def verify_plugin_trust(
    plugin_dir: Path,
    trust_source: str,
    trusted: TrustedUserList,
    *,
    plugin_bytes: bytes | None = None,
    extra_trust_sources: Sequence[str] = (),
) -> TrustDecision:
    """评估插件目录的信任等级（fail-closed：任何签名验证失败都降级）。

    ``plugin_bytes``：调用方已读好的 plugin.py 内容。传入后**不再读盘**，
    验签基于这份字节并把同一份字节放进 ``verified_bytes`` 返回——加载器
    据此执行，验签与执行之间的 TOCTOU 窗口即被关闭（审查报告 S49）。

    信任根未配置时跳过维护者层级，但仍评估创作者层级——创作者公钥在
    ``creator.identity`` 内自带，不依赖信任根，因此本地插件在无信任根
    环境下也能完成身份验证与作者展示。

    ``extra_trust_sources``（对应配置 ``plugins.trust_roots``）：**额外**的
    维护者信任根，用于「企业私有市场 / 自建根」场景。语义是**并集**而不是
    替换 —— 主信任根始终参与评估，额外根只会**增加**可被信任的维护者。

    ★ 2026-11-29 接线：这个配置键此前零读取点（声明了「额外信任根公钥列表」，
    但没有任何代码消费它）。把它接上而不是删掉，是因为它对应的场景真实存在
    （自建市场用自己的根签名），而删键会让用户以为「本应用不支持私有市场」。
    额外根解析失败时**逐条告警并跳过**，不 fail-closed —— 与主根不同：主根
    失败意味着「整个市场层级不可用」，而额外根只是「某个自建源不可用」，
    不应该因此拒载主根签名的插件。
    """
    plugin_path = plugin_dir / "plugin.py"
    if not plugin_path.is_file():
        return TrustDecision(TrustLevel.Unsigned, "缺少 plugin.py")

    if plugin_bytes is None:
        plugin_bytes = plugin_path.read_bytes()

    plugin_id = plugin_dir.name
    package_manifest = plugin_dir / "package.manifest.json"
    if package_manifest.is_file():
        try:
            package_data = json.loads(package_manifest.read_text(encoding="utf-8"))
            plugin_id = str(package_data.get("package_id") or plugin_id)
        except (OSError, UnicodeError, json.JSONDecodeError):
            pass

    # 层级 1：维护者签名（信任根验证）
    trust_root = None
    if trust_source:
        try:
            trust_root = signing.load_public_key(trust_source)
        except (ValueError, TypeError, OSError) as exc:
            # 静默降级会让 MaintainerSigned 层级凭空消失，且调用方无从察觉（S51）。
            # 这里必须留下可诊断痕迹，并通过 trust_root_available 向上传递事实。
            LOGGER.error(
                "信任根加载失败，维护者签名层级未被评估: %s（%s）。"
                "要求市场级签名的调用方应据此拒绝加载。",
                trust_source,
                exc,
            )
            trust_root = None
    root_ok = trust_root is not None
    if trust_root is not None:
        sig_path = plugin_dir / "plugin.py.sig"
        if _verify_sig_file(plugin_bytes, sig_path, trust_root):
            return TrustDecision(
                TrustLevel.MaintainerSigned,
                "plugin.py.sig 通过信任根验签",
                verified_bytes=plugin_bytes,
                trust_root_available=root_ok,
                maintainer_public_key=trust_root.public_bytes_raw(),
            )
        # B01-007：区分「签名不存在」vs「验签失败」——不静默落创作者轨
        if not sig_path.is_file():
            LOGGER.info("维护者签名文件不存在，检查创作者签名: %s", plugin_dir)
        else:
            LOGGER.warning("维护者签名验签失败，检查创作者签名: %s", plugin_dir)

    # 层级 1b：**额外**信任根（plugins.trust_roots；企业私有市场 / 自建根）
    #
    # 与主根的区别只在失败策略：主根加载失败 ⇒ 整个维护者层级不可用（告警 +
    # trust_root_available=False，市场来源会被拒）；额外根失败 ⇒ **逐条跳过**，
    # 因为那只是某一个自建源不可用，不该拖垮主根签名插件的加载。
    if extra_trust_sources:
        sig_path = plugin_dir / "plugin.py.sig"
        for extra_source in extra_trust_sources:
            if not extra_source:
                continue
            try:
                extra_root = signing.load_public_key(extra_source)
            except (ValueError, TypeError, OSError) as exc:
                LOGGER.warning(
                    "额外信任根加载失败，跳过: %s（%s）", extra_source, exc
                )
                continue
            if _verify_sig_file(plugin_bytes, sig_path, extra_root):
                return TrustDecision(
                    TrustLevel.MaintainerSigned,
                    f"plugin.py.sig 通过额外信任根验签（{extra_source}）",
                    verified_bytes=plugin_bytes,
                    trust_root_available=True,
                    maintainer_public_key=extra_root.public_bytes_raw(),
                )

    # 层级 2：创作者签名 + 信任列表（不依赖信任根）
    creator = _load_creator_identity(plugin_dir)
    if creator is not None:
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PublicKey as _Public,
            )

            public_key = _Public.from_public_bytes(creator.public_key)
        except Exception:  # noqa: BLE001
            return TrustDecision(
                TrustLevel.Unsigned, "creator.identity 公钥非法", trust_root_available=root_ok
            )
        if _verify_sig_file(plugin_bytes, plugin_dir / "creator.sig", public_key):
            # 关键：用来验签的公钥与用来查信任列表的公钥是**同一个对象**，
            # 指纹由它现场推导。包里自称的指纹在 from_dict 阶段已被比对并丢弃，
            # 攻击者无法再用「自己的私钥 + 别人的指纹」冒名过关（B1）。
            if trusted.contains_key(creator.public_key, plugin_id=plugin_id):
                return TrustDecision(
                    TrustLevel.CreatorTrusted,
                    "创作者签名有效且公钥在信任列表",
                    creator,
                    verified_bytes=plugin_bytes,
                    trust_root_available=root_ok,
                )
            return TrustDecision(
                TrustLevel.CreatorUntrusted,
                "创作者签名有效但未在信任列表",
                creator,
                verified_bytes=plugin_bytes,
                trust_root_available=root_ok,
            )
        return TrustDecision(
            TrustLevel.Unsigned, "creator.sig 验证失败", trust_root_available=root_ok
        )

    if trust_root is None:
        return TrustDecision(
            TrustLevel.Unsigned,
            "无有效签名（未配置信任根，且无创作者身份）",
            trust_root_available=False,
        )
    return TrustDecision(TrustLevel.Unsigned, "无有效签名", trust_root_available=True)


def load_decision(decision: TrustDecision) -> tuple[bool, str]:
    """把信任评估映射为加载决策。"""
    if decision.level in (TrustLevel.MaintainerSigned, TrustLevel.CreatorTrusted):
        return True, decision.reason
    if decision.level == TrustLevel.CreatorUntrusted:
        # B01-008：显式检查替代 assert——python -O 下 assert 会被移除，避免
        # NoneType 崩溃掩盖契约违反（信任评估逻辑缺陷应被明确暴露）。
        if decision.creator is None:
            raise RuntimeError("CreatorUntrusted 决策必须携带 creator，信任评估逻辑存在缺陷")
        return False, (
            f"插件作者：{decision.creator.username}，公钥指纹：{decision.creator.key_fingerprint}。"
            "该插件未经市场审核，可通过信任命令授权后加载。"
        )
    return False, decision.reason
