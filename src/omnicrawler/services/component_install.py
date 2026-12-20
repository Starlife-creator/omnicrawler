"""组件 recipe 安装的宿主入口：CLI + 下载器接线。

## 为什么需要这层

`services/component_recipe.py` 已经把装配引擎写完整了（哈希校验、平台/ABI
兼容性、两阶段落盘、zip-slip 防护），但它的 `install_from_recipe()` 要求
**调用方注入 downloader**——设计上刻意不内置网络出口。

实测：该函数此前**只有单元测试在用**，没有任何生产入口。本模块把它接上：

```
CLI:  omnicrawler components install-recipe <recipe.json>
       └─ 用 market_client 的受控出站下载
```

## 为什么下载器必须复用 `market_client`

市场的资源入口已处理三件本模块不该重复实现的事：

1. **fail-closed**：`egress=None` 时直接 `PolicyBlockedError`，不裸 urlopen；
2. **审计与预算**：`egress.request(..., purpose="plugin")` 过同一条出口；
3. **重定向安全**：`SafeRedirectHandler` 不跟随任意跳转。

自己写一个 `urllib.urlopen` 是**绕过安全边界**，不做。

## 与整包 zip 的关系

两种组件安装方式并存，语义不同：

| 方式 | 字节来源 | 大小 | 用途 |
|---|---|---|---|
| 整包 zip（`ComponentManager.install`） | 用户手工下载的本地文件 | 大（含二进制） | 离线/内网分发 |
| recipe（本模块） | **上游 URL**，本地组装 | **小**（只有几十 KB 声明） | 市场分发 |

市场只托管 recipe——这正是维护者 2026-11-18 确认的分工：
「**下载从上游拉，需要组装就在本地组装，本项目只维护组装方式。**」
"""

from __future__ import annotations

import json
import math
import re
import tarfile
import zipfile
from http.client import HTTPResponse
from pathlib import Path
from typing import Any, cast
from urllib.error import HTTPError
from uuid import uuid4

from ..core.errors import PolicyBlockedError, ResponseTooLargeError, TaskQuotaExhaustedError
from ..core.utils import atomic_write
from .component_market_receipts import (
    _OWNER,
    ARTICLE_WHEEL_LOCK_FIELD,
    RecipeInstallError,
    _installed_receipt,
    _linked,
    _market_paths,
    _require_absent,
    article_wheel_lock_sha256,
)
from .component_market_receipts import list_catalog_installs as list_catalog_installs
from .component_recipe import (
    RecipeError,
    check_compatibility,
    component_kind,
    infer_artifact_format,
    install_from_recipe,
    load_recipe,
    recipe_digest,
    recipe_directory_name,
    validate_recipe,
)
from .component_registry import registry_lock, safe_identifier

#: Wait for another project's first build of the same assembly (large models
#: legitimately download longer than the short registry-lock default).
_SHARED_BUILD_WAIT_SECONDS = 900.0


def _copy_pinned_wheel(url: str, destination: Path, *, expected: int, egress: Any) -> None:
    """Copy only the signed body to staging, without buffering a whole wheel."""
    from ..plugins.market_client import _open_resource

    try:
        with _open_resource(url, egress=egress) as stream:
            response = cast(HTTPResponse, stream)
            lengths = response.headers.get_all("Content-Length")
            framed = lengths is not None
            if response.status != 200:
                raise RecipeInstallError("锁定 wheel 需要完整 HTTP 200 响应")
            if framed and (lengths != [str(expected)] or response.chunked):
                raise RecipeInstallError("锁定 wheel 的 Content-Length 与配方声明大小不一致")
            # For EOF/chunk-framed bodies, reserve one extra byte to prove that
            # the remote body actually ends at the exact signed size.
            maximum = max(1, expected if framed else expected + 1)
            with egress.body_grant(
                maximum, length=expected if framed else None, url=response.geturl()
            ) as ticket:
                seen = 0
                with destination.open("xb") as output:
                    while seen < ticket.limit:
                        block = response.read(min(1024 * 1024, ticket.limit - seen))
                        if not block:
                            break
                        seen += len(block)
                        if seen > expected:
                            raise ResponseTooLargeError("锁定 wheel 响应超过配方声明大小")
                        output.write(block)
                # An interrupted read never settles here; the broker accounts
                # for its reserved bytes conservatively.
                ticket.consumed = seen
                if not framed and seen == ticket.limit:
                    raise TaskQuotaExhaustedError("网络流量预算不足以验证锁定 wheel 已完整结束")
                if seen != expected:
                    raise RecipeInstallError("锁定 wheel 响应短于配方声明大小")
    except HTTPError as error:
        error.close()
        raise


