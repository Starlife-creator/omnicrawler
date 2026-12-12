"""Runtime path helpers shared by source and frozen GUI builds."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)


def is_frozen() -> bool:
    """Return whether the application is running from a freezer bundle."""
    return bool(getattr(sys, "frozen", False))


def application_dir() -> Path:
    """Return the user-visible application directory."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[3]


#: 启动器用它告诉应用「安装根在哪」。必须有这条显式通道，见 `install_root()`。
INSTALL_ROOT_ENV = "OMNICRAWL_INSTALL_ROOT"

#: 版本化布局的目录名（`<安装根>/versions/<版本>/`）。
VERSIONS_DIRNAME = "versions"


def install_root() -> Path:
    """Return the **installation root** —— 长期存在的那个目录，用户数据跟着它走。

    ★★ 为什么要和 `application_dir()` 分开（2026-09-30 实测发现）：

    `application_dir()` 是「**正在运行的二进制在哪**」，browsers/runtime/CLI 探测都必须用它
    （版本化布局下它们在 `versions/<v>/` 里）。但**用户可写数据**不能跟着它走 —— 冻结包在
    没有 `data-mode.json` 时 `portable_data_root()` **一定**返回 `application_dir()`，于是
    `versions/<v>/` 布局下每换一版，`work/`、`data/`、`output/` 就换一个地方：

    - 用户切到新版后**看不到自己原来的工作区**（数据没丢，是找错目录）；
    - 更糟的是 `UpgradeManager.remove_stale_version_dirs()` 的规则是「除 `current.txt` 指向的
      那份外**全部**算旧版本」并直接 `rmtree` ⇒ **下一轮 `cleanup --yes` 会把上一版目录连同
      里面已经写进去的用户数据永久删除**。

    解析顺序（**每一层都要能独立成立**，因为启动器可能没更新、用户可能直接跑二进制）：

    1. `OMNICRAWL_INSTALL_ROOT`（启动器显式传入；必须是已存在的目录）；
    2. `application_dir()` 的父目录名为 `versions` ⇒ 取它的父目录（没有环境变量时的兜底）；
    3. 都不是 ⇒ 就是 `application_dir()`（就地布局，两种含义重合）。
    """
    explicit = os.environ.get(INSTALL_ROOT_ENV, "").strip()
    if explicit:
        candidate = Path(explicit).expanduser()
        try:
            if candidate.is_dir():
                return candidate.resolve()
        except OSError:  # 路径不可解析 ⇒ 退到下一条，绝不因环境变量而崩
            pass
    app_dir = application_dir()
    if app_dir.parent.name.lower() == VERSIONS_DIRNAME:
        return app_dir.parent.parent
    return app_dir


def bundle_root() -> Path:
    """Return the root used for package resources bundled by PyInstaller."""
    frozen_root = getattr(sys, "_MEIPASS", None)
    if frozen_root:
        return Path(frozen_root)
    return Path(__file__).resolve().parents[2]


def package_resource(*parts: str) -> Path:
    """Resolve a resource stored under the source/package root."""
    return bundle_root().joinpath(*parts)


