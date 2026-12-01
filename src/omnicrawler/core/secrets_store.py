"""secrets_store：凭据加密存储基础设施（S2.2.1）。

AES-GCM 加密整包落盘，主密钥优先 OS keyring（keyring 包）；keyring 无可用后端
时自动 fallback 到用户密码派生（PBKDF2-HMAC-SHA256，密码取环境变量
``OMNICRAWL_MASTER_PASSWORD``），不抛未捕获异常。写入采用"临时文件 + 原子
rename"，中途崩溃不残留损坏文件。

文件格式（``FILE_MAGIC + nonce(12) + AESGCM-密文``，明文为 JSON 映射）：
    {key: base64(密文)}  -- 键名明文、值密文，二次掩码对零。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import threading
import types
from pathlib import Path
from typing import Any, Protocol

LOGGER = logging.getLogger(__name__)

# cryptography is an optional dependency (pyproject.toml → [security]).
# Lazy-import to allow importing secrets_store without cryptography installed
# (e.g. e2e CI where only html/pdf/browser/dev extras are present).
_cryptography_imported = False
hashes: Any  # placeholder for type-checkers; real binding set by _ensure_crypto()
AESGCM: Any
PBKDF2HMAC: Any


def _ensure_crypto() -> None:
    """Import cryptography primitives on first use; raise a clear error if missing."""
    global hashes, AESGCM, PBKDF2HMAC, _cryptography_imported  # noqa: PLW0603
    if _cryptography_imported:
        return
    try:
        from cryptography.hazmat.primitives import hashes as _hashes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM as _AESGCM
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC as _PBKDF2HMAC
    except ModuleNotFoundError as exc:
        raise SecretsStoreError(
            "需要安装 cryptography 才能使用凭据加密存储。"
            "请运行: pip install 'omnicrawler-platform[security]'"
        ) from exc
    hashes = _hashes
    AESGCM = _AESGCM
    PBKDF2HMAC = _PBKDF2HMAC
    _cryptography_imported = True

_UNSET = object()
_keyring: types.ModuleType | None | object = _UNSET


def _load_keyring() -> types.ModuleType | None:
    """按需加载 keyring（模块导入零开销；冷启动 GUI 不拉起 keyring 链≈197ms）。

    首次调用后缓存结果；keyring 未安装时返回 None（依赖可选）。
    """
    global _keyring
    if _keyring is _UNSET:
        try:
            import keyring as _keyring_module
        except ImportError:  # pragma: no cover - 无 keyring 时依赖可选
            _keyring = None
        else:
            _keyring = _keyring_module
    return _keyring  # type: ignore[return-value]


class _KeyringBackend(Protocol):
    """keyring 可用后端的最小接口（keyring.set_keyring 注入的 mock 也满足）。"""

    def get_password(self, service: str, username: str) -> str | None: ...

    def set_password(self, service: str, username: str, password: str) -> None: ...

SERVICE = "omnicrawler"
ACCOUNT = "secrets-master"
ENV_PASSWORD = "OMNICRAWL_MASTER_PASSWORD"
FILE_MAGIC = b"OMNICRWL-SECRETS-1\n"
# B05-001：v2 格式在文件头带随机盐（16 字节），旧 v1 无盐段用 DERIVE_SALT 派生。
FILE_MAGIC_V2 = b"OMNICRWL-SECRETS-2\n"
SALT_LENGTH = 16
#: ★ 2026-12-01：**这个值不能随手调大**。
#:
#: 文件格式是 ``FILE_MAGIC_V2 + salt + nonce + 密文`` —— 存了**盐**，但**没有存迭代次数**。
#: 解密时用的是**当前代码里的**这个常量。所以把它从 600_000 调到 1_200_000：
#:
#: * 新写的文件用 1_200_000 加密；
#: * 用户已有的旧文件仍按 1_200_000 解密 ⇒ **派生出的密钥不同 ⇒ 全部解不开**，
#:   表现为「凭据突然没了 / 密码错误」，而且**没有任何报错指向这里**。
#:
#: 要升级迭代次数必须先做格式迭代（把 iterations 写进文件头，或加 MAGIC_V3 + 迁移），
#: 不能只改这个数字。同类约束见 ``plugins/identity.py`` 的同名常量 —— 那边是另一套
#: 存储（身份私钥），两者**不需要相等**，但各自都受这条约束。
PBKDF2_ITERATIONS = 600_000
DERIVE_SALT = b"omnicrawler-secrets-v1"
KEY_LENGTH = 32


class SecretsStoreError(RuntimeError):
    """secrets 存储不可用（keyring 与密码派生均不可用、文件损坏等）。"""


#: PBKDF2 派生结果按 ``(password, salt)`` 记忆化。
#:
#: 为什么必须有这一层：``PBKDF2_ITERATIONS = 600_000`` 在本机实测**单次 74ms**，
#: 而 ``encrypt`` / ``decrypt`` 每次都要取主密钥。``CookieSession.save()`` 每次落盘
#: 都要构造 ``SecretsStore`` 并加密一次 —— 于是「存一次 cookie」的代价是 74ms。
#: 实测（2026-11-24）：6 线程 × 20 次保存 = 120 次派生 = **8.8 秒**，占该用例
#: 全部耗时的 95%。派生结果对同一 (password, salt) 恒定，缓存不改变任何语义。
#:
#: 缓存按密码字符串本身分键（而不是只按 salt）：改了 ``OMNICRAWL_MASTER_PASSWORD``
#: 就自然换一条缓存，不会用旧密钥去解新文件。
_DERIVED_KEY_CACHE: dict[tuple[str, bytes], bytes] = {}
_DERIVED_KEY_LOCK = threading.Lock()


def _derived_key(password: str, salt: bytes = DERIVE_SALT) -> bytes:
    cache_key = (password, bytes(salt))
    cached = _DERIVED_KEY_CACHE.get(cache_key)
    if cached is not None:
        return cached
    _ensure_crypto()
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=KEY_LENGTH, salt=salt, iterations=PBKDF2_ITERATIONS
    )
    # 同上：`cryptography` 可选 ⇒ 类型层面是 Any，用 `bytes(...)` 收窄（严格档不再靠 ignore）
    key = bytes(kdf.derive(password.encode("utf-8")))
    with _DERIVED_KEY_LOCK:
        # 并发首取时可能重复派生一次（代价 74ms），但不会写出不一致的值。
        _DERIVED_KEY_CACHE.setdefault(cache_key, key)
        return _DERIVED_KEY_CACHE[cache_key]


class SecretsStore:
    """加密凭据存储。``keyring_api`` 仅测试注入用，默认使用系统 keyring。"""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        keyring_api: _KeyringBackend | None = None,
    ) -> None:
        env_path = os.environ.get("OMNICRAWL_SECRET_STORE_PATH", "")
        self.path = (
            Path(path)
            if path
            else Path(env_path)
            if env_path
            else Path.home() / ".omnicrawler" / "secrets.bin"
        )
        # ★ 2026-11-25：**惰性**解析 keyring 后端，不在构造时导入。
        #
        # `import keyring` 实测 **238 ms**（它会拉起 jaraco.* 共 16 个模块）。
        # GUI 启动路径上 `_gui_app_config()` 每次都会 `SecretsStore()` —— 构造
        # 时同步导入就等于让窗口出现多等 238 ms。
        #
        # 但大多数启动路径根本用不到 keyring：
        #   * `OMNICRAWL_KEYRING_DISABLE` 已设 ⇒ 直接 None；
        #   * 设了 `OMNICRAWL_MASTER_PASSWORD` ⇒ 走密码派生，从不碰 keyring；
        #   * 只读配置、不读凭据。
        #
        # 所以改成：需要时（`_master_key` 第一次真的去问 keyring）才导入。
        # 语义完全不变 —— `self.keyring` 仍是 `模块 | None | 注入的 mock`，
        # 只是从 property 变成"第一次访问时算出来"。
        # ★ 优先级必须与改造前**逐字一致**（否则是语义回归）：
        #
        #     原先：None if DISABLE else (注入的 keyring_api 或 _load_keyring())
        #
        # 即 **DISABLE 压过注入**。我第一版写成「注入了就先解析」，
        # 结果 `test_session_crypto` 里每个 `_store()` 都新建一个空 FakeKeyring，
        # 第二个实例拿不到第一个写入的主密钥 ⇒ 解密失败。
        self._keyring_disabled = bool(os.environ.get("OMNICRAWL_KEYRING_DISABLE"))
        self._keyring_value = keyring_api
        self._keyring_loaded = keyring_api is not None
        self._cache: dict[str, bytes] | None = None
        # B05-003：加载/保存/增删改统一串行化，防多线程并发写盘竞态
        self._io_lock = threading.RLock()

    @property
    def keyring(self) -> Any:
        """keyring 后端：**惰性**解析，`OMNICRAWL_KEYRING_DISABLE` 压过一切注入。"""
        if self._keyring_disabled:
            return None
        if not self._keyring_loaded:
            self._keyring_value = _load_keyring()
            self._keyring_loaded = True
        return self._keyring_value

    @keyring.setter
    def keyring(self, value: Any) -> None:
        # 与改造前的实例属性赋值等价：显式赋值立即生效、解除 DISABLE。
        self._keyring_value = value
        self._keyring_loaded = True
        self._keyring_disabled = False

    # -- 密钥获取 ----------------------------------------------------------

    def _master_key(self, salt: bytes = DERIVE_SALT) -> bytes:
        """OS keyring 优先；失败时自动 fallback 密码派生，绝不抛未捕获异常。

        B05-001：密码派生使用文件头随机盐（新文件）或 DERIVE_SALT（旧 v1 兼容）。
        """
        if self.keyring is not None:
            try:
                encoded = self.keyring.get_password(SERVICE, ACCOUNT)
                if encoded:
                    return base64.b64decode(str(encoded).encode("ascii"))
                raw = secrets.token_bytes(KEY_LENGTH)
                new_encoded = base64.b64encode(raw).decode("ascii")
                self.keyring.set_password(SERVICE, ACCOUNT, new_encoded)
                if self.keyring.get_password(SERVICE, ACCOUNT) != new_encoded:
                    raise SecretsStoreError("keyring did not persist the master key")
                return raw
            except Exception as exc:
                # FINAL-D6：fallback 不再完全静默——keyring 可用性切换会导致
                # "同一文件换把钥匙"，后续解密失败时用户无从知道根因。留下线索。
                LOGGER.warning(
                    "keyring 主密钥读取失败（%s: %s），回落密码派生密钥；"
                    "若此后解密失败，根因大概率是 keyring 后端切换",
                    type(exc).__name__, exc,
                )
        return self._password_derived_key(salt)

    def _password_derived_key(self, salt: bytes) -> bytes:
        password = os.environ.get(ENV_PASSWORD)
        if not password:
            raise SecretsStoreError(
                f"系统 keyring 不可用且未设置环境变量 {ENV_PASSWORD}，无法安全存取凭据"
            )
        return _derived_key(password, salt=salt)

    # -- 存储读写 ----------------------------------------------------------

    def _load(self) -> dict[str, bytes]:
        with self._io_lock:
            if self._cache is not None:
                return self._cache
            _ensure_crypto()
            entries: dict[str, bytes] = {}
            if self.path.is_file():
                raw = self.path.read_bytes()
                if not (raw.startswith(FILE_MAGIC) or raw.startswith(FILE_MAGIC_V2)):
                    raise SecretsStoreError(f"secrets 文件格式损坏: {self.path}")
                key, nonce_offset = self._read_header(raw)
                nonce = raw[nonce_offset : nonce_offset + 12]
                ciphertext = raw[nonce_offset + 12 :]
                try:
                    plaintext = AESGCM(key).decrypt(nonce, ciphertext, FILE_MAGIC)
                except Exception as exc:
                    # FINAL-D6：列出两种可能根因，替代含糊的"密钥不匹配?"
                    raise SecretsStoreError(
                        f"secrets 文件解密失败: {self.path}。常见原因："
                        "① 系统凭据后端（keyring）不可用或已切换——存储时使用 "
                        "keyring 随机主密钥、本次运行回落到密码派生；"
                        f"② 环境变量 {ENV_PASSWORD} 与加密时不一致。"
                    ) from exc
                stored = json.loads(plaintext.decode("utf-8"))
                entries = {str(k): base64.b64decode(v) for k, v in stored.items()}
            self._cache = entries
            return entries

    def _read_header(self, raw: bytes) -> tuple[bytes, int]:
        """解析文件头，返回 (master_key, nonce 起始偏移)。

        v2：MAGIC_V2 + salt(16) + nonce + ciphertext
        v1：MAGIC + nonce + ciphertext（无盐段，用 DERIVE_SALT 派生）
        """
        if raw.startswith(FILE_MAGIC_V2):
            salt = raw[len(FILE_MAGIC_V2) : len(FILE_MAGIC_V2) + SALT_LENGTH]
            return self._master_key(salt), len(FILE_MAGIC_V2) + SALT_LENGTH
        return self._master_key(DERIVE_SALT), len(FILE_MAGIC)

    def _save(self) -> None:
        with self._io_lock:
            if self._cache is None:
                raise SecretsStoreError("内部状态错误: 缓存未加载，无法写盘")
            _ensure_crypto()
            cache = self._cache
            # B05-001：每次写盘使用新的随机盐，派生密钥与文件绑定
            salt = secrets.token_bytes(SALT_LENGTH)
            key = self._master_key(salt)
            plaintext = json.dumps(
                {k: base64.b64encode(v).decode("ascii") for k, v in cache.items()}
            ).encode("utf-8")
            nonce = secrets.token_bytes(12)
            ciphertext = AESGCM(key).encrypt(nonce, plaintext, FILE_MAGIC)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_bytes(FILE_MAGIC_V2 + salt + nonce + ciphertext)
            os.replace(tmp, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass  # Windows 无 POSIX 权限语义，靠 AES-GCM 兜底

    # -- API ---------------------------------------------------------------

    def get(self, key: str) -> str | None:
        value = self._load().get(key)
        return value.decode("utf-8") if value is not None else None

    def set(self, key: str, value: str) -> None:
        # B05-003：load+save 原子化，避免并发读写交错
        with self._io_lock:
            cache = self._load()
            cache[key] = value.encode("utf-8")
            self._save()

    def delete(self, key: str) -> bool:
        with self._io_lock:
            cache = self._load()
            if key not in cache:
                return False
            del cache[key]
            self._save()
            return True

    def keys(self) -> list[str]:
        return list(self._load())

    def has_plaintext_value(self) -> bool:
        """当前文件是否为明文/未加密状态（调试/自检用）。

        B05-002：原命名 contains_plaintext 有误导（易被理解为"包含明文值"），
        实际语义是"文件未经加密（magic 缺失或过短）"。
        """
        if not self.path.is_file():
            return False
        raw = self.path.read_bytes()
        return not (raw.startswith(FILE_MAGIC) or raw.startswith(FILE_MAGIC_V2))

    # -- 单 blob 加解密（供 cookie 等独立文件加密，S2.2.3） --------------------

    def encrypt(self, data: bytes) -> bytes:
        """加密任意字节流，返回自包含 blob（magic+nonce+密文）。"""
        _ensure_crypto()
        key = self._master_key()
        nonce = secrets.token_bytes(12)
        # `cryptography` 是可选依赖 ⇒ `AESGCM` 在类型层面是 Any：这里显式 `bytes(...)`
        # 收窄返回值（W6.3 把 core 纳入 mypy 严格档后不再靠 `type: ignore` 掩盖）。
        ciphertext = bytes(AESGCM(key).encrypt(nonce, data, FILE_MAGIC))
        return FILE_MAGIC + nonce + ciphertext

    def decrypt(self, blob: bytes) -> bytes:
        """解密 ``encrypt`` 产生的 blob。"""
        if not blob.startswith(FILE_MAGIC):
            raise SecretsStoreError("secrets blob 格式损坏")
        _ensure_crypto()
        key = self._master_key()
        nonce = blob[len(FILE_MAGIC) : len(FILE_MAGIC) + 12]
        ciphertext = blob[len(FILE_MAGIC) + 12 :]
        try:
            return bytes(AESGCM(key).decrypt(nonce, ciphertext, FILE_MAGIC))
        except Exception as exc:
            raise SecretsStoreError("secrets blob 解密失败（密钥不匹配?）") from exc