def _pinned_wheel_sizes(recipe: dict[str, Any]) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for artifact in check_compatibility(recipe):
        if (
            str(artifact.get("source") or "remote").lower() == "builtin"
            or infer_artifact_format(artifact) != "whl"
            or (size := artifact.get("size")) is None
        ):
            continue
        if sizes.setdefault(artifact["url"], size) != size:
            raise RecipeError("同一锁定 wheel 的配方声明大小不一致")
    return sizes


def default_downloader(egress: Any = None, *, wheel_sizes: dict[str, int] | None = None):
    """返回一个 ``(url, dest) -> None`` 下载器，走受控出站。

    :param egress: 出口策略。**必须显式提供**；为 None 时
        `market_client._read` 会 fail-closed 抛 `PolicyBlockedError`。
        这不是缺陷而是设计——把它透传上来，让调用方看到真实原因。
    """

    def _download(url: str, destination: Path) -> None:
        from ..plugins.market_client import _read

        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            expected = (wheel_sizes or {}).get(url)
            if expected is not None:
                _copy_pinned_wheel(url, destination, expected=expected, egress=egress)
                return
            payload = _read(url, egress=egress)
        except PolicyBlockedError as exc:
            raise RecipeInstallError(
                f"组件下载被出口策略阻止：{exc}（提示：{getattr(exc, 'suggestion', '')}）"
            ) from exc
        destination.write_bytes(payload)

    return _download


def install_recipe_file(
    recipe_path: str | Path,
    component_root: str | Path,
    *,
    egress: Any = None,
    downloader: Any = None,
    work_dir: str | Path | None = None,
) -> dict[str, Any]:
    """从 recipe 文件安装组件，返回装配摘要。

    与 `component_recipe.install_from_recipe` 的区别：本函数负责
    **文件加载 + 下载器接线 + 错误翻译**，让 CLI/GUI 只调一处。

    摘要里额外带 `recipe_digest`——市场侧可用它做"装的是不是审查过的那份 recipe"。
    """
    path = Path(recipe_path)
    if not path.is_file():
        raise RecipeInstallError(f"recipe 文件不存在：{path}")

    try:
        recipe = load_recipe(path)
    except RecipeError as exc:
        raise RecipeInstallError(f"recipe 校验失败：{exc}") from exc

    result = _install_recipe(
        recipe,
        component_root,
        egress=egress,
        downloader=downloader,
        work_dir=work_dir,
    )
    result["recipe_file"] = str(path)
    return result