@lru_cache(maxsize=1)
def portable_data_root() -> Path:
    """Choose an app-local writable workspace, with a safe OS fallback.

    ★ 起点是 **`install_root()`**（安装根）而不是 `application_dir()`（运行目录）：
    版本化布局下两者不同，用户数据必须跟安装根走。理由与实测见 `install_root()`。
    """
    preferred = install_root()
    # ★ `data-mode.json` 可能只躺在运行目录里（用户显式选过数据模式，或旧版写下的）
    #   ⇒ 两处都认，避免升级/布局变化后那个选择"丢失"而悄悄换成默认行为。
    choice: dict[str, object] = {}
    for candidate in (preferred, application_dir()):
        choice = _data_mode_choice(candidate)
        if choice:
            break
    if choice.get("mode") == "custom" and choice.get("root"):
        selected = Path(str(choice["root"])).expanduser()
        selected = selected if selected.is_absolute() else preferred / selected
        selected.mkdir(parents=True, exist_ok=True)
        return selected.resolve()
    marker = (preferred / "PORTABLE.flag").is_file() or (preferred / "portable.flag").is_file()
    if choice.get("mode") == "portable" or marker or (is_frozen() and choice.get("mode") != "local"):
        try:
            probe = preferred / ".omnicrawler"
            probe.mkdir(parents=True, exist_ok=True)
            return preferred
        except OSError as exc:
            # 应用目录不可写：本应留在应用文件夹内（portable 数据模式/冻结包），
            # 但此处原逻辑会静默回退到系统用户数据目录，破坏"完全自包含"且用户无感知。
            # 显式告警（不阻断，避免只读介质/Program Files 等合法场景崩溃），
            # 提示用户解压到可写位置或改用 local/custom 数据模式。
            logger.warning(
                "应用目录不可写，可写数据无法留在应用文件夹内 (%s)：%s；"
                "工作区将回退到系统用户数据目录，整体便携性失效。"
                "请将应用解压到可写位置，或在设置中改用 local/custom 数据模式。",
                preferred, exc,
            )

    local_app_data = os.environ.get("LOCALAPPDATA")
    fallback = Path(local_app_data) / "OmniCrawler" if local_app_data else Path.home() / ".omnicrawler"
    try:
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback
    except OSError:
        # Last-resort path for locked-down corporate profiles. The app remains
        # usable for the current session even when normal profile storage is denied.
        emergency = Path(os.environ.get("TEMP", str(application_dir()))) / "OmniCrawler"
        # **最后兜底也必须容错**：本函数在 `cli_entry.py` 的导入期被调用，
        # 若这里再抛，整个 CLI 进程直接死掉 —— 连子 worker 都没机会启动。
        # 三级兜底（preferred → localappdata → TEMP）全不可写时，只能返回
        # 一个「名义根」并让调用方在真正写盘时再报错：那比导入期崩溃好得多。
        try:
            emergency.mkdir(parents=True, exist_ok=True)
        except OSError:
            logger.warning(
                "所有数据根均不可写（preferred/localappdata/TEMP），"
                "本次会话的数据写入将失败；请解压到可写位置。"
            )
            return application_dir()
        # F29：兜底数据根落在临时目录，必须显式告知（会被系统清理、无声丢数据）
        logger.warning(
            "无法创建常规数据目录，工作区落入临时目录: %s；重启后数据可能被系统清理，请改用 portable/local 数据模式",
            emergency,
        )
        try:
            (emergency / "DATA-ROOT-NOTICE.txt").write_text(
                "此目录是 OmniCrawler 的临时兜底数据根。\n"
                "常规数据目录（%LOCALAPPDATA% 或应用目录）不可写，本目录可能被系统清理。\n"
                "请在设置中改用 portable 或 custom 数据模式以保留配置与结果。\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        return emergency


def configure_data_mode(mode: str, custom_root: str = "") -> Path:
    """Persist first-launch portable/local/custom selection without environment variables."""

    if mode not in {"portable", "local", "custom"}:
        raise ValueError("数据模式必须是portable、local或custom")
    if mode == "custom" and not custom_root.strip():
        raise ValueError("custom数据模式必须选择目录")
    # ★ 写到**安装根**：数据模式是"用户对这棵安装树的选择"，不该跟着运行目录（版本目录）走。
    path = install_root() / "data-mode.json"
    path.write_text(json.dumps({"mode": mode, "root": custom_root}, ensure_ascii=False, indent=2), encoding="utf-8")
    portable_data_root.cache_clear()
    return portable_data_root()


def resolve_portable_path(value: str) -> Path:
    # B05-018：只接受基于 ${APP_DIR}/${DATA_DIR} 的配置路径——展开后必须仍位于
    # 应用目录或数据根内，拒绝任意绝对路径 / ../ 逃逸（防越界读写）。
    expanded = value.replace("${APP_DIR}", str(application_dir())).replace("${DATA_DIR}", str(portable_data_root()))
    resolved = Path(expanded).expanduser().resolve()
    # 安装根也允许：版本化布局下它是"这棵安装树"的根（`${DATA_DIR}` 在默认模式下就是它），
    # 不放行会让就地/版本化两种布局下的同一份配置行为不一致。
    roots = (application_dir(), portable_data_root(), install_root())
    if not any(resolved == root or root in resolved.parents for root in roots):
        raise ValueError(f"路径越出应用/数据根目录: {resolved}")
    return resolved


def storage_advisory(path: Path) -> dict[str, object]:
    """Describe removable/network-drive risks without writing benchmark files."""

    resolved = path.expanduser().resolve()
    drive_type = "unknown"
    warnings: list[str] = []
    if sys.platform == "win32":
        try:
            import ctypes

            value = ctypes.windll.kernel32.GetDriveTypeW(resolved.drive + "\\")
            drive_type = {2: "removable", 3: "fixed", 4: "network", 5: "optical", 6: "ramdisk"}.get(value, "unknown")
        except (AttributeError, OSError):
            pass
    if drive_type in {"removable", "network"}:
        warnings.append("该工作区位于移动盘或网络盘，数据库与OCR可能明显变慢。")
        warnings.append("任务运行或写入尚未完成时不要弹出、断开或拔出设备。")
    return {"path": str(resolved), "drive_type": drive_type, "warnings": warnings}


def _data_mode_choice(root: Path) -> dict[str, object]:
    for name in ("data-mode.json", "DATA_MODE.json"):
        try:
            value = json.loads((root / name).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(value, dict):
            return value
    return {}


def browsers_root() -> Path:
    """Bundled browsers 目录单一真源（F27：修复两处路径不一致）。

    macOS .app 特殊：browsers 放 .app 同级（Contents/MacOS/../../browsers），
    而非塞进 .app 内——否则 codesign seal 会把 Chromium 的复杂 bundle
    （Google Chrome for Testing.app 含多重 symlink 的 Helpers）纳入签名，
    触发 ambiguous / code object not signed（v0.9.1 CI 实测）。
    """
    if is_frozen():
        app_dir = application_dir()
        if sys.platform == "darwin":
            sibling = app_dir.parent.parent.parent / "browsers"
            if sibling.is_dir():
                return sibling
        return app_dir / "browsers"
    app_dir = application_dir()
    for candidate in (app_dir / ".runtime" / "browsers", app_dir / "runtime" / "browsers"):
        if candidate.is_dir():
            return candidate
    return app_dir / ".runtime" / "browsers"


def configure_runtime_environment() -> None:
    """Configure paths needed by optional bundled runtime components."""
    app_dir = application_dir()
    runtime_dir = app_dir / "runtime"
    if not is_frozen() and (app_dir / ".runtime").is_dir():
        runtime_dir = app_dir / ".runtime"
    if not is_frozen() and not runtime_dir.is_dir():
        return
    cache_dir = portable_data_root() / ".omnicrawler" / "cache"
    # **mkdir 必须容错**：本函数在 `cli_entry.py` 的**导入期**执行。
    #
    # 便携包解压后目录可能只读（CI 的 Linux runner 实测），此时 mkdir 抛
    # PermissionError ⇒ 整个 CLI 进程在 import 阶段就死掉 ⇒ 连
    # `omnicrawler components run` 的子 worker 都没机会启动
    # （症状：stdout 只有「已校验文件 N 个」，`[worker]` 轨迹 0 条，
    #   stderr 只剩「内置 Tesseract 缺失」这类无关告警）。2026-11-23 定位。
    #
    # 这些目录只是**缓存**，建不出来应当降级（用不了缓存）而不是让进程崩。
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        cache_dir = None  # type: ignore[assignment]

    if cache_dir is None:
        # 缓存不可用：跳过所有「设置缓存路径」的环境变量，让各库回落默认。
        return
    browsers = browsers_root()
    if browsers.is_dir():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(browsers))
    paddle_models = runtime_dir / "models" / "paddlex"
    os.environ.setdefault("PADDLE_PDX_CACHE_HOME", str(paddle_models if paddle_models.is_dir() else cache_dir / "paddlex"))
    os.environ.setdefault("PADDLE_HOME", str(cache_dir / "paddle"))
    os.environ.setdefault("XDG_CACHE_HOME", str(cache_dir))
    os.environ.setdefault("HF_HOME", str(cache_dir / "huggingface"))
    os.environ.setdefault("MODELSCOPE_CACHE", str(cache_dir / "modelscope"))
    if sys.platform in ("win32", "linux"):
        # Paddle 3.3's oneDNN/PIR path cannot execute every PPStructureV3
        # detector on Windows; the regular CPU runner is complete and stable.
        # Linux Full CI 实测同样命中（onednn_instruction.cc:116
        # ConvertPirAttribute2RuntimeAttribute not support
        # [pir::ArrayAttribute<pir::DoubleAttribute>]），故 Linux 一并禁用。
        os.environ.setdefault("PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT", "False")
    if sys.platform == "linux" and is_frozen():
        # Paddle 用裸名 dlopen 加载 libmklml_intel.so / liblapack.so.3
        # （GetDsoHandleFromSearchPath(FLAGS_*_dir, name)，FLAGS_*_dir 默认
        # 空时退化为裸名 dlopen）。裸名 dlopen 在产物环境下找不到
        # paddle/libs（bootloader 只把 _internal 根加入 LD_LIBRARY_PATH；
        # RPATH 不参与裸名解析）。FLAGS_mklml_dir / FLAGS_lapack_dir 是
        # paddle 官方导出 flag（PHI_DEFINE_EXPORTED_string，gflags 的
        # flagsFromEnv 在 import paddle 时读取环境变量），设置后 paddle 用
        # 绝对路径 dlopen（v0.9.1 Windows paddle 实证：get_flags 返回环境
        # 变量值；libpaddle.so 含 flagsFromEnvEv，libphi_core.so 含
        # mklml_dir/lapack_dir 字符串）。该方案取代了曾把 Linux Full 包推
        # 过 GitHub Release 2GB 上限的"复制全部 paddle .so 到 _internal 根"
        # 做法（v0.9.1 run 32290393108 发布失败）。
        _paddle_libs = bundle_root() / "paddle" / "libs"
        if _paddle_libs.is_dir():
            os.environ.setdefault("FLAGS_mklml_dir", str(_paddle_libs))
            os.environ.setdefault("FLAGS_lapack_dir", str(_paddle_libs))
    # F28：冻结模式下逐资产记录状态（缺失时 warning + runtime-status.json 供 GUI 展示）
    runtime_status: dict[str, str] = {}
    # 平台自适应可执行后缀：Windows 为 .exe，Linux/macOS 无后缀（此前硬编码 .exe
    # 导致 Linux/macOS Full 运行时探测失败——2026-08-16 v0.9.1 CI 确认）。
    _exe_suffix = ".exe" if sys.platform == "win32" else ""
    tesseract = runtime_dir / "tesseract" / f"tesseract{_exe_suffix}"
    tessdata = runtime_dir / "tesseract" / "tessdata"
    if tesseract.is_file():
        os.environ.setdefault("TESSERACT_CMD", str(tesseract))
        os.environ.setdefault("TESSDATA_PREFIX", str(tessdata))
        runtime_status["tesseract"] = "ok"
    elif is_frozen():
        logger.warning("内置 Tesseract 缺失: %s（中文 OCR 不可用，请重解压完整包）", tesseract)
        runtime_status["tesseract"] = "missing"
    driver = runtime_dir / "selenium" / f"chromedriver{_exe_suffix}"
    if driver.is_file():
        os.environ.setdefault("OMNICRAWL_SELENIUM_DRIVER", str(driver))
        runtime_status["chromedriver"] = "ok"
    elif is_frozen():
        logger.warning("内置 ChromeDriver 缺失: %s（浏览器自动化不可用）", driver)
        runtime_status["chromedriver"] = "missing"
    chrome = bundled_browser_executable()
    if chrome is not None:
        os.environ.setdefault("OMNICRAWL_CHROME_BINARY", str(chrome))
        runtime_status["chromium"] = "ok"
    elif is_frozen():
        logger.warning("内置 Chromium 缺失（浏览器采集不可用）")
        runtime_status["chromium"] = "missing"
    if is_frozen():
        os.environ.setdefault("OMNICRAWL_PORTABLE_ROOT", str(portable_data_root()))
        # 让子进程（worker / 沙箱宿主）与父进程解析到**同一个安装根**：
        # 版本化布局下"运行目录 ≠ 安装根"，子进程若各自推断会得出不同答案。
        os.environ.setdefault(INSTALL_ROOT_ENV, str(install_root()))
        try:
            status_path = portable_data_root() / ".omnicrawler" / "runtime-status.json"
            status_path.parent.mkdir(parents=True, exist_ok=True)
            status_path.write_text(json.dumps(runtime_status, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass


def bundled_browser_available() -> bool:
    """Return whether a usable Playwright Chromium is shipped with the app."""
    return bundled_browser_executable() is not None


def bundled_browser_executable() -> Path | None:
    """Return the bundled Chromium executable, if present."""
    return chromium_executable(browsers_root())


def chromium_executable(browsers: Path, *, revision: str | None = None) -> Path | None:
    """Inventory all layouts for a bundle, or check one host-specific Playwright build."""
    if not browsers.is_dir() or (revision is not None and not (revision.isascii() and revision.isdecimal())):
        return None
    # Both old Chromium and Chrome for Testing layouts. The default channel needs
    # the full executable, not a chromium_headless_shell directory.
    layouts = {
        "win32": ("chrome-win/chrome.exe", "chrome-win64/chrome.exe"),
        "linux": ("chrome-linux/chrome", "chrome-linux64/chrome"),
        "darwin": ("chrome-mac/Chromium", "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
                   "chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"),
    }
    for platform, patterns in layouts.items():
        if revision is not None and platform != sys.platform:
            continue
        for pattern in patterns:
            for candidate in browsers.glob(f"chromium-{revision or '*'}/{pattern}"):
                if candidate.is_file() and (revision is None or (
                    candidate.stat().st_size > 0 and os.access(candidate, os.X_OK)
                )):
                    return candidate
    return None


def bundled_cli_path() -> Path | None:
    """Locate the CLI shipped next to a frozen GUI executable."""
    if not is_frozen():
        return None
    suffix = ".exe" if sys.platform == "win32" else ""
    # Windows/macOS：CLI exe 为 omnicrawler-cli（与 GUI OmniCrawler 大小写区分）。
    # Linux 保持 omnicrawler（大小写敏感无冲突）。两者都尝试以兼容历史产物。
    for name in (f"omnicrawler-cli{suffix}", f"omnicrawler{suffix}"):
        candidate = application_dir() / name
        if candidate.is_file():
            return candidate
    return None


# B05-017：configured CLI 白名单——只接受项目 CLI 名或位于应用/项目根内的可执行文件，
# 拒绝任意外部绝对路径被当作可信 CLI 加载。
_ALLOWED_CLI_BASENAMES = {
    "omnicrawler", "omnicrawler.exe",
    "omnicrawler-cli", "omnicrawler-cli.exe",
}


#: 虚拟环境目录名：任意以 `.venv` 开头的同层目录（`.venv` / `.venv313` / `.venv314` …）。
#:
#: ★ 2026-12-11：此前只认**字面量 `.venv`**，于是并行环境（`.venv313` / `.venv314`）
#:   里自己装的 CLI 一律被判为不可信并静默回退 —— 而并行 venv 正是本仓开发时的
#:   常见形态（见 `OMNICRAWLER-HANDOFF.md` 的双环境说明）。
#:
#:   放宽的是**目录名**，不是**位置**：下面仍要求 `Scripts/` 或 `bin/` 直接位于
#:   项目根下这一个目录里，且比较的是 `resolve()` 之后的**真实落点** ——
#:   `../evil/omnicrawler` 这类穿越、`/tmp/omnicrawler` 这类外部路径、
#:   以及指向外部的符号链接照旧拒绝（B05-017 的判据不变）。
_VENV_DIR_PREFIX = ".venv"


def _is_project_venv_entry(path: Path, project_root: Path) -> bool:
    """`path` 是否为项目根下某个 venv 目录里的 CLI 入口（只认一层，不许穿越）。"""
    for subdir in ("Scripts", "bin"):
        candidate = path.parent
        if candidate.name != subdir:
            continue
        venv_dir = candidate.parent
        if not venv_dir.name.startswith(_VENV_DIR_PREFIX):
            continue
        if venv_dir.parent == project_root:
            return True
    return False


def _candidate_venv_roots(project_root: Path) -> list[Path]:
    """项目根下的候选 venv 目录，**`.venv` 优先**，其余按名字排序（确定性）。

    只扫描项目根**下一层**，不递归 —— 与 `_is_project_venv_entry()` 的位置判据
    保持同一口径，避免「能探测到但白名单不认」这种自相矛盾。
    """
    roots: list[Path] = []
    preferred = project_root / _VENV_DIR_PREFIX
    if preferred.is_dir():
        roots.append(preferred)
    try:
        siblings = sorted(
            (item for item in project_root.iterdir()
             if item.is_dir() and item.name.startswith(_VENV_DIR_PREFIX) and item != preferred),
            key=lambda item: item.name,
        )
    except OSError:
        siblings = []
    roots.extend(siblings)
    return roots


def _is_trusted_cli_path(path: Path) -> bool:
    if path.name not in _ALLOWED_CLI_BASENAMES:
        return False
    if is_frozen():
        return path.parent == application_dir()
    project_root = Path(__file__).resolve().parents[3]
    # ★ 2026-12-11：比较**两侧都 resolve 过**的绝对路径。
    #   此前 `project_root` 是绝对路径，而 `path` 原样参与比较 ⇒ 配置里写
    #   相对路径（`.venv/bin/omnicrawler`）**永远**判不可信，哪怕它就在项目根内。
    #   resolve 同时也消掉 `..` 与符号链接，所以白名单比的是**真实落点**，
    #   不是字面量 —— `../evil`、指向外部的软链都仍然被拒。
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return False
    return (
        _is_project_venv_entry(resolved, project_root)
        or resolved.parent == project_root
    )


def _looks_like_path(value: str) -> bool:
    """判断 configured 是路径形式（含路径分隔符或扩展名）而非裸命令名。"""
    return bool(
        value
        and (
            "/" in value
            or "\\" in value
            or os.sep in value
            or value.endswith((".exe", ".bat", ".cmd", ".sh"))
        )
    )


def resolve_cli_candidates(configured: str = "omnicrawler") -> tuple[str, list[str]]:
    """返回 (选中命令, 已尝试候选路径列表)——供失败消息展示（F54）。

    B05-017：configured 作为文件路径命中时，必须通过信任白名单校验
    （名称 + 位置），防止配置被篡改为指向任意可执行文件。
    """
    companion = bundled_cli_path()
    if companion is not None:
        return str(companion), [str(companion)]

    configured_path = Path(configured).expanduser()
    if configured_path.is_file():
        if _is_trusted_cli_path(configured_path):
            return str(configured_path.resolve()), [str(configured_path.resolve())]
        logger.warning("configured CLI 不在信任白名单内，忽略: %s", configured_path)
        configured = "omnicrawler"
    elif _looks_like_path(configured):
        # 配置为路径形式（含分隔符）但文件不存在/不可信 → 回退默认命令名，
        # 绝不把外部路径字符串当作命令返回（B05-017）。
        logger.warning("configured CLI 是路径但不可信/不存在，回退默认: %s", configured)
        configured = "omnicrawler"

    discovered = shutil.which(configured)
    candidates = [configured]
    if discovered:
        return discovered, [discovered, configured]

    # 源码模式下自动探测项目根目录的 venv 入口脚本（项目根 = core 的上级两级）。
    # Windows venv 用 Scripts/，POSIX 用 bin/（P9-C 修 macOS 探测失败）。
    #
    # ★ 2026-12-11：不再只认 `.venv`。并行环境（`.venv313` / `.venv314` …）
    #   里同样有 CLI，此前完全不检查 ⇒ 只装了并行环境时探测落空、回退裸命令名。
    #   顺序：先 `.venv`（惯用名优先），再其余 `.venv*` 按名字排序 —— 确定性，
    #   不依赖 `iterdir()` 的任意顺序。
    if not is_frozen():
        suffix = ".exe" if sys.platform == "win32" else ""
        project_root = Path(__file__).resolve().parents[3]
        for venv_root in _candidate_venv_roots(project_root):
            for subdir in ("Scripts", "bin"):
                venv_cli = venv_root / subdir / f"omnicrawler{suffix}"
                if venv_cli.is_file():
                    return str(venv_cli), candidates + [str(venv_cli)]

    return configured, candidates


def resolve_cli_command(configured: str = "omnicrawler") -> str:
    """Resolve the CLI, preferring the companion executable in frozen builds."""
    return resolve_cli_candidates(configured)[0]


def document_candidates(names: Iterable[str]) -> list[Path]:
    """Build ordered candidate paths for externally shipped documentation."""
    roots = [application_dir()]
    if is_frozen():
        roots.append(portable_data_root())
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        roots.append(Path(bundle_root))

    candidates: list[Path] = []
    for root in roots:
        for name in names:
            candidates.extend((root / "docs" / name, root / name))
    return candidates


def find_document(*names: str) -> Path | None:
    """Return the first existing document with one of the supplied names."""
    for candidate in document_candidates(names):
        if candidate.is_file():
            return candidate
    return None