def install_catalog_recipe(
    source: str,
    recipe_file: str,
    expected_digest: str,
    component_root: str | Path,
    *,
    egress: Any = None,
    downloader: Any = None,
    expected_id: str | None = None,
    expected_version: str | None = None,
    shared_store: str | Path | None = None,
) -> dict[str, Any]:
    """装配来自已验证市场条目的 recipe，下载构件前先核对配方摘要。"""
    from ..plugins.market_client import fetch_resource
    from ..security.paths import require_workspace_path

    if not source or not re.fullmatch(r"components/(?:[A-Za-z0-9_.-]+/)+recipe\.json", recipe_file):
        raise RecipeInstallError("市场条目的 recipe 路径无效")
    if any(part in {".", ".."} for part in recipe_file.split("/")):
        raise RecipeInstallError("市场条目的 recipe 路径越界")
    if not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        raise RecipeInstallError("市场条目缺少有效的 recipe 摘要")
    if not source.startswith(("https://", "http://")):
        require_workspace_path(recipe_file, root=source, what="组件 recipe")

    try:
        raw = fetch_resource(source, recipe_file, egress=egress)
        recipe = json.loads(raw)
        if not isinstance(recipe, dict) or recipe_digest(recipe) != expected_digest:
            raise RecipeInstallError("recipe 摘要与已签名市场目录不一致")
        validate_recipe(recipe)
    except (OSError, UnicodeError, json.JSONDecodeError, RecipeError) as exc:
        raise RecipeInstallError(f"无法读取市场 recipe：{exc}") from exc

    component_id = safe_identifier(recipe_file.split("/")[-2])
    version = safe_identifier(recipe["version"])
    if (
        (recipe.get("id") is not None and recipe["id"] != component_id)
        or (expected_id is not None and expected_id != component_id)
        or (expected_version is not None and expected_version != version)
    ):
        raise RecipeInstallError("所选市场条目的 ID 或版本与配方不一致")
    root, store = _market_paths(component_root)
    from .component_market_receipts import _revocation_info

    revoked = _revocation_info(root, store, component_id, version)
    if revoked is not None:
        raise RecipeInstallError("该组件版本已被撤销，不能重新安装；撤销持久有效")
    if shared_store is not None:
        return _install_shared_catalog_recipe(
            shared_store,
            root,
            store,
            recipe,
            component_id,
            version,
            expected_digest,
            egress=egress,
            downloader=downloader,
            recipe_file=recipe_file,
        )
    target = root / recipe_directory_name(component_id, version)
    _require_absent(target)
    token = uuid4().hex
    receipt = {
        "schema": 1,
        "receipt_id": token,
        "id": component_id,
        "name": recipe["name"],
        "version": version,
        "recipe_digest": expected_digest,
    }
    if component_id == "extract-article":
        try:
            receipt[ARTICLE_WHEEL_LOCK_FIELD] = article_wheel_lock_sha256(
                expected_digest,
                check_compatibility(recipe),
            )
            receipt["schema"] = 2
        except RecipeError as exc:
            raise RecipeInstallError(f"正文组件项目依赖锁无效：{exc}") from exc

    def publish(assembled: Path, destination: Path) -> None:
        if destination != target or _linked(assembled / _OWNER):
            raise RecipeInstallError("组件装配目录无效")
        _require_absent(assembled / _OWNER)
        _market_paths(root)  # Recheck after a potentially long download.
        store.mkdir(exist_ok=True)
        with registry_lock(store):
            # A revocation may land while bytes are downloading. Recheck under
            # the same lock as publication so a revoked id/version cannot be
            # resurrected by a racing install.
            from .component_market_receipts import _revocation_info

            if _revocation_info(root, store, component_id, version) is not None:
                raise RecipeInstallError("该组件版本已被撤销，不能重新安装；撤销持久有效")
            _require_absent(target)
            # Exclusive mkdir does not overwrite even an empty user directory.
            # The host receipt and owner marker are both required to list/remove.
            # An interrupted publication is never adopted on the next refresh.
            atomic_write(store / f"{token}.json", json.dumps(receipt, ensure_ascii=False).encode())
            destination.mkdir()
            for item in assembled.iterdir():
                item.rename(destination / item.name)
            with (destination / _OWNER).open("x", encoding="ascii") as marker:
                marker.write(token)

    result = _install_recipe(
        recipe, root, egress=egress, downloader=downloader, catalog_id=component_id, publish=publish
    )
    result["receipt_id"] = token
    result["recipe_file"] = recipe_file
    return result


def _install_shared_catalog_recipe(
    shared_store: str | Path,
    root: Path,
    store: Path,
    recipe: dict[str, Any],
    component_id: str,
    version: str,
    expected_digest: str,
    *,
    egress: Any = None,
    downloader: Any = None,
    recipe_file: str = "",
) -> dict[str, Any]:
    """Install a shared schema3 component; only same-assembly builds serialize."""
    import shutil

    from .component_market_receipts import _revocation_info
    from .component_shared_store import (
        _atomic,
        _project_key,
        component_assembly_key,
        create_component_store,
        ensure_shared_blob,
        pending_lease_payload,
        tree_digest,
        verify_assembly,
    )

    shared = create_component_store(shared_store)
    if downloader is None:
        from ..plugins.market_client import _open_resource

        selected = check_compatibility(recipe)

        def shared_downloader(url: str, destination: Path) -> None:
            index = int(destination.stem.rsplit("-", 1)[-1])
            blob = ensure_shared_blob(
                shared,
                selected[index],
                url=url,
                opener=lambda target, headers=None: _open_resource(target, egress=egress, headers=headers),
            )
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(blob, destination)

        downloader = shared_downloader
    key = component_assembly_key(recipe, catalog_id=component_id)
    lock_root = shared.root / "locks" / key
    lock_root.mkdir(parents=True, exist_ok=True)
    import time
    from contextlib import ExitStack

    from ..core.file_lock import FileLockBusyError

    with ExitStack() as stack:
        deadline = time.monotonic() + _SHARED_BUILD_WAIT_SECONDS
        while True:
            try:
                stack.enter_context(registry_lock(lock_root, timeout=0.25))
                break
            except FileLockBusyError as exc:
                if time.monotonic() >= deadline:
                    raise RecipeInstallError("共享装配正由其他项目安装，等待超时；请稍后重试") from exc
                time.sleep(0.05)
        pending_ids: list[str] = []

        def _protect_published(tree_path: Path | None) -> None:
            """Called under the shared-root lock: GC must keep this tree until ref exists."""
            if tree_path is None:
                return
            lease_id, payload = pending_lease_payload(shared, key)
            _atomic(shared.root / "leases" / f"{lease_id}.json", payload)
            pending_ids.append(lease_id)

        with registry_lock(shared.root):
            tree = verify_assembly(shared, key)
            if tree is not None:
                _protect_published(tree)
        if tree is None:
            destination = shared.root / "assemblies" / key / "tree"
            if destination.exists() or destination.parent.exists():
                raise RecipeInstallError("共享装配目录存在但摘要/清单无效，不自动覆盖")
            tmp_root = shared.root / "tmp" / uuid4().hex
            tmp_dest = tmp_root / "tree"
            tmp_dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                _install_recipe(
                    recipe,
                    shared.root,
                    egress=egress,
                    downloader=downloader,
                    work_dir=shared.root / "tmp",
                    catalog_id=component_id,
                    destination=tmp_dest,
                    publish=lambda assembled, target: assembled.replace(target),
                )
                digest = tree_digest(tmp_dest)
                manifest = {
                    "schema": 1,
                    "store_id": shared.store_id,
                    "assembly_key": key,
                    "tree_sha256": digest,
                    "name": recipe["name"],
                    "version": version,
                    "recipe_digest": expected_digest,
                }
                # Shared metadata lock only spans the atomic publish, never network IO.
                with registry_lock(shared.root):
                    if verify_assembly(shared, key) is None:
                        if destination.parent.exists():
                            raise RecipeInstallError("共享装配目录存在但摘要/清单无效，不自动覆盖")
                        destination.parent.mkdir(parents=True)
                        tmp_dest.rename(destination)
                        atomic_write(
                            destination.parent / "manifest.json",
                            json.dumps(manifest, ensure_ascii=False).encode(),
                        )
                    tree = verify_assembly(shared, key)
                    if tree is None:
                        raise RecipeInstallError("共享装配发布后校验失败")
                    _protect_published(tree)
            finally:
                shutil.rmtree(tmp_root, ignore_errors=True)
        try:
            token = uuid4().hex
            receipt: dict[str, Any] = {
                "schema": 3,
                "receipt_id": token,
                "id": component_id,
                "name": recipe["name"],
                "version": version,
                "recipe_digest": expected_digest,
                "store_id": shared.store_id,
                "assembly_key": key,
                "tree_sha256": tree_digest(tree),
            }
            if component_id == "extract-article":
                try:
                    receipt[ARTICLE_WHEEL_LOCK_FIELD] = article_wheel_lock_sha256(
                        expected_digest, check_compatibility(recipe)
                    )
                except RecipeError as exc:
                    raise RecipeInstallError(f"正文组件项目依赖锁无效：{exc}") from exc
            root.mkdir(parents=True, exist_ok=True)
            store.mkdir(exist_ok=True)
            atomic_write(
                store / "shared-store.json",
                json.dumps(
                    {"schema": 1, "store_id": shared.store_id, "root": str(shared.root)}, ensure_ascii=False
                ).encode(),
            )
            # Project lock then shared lock, same order as uninstall/GC. Revoke, ref
            # and project receipt publish together as one terminal action.
            with registry_lock(store):
                if _revocation_info(root, store, component_id, version) is not None:
                    raise RecipeInstallError("该组件版本已被撤销，不能重新安装；撤销持久有效")
                with registry_lock(shared.root):
                    if verify_assembly(shared, key) is None:
                        raise RecipeInstallError("共享装配缺失或摘要不符")
                    ref = {
                        "schema": 1,
                        "store_id": shared.store_id,
                        "project_key": _project_key(root),
                        "project_root": str(root),
                        "receipt_id": token,
                        "id": component_id,
                        "version": version,
                        "recipe_digest": expected_digest,
                        "assembly_key": key,
                    }
                    _atomic(shared.root / "refs" / _project_key(root) / f"{token}.json", ref)
                atomic_write(store / f"{token}.json", json.dumps(receipt, ensure_ascii=False).encode())
        finally:
            if pending_ids:
                with registry_lock(shared.root):
                    for lease_id in pending_ids:
                        try:
                            (shared.root / "leases" / f"{lease_id}.json").unlink()
                        except FileNotFoundError:
                            pass

    return {
        "name": recipe["name"],
        "version": version,
        "path": str(tree),
        "recipe_digest": expected_digest,
        "receipt_id": token,
        "recipe_file": recipe_file,
        "shared": True,
        "store_id": shared.store_id,
        "assembly_key": key,
    }


def uninstall_catalog_recipe(
    component_root: str | Path, receipt_id: str, expected_digest: str, *, confirmed: bool = False
) -> dict[str, Any]:
    """Deactivate exactly the reviewed market install. Never recursively delete user data."""
    root, store = _market_paths(component_root)
    if not confirmed or not store.is_dir():
        raise RecipeInstallError("请先读取并确认要卸载的市场组件")
    with registry_lock(store):
        info = _installed_receipt(root, store, receipt_id)
        if not info or info["recipe_digest"] != expected_digest:
            raise RecipeInstallError("组件安装凭据已变化，未卸载；请刷新列表")
        if info.get("schema") == 3:
            from .component_registry import read_document

            pointer = read_document(store / "shared-store.json")
            from .component_shared_store import collect_garbage, open_component_store, release_reference

            shared = open_component_store(Path(str(pointer.get("root", ""))))
            record = store / f"{receipt_id}.json"
            release_reference(shared, root, receipt_id)
            if record.is_file():
                record.unlink()
            gc = collect_garbage(shared)
            return {
                "name": info["name"],
                "version": info["version"],
                "recoverable_from": "",
                "shared": True,
                "gc": gc,
            }
        retained = store / f"{receipt_id}.removed"
        _require_absent(retained)
        Path(info["path"]).rename(retained)
        return {"name": info["name"], "version": info["version"], "recoverable_from": str(retained)}


def default_shared_component_store_root() -> Path:
    """Resolve the opt-in shared store root (wiring point for the K56 GUI path)."""
    from .component_shared_store import default_component_store_root

    return default_component_store_root()


def _install_recipe(
    recipe: dict[str, Any],
    component_root: str | Path,
    *,
    egress: Any = None,
    downloader: Any = None,
    work_dir: str | Path | None = None,
    catalog_id: str | None = None,
    publish: Any = None,
    destination: Path | None = None,
) -> dict[str, Any]:
    digest = recipe_digest(recipe)

    # **必须先把安装根建出来**：`install_from_recipe` 用
    # `tempfile.TemporaryDirectory(dir=component_root)` 做暂存区，
    # 目录不存在会抛 FileNotFoundError，看起来像"哈希校验失败"的假象
    # （实测踩到：错误信息指向 `.recipe-xxxx` 而不是哈希不符）。
    root = Path(component_root)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RecipeInstallError(f"无法创建组件安装根目录 {root}：{exc}") from exc

    try:
        engine = downloader
        if engine is None:
            sizes = (
                _pinned_wheel_sizes(recipe) if catalog_id and component_kind(recipe) == "wheel-pack" else None
            )
            engine = default_downloader(egress, wheel_sizes=sizes)
        summary = install_from_recipe(
            recipe,
            root,
            downloader=engine,
            work_dir=Path(work_dir) if work_dir else None,
            catalog_id=catalog_id,
            publish=publish,
            destination=destination,
        )
    except RecipeError as exc:
        raise RecipeInstallError(f"组件装配失败：{exc}") from exc
    except (zipfile.BadZipFile, tarfile.TarError, EOFError) as exc:
        raise RecipeInstallError(f"组件装配失败：坏归档或截断输入：{exc}") from exc

    result = dict(summary) if isinstance(summary, dict) else {"summary": summary}
    # 引擎已返回 recipe_digest；仅在缺失时补算，避免覆盖它算出的值。
    result.setdefault("recipe_digest", digest)
    return result


#: 压缩比估算：`.whl` 是 ZIP，纯 Python 包几乎不压缩，原生扩展约 2×。
#:
#: 这是**估算**而不是实测：实测要解压全部构件（几百 MB），不该在
#: `inspect-recipe`（只读、秒级）里做。宁可给一个偏保守的数并标注是估算，
#: 也不要让用户以为「下载 322 MB 就只占 322 MB」。
_COMPRESSION_RATIO = 2


def _declared_raw_bytes(artifacts: list[dict[str, Any]]) -> int | None:
    """已声明的 raw 输入小计。未提供大小不能作为零字节。"""
    sizes = [int(a["size"]) for a in artifacts if a.get("format") == "raw" and a.get("size") is not None]
    return sum(sizes) if sizes else None


def estimate_installed_bytes(recipe: dict[str, Any], download_bytes: int) -> int:
    """估算解压后的磁盘占用。

    输入构件与总量必须来自同一平台。归档沿用原估算，取整不得低于
    已知 raw 文件的声明字节数。不是实测占用或剩余空间保证。
    """
    raw_bytes = _declared_raw_bytes(recipe.get("artifacts") or []) or 0
    wheel_bytes = max(0, download_bytes - raw_bytes)
    estimated = raw_bytes + wheel_bytes * _COMPRESSION_RATIO
    mib = 1024 * 1024
    return max(raw_bytes, (estimated // mib) * mib)


def format_bytes(value: int) -> str:
    """人类可读的字节数（MiB / GiB）。

    **向下取整，不四舍五入** —— 与 `commands/self_update._human_bytes` 同一条纪律：
    体积是用来判断「装不装得下 / 超没超限额」的读数，四舍五入会给出**乐观**答案。

    实测（2026-11-24）修复前：

    ```
    1_048_575 bytes（1 MiB - 1）-> "1 MiB"    # 说大了
    1_073_741_823 bytes（1 GiB - 1）-> "1024 MiB"  # 过不了单位切换，读数像另一个量级
    ```

    改为截断后：`1048575 -> "0 MiB"`（诚实：不到 1 MiB）；
    `GiB - 1 -> "1023 MiB"`（仍在 MiB 档，且不虚报）。
    """
    mib = 1024 * 1024
    if value >= 1024 * mib:
        return f"{math.floor(value / (1024 * mib) * 10) / 10:.1f} GiB"
    return f"{int(value) // mib} MiB"


def describe_recipe(recipe_path: str | Path) -> dict[str, Any]:
    """只读地描述一份 recipe（不下载、不落盘）。

    用于 `omnicrawler components inspect-recipe`——让用户在**下载之前**
    看到要拉哪些 URL、多大、什么哈希。
    """
    path = Path(recipe_path)
    if not path.is_file():
        raise RecipeInstallError(f"recipe 文件不存在：{path}")
    try:
        recipe = load_recipe(path)
    except RecipeError as exc:
        raise RecipeInstallError(f"recipe 校验失败：{exc}") from exc

    # 与 `install_from_recipe` 用**同一个**平台筛选：只列出本平台真要拉的构件。
    # 否则用户在 `inspect-recipe` 看到 3 个 URL、实际只拉 1 个，会以为漏装。
    from .component_recipe import check_compatibility

    try:
        selected = check_compatibility(recipe)
    except RecipeError as exc:
        raise RecipeInstallError(str(exc)) from exc

    artifacts = [
        {
            # 内置构件（`source: builtin`）没有 url，只有 builtin_path。
            # 早先这里硬取 item["url"]，`components install-recipe` 对
            # 浏览器内核直接 KeyError 崩掉（实测 2026-11-21）。
            "url": item.get("url") or "",
            "source": str(item.get("source") or "remote"),
            "builtin_path": item.get("builtin_path") or "",
            "sha256": item["sha256"],
            "size": item.get("size"),
            "extract_to": item.get("extract_to", ""),
        }
        for item in selected
    ]
    sizes = [int(a["size"]) for a in selected if a.get("size") is not None]
    total = sum(sizes) if len(sizes) == len(selected) else None
    raw_bytes = _declared_raw_bytes(selected)
    return {
        "name": recipe["name"],
        "version": recipe["version"],
        "description": recipe.get("description", ""),
        "platforms": recipe.get("platforms", []),
        "architectures": recipe.get("architectures", []),
        "entry": recipe.get("entry", {}),
        "artifacts": artifacts,
        # **下载量**（wheel 压缩后）。与下面的磁盘占用是两个不同的数。
        "declared_total_bytes": total,
        # **磁盘占用估算**（解压后）：`.whl` 是 ZIP，原生扩展压缩比约 2×。
        # 分开报是因为只给下载量会形成虚假安全感 ——
        # `ocr-paddle` 在 Linux 上下载 322 MB，解压后约 600–700 MB。
        "estimated_installed_bytes": (
            estimate_installed_bytes({"artifacts": selected}, total) if total is not None else None
        ),
        **({"declared_raw_bytes": raw_bytes} if raw_bytes is not None else {}),
        "recipe_digest": recipe_digest(recipe),
    }


def dumps_summary(summary: dict[str, Any]) -> str:
    """把装配摘要渲染成 CLI 文本。"""
    lines = [
        f"组件：{summary.get('name', '?')} {summary.get('version', '?')}",
        f"安装到：{summary.get('path', '?')}",
        f"入口：{summary.get('entry', '?')}",
        f"recipe 摘要：{summary.get('recipe_digest', '?')[:16]}…",
    ]
    return "\n".join(lines)


def summary_json(summary: dict[str, Any]) -> str:
    return json.dumps(summary, ensure_ascii=False, indent=2)


def components_size_summary(component_root: Path) -> dict[str, int | str]:
    """已装组件的**总占用**（按磁盘上的实际字节数统计）。

    维护者的要求是「不设上限，但要让用户看到总共占多少」。
    这里统计的是**真实磁盘占用**（不是下载量估算）—— 已装的东西可以直接量。
    """
    root = Path(component_root)
    total = 0
    count = 0
    if root.is_dir():
        for version_dir in root.iterdir():
            if not version_dir.is_dir():
                continue
            count += 1
            for path in version_dir.rglob("*"):
                try:
                    if path.is_file():
                        total += path.stat().st_size
                except OSError:
                    continue
    shared_paths: set[Path] = set()
    for info in list_catalog_installs(root):
        if info.get("schema") == 3:
            shared_paths.add(Path(info["path"]))
    shared_bytes = 0
    for tree in sorted(shared_paths):
        for path in tree.rglob("*"):
            try:
                if path.is_file():
                    shared_bytes += path.stat().st_size
            except OSError:
                continue
    return {
        "components": count,
        "installed_bytes": total,
        "shared_store_bytes": shared_bytes,
        "shared_assemblies": len(shared_paths),
        "human": format_bytes(total + shared_bytes),
    }
