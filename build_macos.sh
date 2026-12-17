#!/usr/bin/env bash
# =============================================================================
# build_macos.sh — macOS 便携包构建
#
# 与 build_linux.sh 同源模式（隔离 venv / 三重版本校验 / 冒烟测试 / 完整性清单），
# 差异：
#   - 使用 OmniCrawler-macOS.spec（BUNDLE 生成 .app，CLI/worker 进 Contents/MacOS）
#   - 对 .app 做 ad-hoc 签名（codesign --sign -），无需开发者证书；
#     首次打开需右键 -> 打开（Gatekeeper 对未公证应用的限制）
#   - 打包为 .dmg（hdiutil），失败时回退 tar.gz
#
# 用法：
#   ./build_macos.sh                       # Standard 便携包
#
# ★ 2026-12-04：Full Edition 构建路径已删除（从未发布过、无 CI 构建）。
#   重依赖改由市场组件提供；macOS 本就不打 Paddle（无稳定 wheel）。
# =============================================================================
set -euo pipefail
cd "$(dirname "$0")"

EDITION="Standard"
BUILD_ROOT=""
RELEASE_OUTPUT=""
BROWSER_CACHE_PATH=""
SKIP_BROWSER_DOWNLOAD=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --edition) EDITION="$2"; shift 2 ;;
    --build-root) BUILD_ROOT="$2"; shift 2 ;;
    --release-output) RELEASE_OUTPUT="$2"; shift 2 ;;
    --browser-cache-path) BROWSER_CACHE_PATH="$2"; shift 2 ;;
    --skip-browser-download) SKIP_BROWSER_DOWNLOAD=1; shift ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

case "$EDITION" in
  Standard) ;;
  *) echo "Edition must be Standard (Full Edition 构建路径已于 2026-12-04 删除)，got: $EDITION" >&2; exit 2 ;;
esac

PROJECT_ROOT="$(pwd)"

if ! SOURCE_PREFIX="$(git --no-replace-objects -C "$PROJECT_ROOT" rev-parse --show-prefix)" || [[ -n "$SOURCE_PREFIX" ]] ||
   ! SOURCE_COMMIT="$(git --no-replace-objects -C "$PROJECT_ROOT" rev-parse --verify 'HEAD^{commit}')"; then
  echo "Portable builds require Git and the root of a local Git checkout/worktree (not an extracted source ZIP)." >&2
  exit 1
fi
if [[ -z "$BUILD_ROOT" ]]; then
  # The OS temporary directory may be an alias (/var on macOS).
  BUILD_PARENT="$(cd -- "${TMPDIR:-/tmp}" && pwd -P)"
  BUILD_ROOT="$BUILD_PARENT/OmniCrawler-build-$(echo "$EDITION" | tr '[:upper:]' '[:lower:]')"
fi
BINARY_ROOT="$BUILD_ROOT/bin"
WORK_ROOT="$BUILD_ROOT/work"
BROWSERS_ROOT="$BUILD_ROOT/browsers"
RELEASE_ROOT="$BUILD_ROOT/release/OmniCrawler"
if [[ -z "$RELEASE_OUTPUT" ]]; then
  RELEASE_OUTPUT="$PROJECT_ROOT/release"
fi
BUILDER_VENV="$BUILD_ROOT/venv"
BUILDER_PYTHON="$BUILDER_VENV/bin/python"
SPEC_FILE="$PROJECT_ROOT/packaging/OmniCrawler-macOS.spec"

# ---- 平台断言 ---------------------------------------------------------------
if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "build_macos.sh 只能在 macOS 上运行（PyInstaller 不支持交叉编译）。" >&2; exit 1
fi

# ---- framework Python 选择 --------------------------------------------------
# PyInstaller 在 macOS 打包 .app 必须用 framework 版 Python（--enable-framework），
# 否则 .app/Contents/Frameworks/Python 缺失，运行时报 Failed to load Python shared
# library（PYI-9229/2508/20814）。GitHub Actions setup-python 安装的是非 framework
# build；runner 预装 homebrew python 是 framework build。
# ⚠ 版本必须与 PyInstaller 兼容：homebrew 默认 python3 已是 3.14（不受支持）。
#
# ★ 2026-11-19 维护者裁定：**升到 3.13**，与 CI 的 BUILD_PYTHON_VERSION 对齐。
#
# 历史上 python@3.13 曾在 macOS 上失败过两次，原因已查清且有两条是**已修**的：
#   ① 真正的根因是 macOS spec 结构不对（直接 BUNDLE 传 EXE+binaries 不会把
#      Python.framework 拷进 Frameworks）—— 已由 COLLECT→BUNDLE 修掉（见
#      docs/RELEASE_PIPELINE_TROUBLESHOOTING.md §1.1）；
#   ② PYI-5670 是 **PyInstaller 6.15 的回归**，当前锁的是 6.21.0。
# 因此本脚本不再硬绑 3.12。**这条升级需要一次真实 macOS 构建来实证**——
# 本机（Windows）无法验证，已在提交信息与文档里如实标注。
if _python_prefix="$(brew --prefix python@3.13 2>/dev/null)" && [[ -x "$_python_prefix/bin/python3.13" ]]; then
  FRAMEWORK_PYTHON="$_python_prefix/bin/python3.13"
else
  echo "未找到 python@3.13（framework），尝试 brew install python@3.13 ..." >&2
  brew install python@3.13 || { echo "brew install python@3.13 失败" >&2; exit 1; }
  FRAMEWORK_PYTHON="$(brew --prefix python@3.13)/bin/python3.13"
fi
# 构建与便携冒烟使用同一 framework 版本。
if ! "$FRAMEWORK_PYTHON" -c 'import sys; sys.exit(0 if sys.version_info[:2]==(3,13) else 1)' 2>/dev/null; then
  echo "需要 Homebrew framework Python 3.13：$FRAMEWORK_PYTHON" >&2
  exit 1
fi
echo "framework Python: $FRAMEWORK_PYTHON ($("$FRAMEWORK_PYTHON" --version 2>&1))"

# ---- 依赖安装（uv.lock → 隔离 venv） -----------------------------------------
if ! command -v uv >/dev/null 2>&1; then
  echo "缺少 uv；请安装 constraints/quality.txt 固定的版本后再构建。" >&2
  exit 1
fi
EXTRAS="gui,html,pdf,pdf-write,document,browser,async-http,security"
# C-#11：构建 venv 只装运行时 extras + `build`（PyInstaller 打包工具）；
# 测试/lint 工具留在 `dev` extra，不进生产构建环境。`--no-dev` 同时排除 dev 依赖组。
SYNC_ARGS=(sync --locked --no-dev --python "$FRAMEWORK_PYTHON" --extra build)
IFS=',' read -r -a EXTRA_LIST <<< "$EXTRAS"
for extra in "${EXTRA_LIST[@]}"; do SYNC_ARGS+=(--extra "$extra"); done
UV_PROJECT_ENVIRONMENT="$BUILDER_VENV" uv "${SYNC_ARGS[@]}"

# ---- 三重版本校验 -----------------------------------------------------------
APP_VERSION="$("$BUILDER_PYTHON" -c 'from omnicrawler import __version__; print(__version__)')"
PYPROJECT_VERSION="$("$BUILDER_PYTHON" -c 'import tomllib; print(tomllib.load(open("pyproject.toml","rb"))["project"]["version"])')"
INSTALLED_VERSION="$("$BUILDER_PYTHON" -c 'import importlib.metadata; print(importlib.metadata.version("omnicrawler-platform"))')"
if [[ -z "$APP_VERSION" || ! "$APP_VERSION" =~ ^[0-9]+\.[0-9]+ ]]; then
  echo "Invalid application version: '$APP_VERSION'" >&2; exit 1
fi
if [[ "$APP_VERSION" != "$PYPROJECT_VERSION" ]]; then
  echo "版本不一致: pyproject=$PYPROJECT_VERSION vs omnicrawler.__version__=$APP_VERSION" >&2; exit 1
fi
if [[ "$INSTALLED_VERSION" != "$APP_VERSION" ]]; then
  echo "版本元数据漂移: installed=$INSTALLED_VERSION vs src=$APP_VERSION —— 需重跑 uv sync --locked。" >&2; exit 1
fi

echo "============================================================"
echo "  OmniCrawler $APP_VERSION — $EDITION edition macOS portable build"
echo "  Build root : $BUILD_ROOT"
echo "  Release    : $RELEASE_OUTPUT"
echo "============================================================"

# ---- 浏览器运行时 -----------------------------------------------------------
# 三种来源，优先级从高到低：
#   1. --browser-cache-path 缓存复制（CI 命中缓存：缓存目录已有 Chromium）
#   2. playwright 联网下载（CI 未命中缓存：下载到 $BROWSER_DOWNLOAD_ROOT 并回填缓存目录）
#   3. --skip-browser-download 假设已有
# 设计要点：CI 里外部 PLAYWRIGHT_BROWSERS_PATH 指向缓存目录（actions/cache path）。
# 首次构建（未命中）playwright 下载进缓存目录 → 可被 actions/cache save 保存；
# 命中缓存时经 --browser-cache-path 复制到构建目录。脚本总是把浏览器归一到
# $BROWSERS_ROOT 供 PyInstaller 组装。
BROWSER_DOWNLOAD_ROOT="${PLAYWRIGHT_BROWSERS_PATH:-$BROWSERS_ROOT}"
if [[ -n "$BROWSER_CACHE_PATH" ]]; then
  if [[ ! -d "$BROWSER_CACHE_PATH" ]]; then
    echo "Browser cache path not found: $BROWSER_CACHE_PATH" >&2; exit 1
  fi
  rm -rf "$BROWSERS_ROOT"
  mkdir -p "$BROWSERS_ROOT"
  cp -r "$BROWSER_CACHE_PATH/." "$BROWSERS_ROOT/"
  echo "[INFO] Copied Chromium from cache: $BROWSER_CACHE_PATH"
elif [[ "$SKIP_BROWSER_DOWNLOAD" -eq 0 ]]; then
  export PLAYWRIGHT_BROWSERS_PATH="$BROWSER_DOWNLOAD_ROOT"
  "$BUILDER_PYTHON" -m playwright install chromium
  if [[ "$BROWSER_DOWNLOAD_ROOT" != "$BROWSERS_ROOT" ]]; then
    rm -rf "$BROWSERS_ROOT"
    mkdir -p "$BROWSERS_ROOT"
    cp -r "$BROWSER_DOWNLOAD_ROOT/." "$BROWSERS_ROOT/"
  fi
else
  echo "[INFO] --skip-browser-download：假设 $BROWSERS_ROOT 已有可用 Chromium"
fi
if [[ ! -d "$BROWSERS_ROOT" ]]; then
  echo "Bundled Chromium not found: $BROWSERS_ROOT" >&2; exit 1
fi
# ★★ 2026-12-04：`chromium_headless_shell` 的裁剪从 `prepare_macos_runtime.sh` 搬到这里。
#   那个脚本已随 Full Edition 构建路径删除，但这段裁剪是**独立能力**：
#   Playwright 的 install chromium 会同时装完整 Chromium 和裁剪版 headless shell，
#   我们只用完整版（每次 launch 都传 channel），必须剔掉才不浪费体积。
#   守卫：tests/unit/tools/test_browser_headless_shell_removed.py
for shell in "$BROWSERS_ROOT"/chromium_headless_shell-*; do
  if [[ -d "$shell" ]]; then
    echo "Prune headless shell: $(basename "$shell")"
    rm -rf "$shell"
  fi
done

# ---- PyInstaller 构建（.app bundle） -----------------------------------------
rm -rf "$BINARY_ROOT" "$WORK_ROOT"
mkdir -p "$BINARY_ROOT" "$WORK_ROOT"
"$BUILDER_PYTHON" -m PyInstaller --noconfirm --clean \
  --distpath "$BINARY_ROOT" --workpath "$WORK_ROOT" "$SPEC_FILE"

APP_BUNDLE="$BINARY_ROOT/OmniCrawler.app"
if [[ ! -d "$APP_BUNDLE" ]]; then
  echo "PyInstaller .app bundle not found: $APP_BUNDLE" >&2; exit 1
fi
for required in Contents/MacOS/OmniCrawler Contents/MacOS/omnicrawler-cli Contents/MacOS/omnicrawler-worker; do
  if [[ ! -e "$APP_BUNDLE/$required" ]]; then
    echo "PyInstaller output is incomplete: $required" >&2; exit 1
  fi
done

# PORTABLE.flag 放 Contents/MacOS/（= application_dir()，冻结模式下
# sys.executable 父目录），且须在 ad-hoc 签名前创建，否则 portable 判定失效
# （v0.9.1 CI 实测）。browsers 不放 .app 内——放 .app 同级 release 根，
# 由 browsers_root() 上溯定位（见组装段），避免 codesign seal 冲突。
touch "$APP_BUNDLE/Contents/MacOS/PORTABLE.flag"

# ---- ad-hoc 签名（无需开发者证书） -------------------------------------------
# browsers 不放 .app 内（在 .app 同级 release 根，见组装段），.app 只含
# PyInstaller 产物 + runtime + PORTABLE.flag，--deep 递归无 Chromium 复杂
# bundle 干扰，直接整体签名即可。
# ★ W4.1（2026-09-16，当时的 Full 版 CI 实测）：`_ssl` 的 OpenSSL 依赖指向问题。
#   当时 cv2 自带一份同名 `libcrypto.3.dylib`，`_ssl` 绑到它的副本 ⇒ 符号不匹配。
#   ★ 2026-12-04：Full 已删，Standard spec 的 excludes 已含 `cv2` ⇒ 这个冲突不再存在，
#   治疗工具 `fix_macos_bundle_openssl.py` 也随之删除。此处仅保留历史说明。
echo "codesign (ad-hoc): $APP_BUNDLE"
codesign --force --deep --sign - "$APP_BUNDLE"
codesign --verify --deep --strict "$APP_BUNDLE" \
  && echo "codesign verify OK" || { echo "codesign verify 失败" >&2; exit 1; }

# ---- 组装暂存目录（.app + 文档 + 运行时） ------------------------------------
rm -rf "$BUILD_ROOT/release"
mkdir -p "$RELEASE_ROOT"
cp -R "$APP_BUNDLE" "$RELEASE_ROOT/"
# browsers 放 .app 同级 release 根（OmniCrawler/browsers），browsers_root()
# 在 macOS 冻结模式下上溯 3 级定位（Contents/MacOS → ../../browsers）。
# 不放 .app 内以避开 codesign seal 对 Chromium 复杂 bundle 的签名冲突。
cp -R "$BROWSERS_ROOT" "$RELEASE_ROOT/browsers"
# browsers 不随 .app 签名（在 .app 外），Chromium 可执行文件须单独 ad-hoc
# 签名，否则 macOS 拦截未签名二进制（selenium 冒烟启动 Chrome 失败）。
# 逐个签 *.app 内可执行 + 顶层非 bundle 可执行；Chromium 的 framework 用
# --deep 整体签（其内部是独立 bundle，--deep 无父 bundle seal 冲突）。
while IFS= read -r nested_app; do
  codesign --force --deep --sign - "$nested_app" 2>/dev/null || true
done < <(find "$RELEASE_ROOT/browsers" -name "*.app" -type d 2>/dev/null)
while IFS= read -r executable; do
  codesign --force --sign - "$executable" 2>/dev/null || true
done < <(find "$RELEASE_ROOT/browsers" -type f -perm -111 -not -path "*.app/*" 2>/dev/null)
cp "$PROJECT_ROOT/README.md" "$PROJECT_ROOT/LICENSE" "$PROJECT_ROOT/packaging/THIRD_PARTY_NOTICES.md" "$RELEASE_ROOT/"
# ★ 2026-12-04：包名去了 `-Standard`，EDITION.txt 也跟着去掉。
echo "OmniCrawler portable edition" > "$RELEASE_ROOT/EDITION.txt"
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/builders/stage_portable_configs.py" \
  --project-root "$PROJECT_ROOT" --release-root "$RELEASE_ROOT" --commit "$SOURCE_COMMIT"
for directory in examples market; do
  cp -R "$PROJECT_ROOT/$directory" "$RELEASE_ROOT/"
done
# C-#15：便携包只带现行文档；docs/archive（历史评测/研究记录/旧版兼容）与
# docs/releases（历史发布报告）不随包分发，避免体积膨胀与历史口径误导。
mkdir -p "$RELEASE_ROOT/docs"
find "$PROJECT_ROOT/docs" -mindepth 1 -maxdepth 1 -type d ! -name archive ! -name releases \
  -exec cp -R {} "$RELEASE_ROOT/docs/" \;
find "$PROJECT_ROOT/docs" -maxdepth 1 -type f -name "*.md" \
  -exec cp {} "$RELEASE_ROOT/docs/" \;
# C-#15：暂存目录兜底校验——历史文档目录漏排除或必备文件缺失即构建失败。
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/gates/check_portable_doc_manifest.py" --release-root "$RELEASE_ROOT"
for relative_dir in data/input data/pdfs work output logs; do
  mkdir -p "$RELEASE_ROOT/$relative_dir"
done

# ---- 产物级测试（SBOM + CLI 冒烟 + portable 冒烟 + 完整性清单）--------------
# 与 Windows 构建对齐：落盘 CAPABILITIES.json / RELEASE-INFO.json 并重刷清单
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/releasing/generate_sbom.py" --output "$RELEASE_ROOT/SBOM.json"
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/gates/check_guardrails.py" --producer-sbom "$RELEASE_ROOT/SBOM.json"
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/gates/check_sbom_lock.py" \
  --sbom "$RELEASE_ROOT/SBOM.json" --lock "$PROJECT_ROOT/uv.lock"
"$RELEASE_ROOT/OmniCrawler.app/Contents/MacOS/omnicrawler-cli" --version
"$RELEASE_ROOT/OmniCrawler.app/Contents/MacOS/omnicrawler-cli" templates validate
"$RELEASE_ROOT/OmniCrawler.app/Contents/MacOS/omnicrawler-cli" capabilities --verify-imports --portable-paths > "$RELEASE_ROOT/CAPABILITIES.json"
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/releasing/generate_release_info.py" \
    --project-root "$PROJECT_ROOT" --release-root "$RELEASE_ROOT" --edition "$EDITION"
# P4-3：portable 冒烟（浏览器/原生运行时）。其 cwd=releaseRoot 会写缓存，
# 必须在完整性清单生成之前运行（与 Windows F11 同约束）。
# macOS 曾遇 selenium 引擎挂起（BiDi 事件流不返回），OMNICRAWL_SMOKE_LIVE=1
# 实时透传子进程日志，失败时 CI 能看到卡住前的最后输出。
OMNICRAWL_SMOKE_LIVE=1 "$BUILDER_PYTHON" "$PROJECT_ROOT/tools/portable/portable_smoke_test.py" "$RELEASE_ROOT" --edition "$EDITION"

# 完整性清单：在新增 CAPABILITIES.json / RELEASE-INFO.json 之后生成，
# 使清单覆盖这两个机器可读文件（与 Windows 同序：先加文件再刷清单）。
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/builders/create_runtime_manifest.py" --release-root "$RELEASE_ROOT"
"$RELEASE_ROOT/OmniCrawler.app/Contents/MacOS/omnicrawler-cli" runtime-verify --root "$RELEASE_ROOT"
# F32（2026-10-01）：同上——载荷根跑冒烟会把运行期状态写进 exe 同级；macOS 的可执行文件在
# `OmniCrawler.app/Contents/MacOS/`，故两处都要清（`runtime_manifest` 侧对 `.omnicrawler`
# 按**任意层级**排除，因此清掉不会让 runtime-verify 报"未知文件"）。
for _state_dir in "$RELEASE_ROOT/.omnicrawler" "$RELEASE_ROOT/OmniCrawler.app/Contents/MacOS/.omnicrawler"; do
  if [[ -e "$_state_dir" ]]; then
    rm -rf "$_state_dir"
    echo '[清理] 已移除载荷内的运行期状态目录 .omnicrawler/'
  fi
done
# P4-1：Windows 对 zip 跑 check_release_integrity --portable-zip --portable-deep；
# macOS dmg 是磁盘镜像（纯 Python 无法读内部），深校验由上方 runtime-verify 兜底；
# tar.gz 回退产物跑容器级深校验（与 Linux 对齐）。
# 结构对称性由上方 runtime-verify（RUNTIME-MANIFEST 双向核对）+ CLI 冒烟兜底。

# ---- 打包 dmg（失败回退 tar.gz） ----------------------------------------------
mkdir -p "$RELEASE_OUTPUT"
cp -- "$RELEASE_ROOT/SBOM.json" "$RELEASE_OUTPUT/omnicrawler-sbom-macos.cdx.json"
# ★ 2026-12-04：Full 已删，只剩一个 edition ⇒ 文件名不再带 `-Standard`。
DMG_ARCHIVE="$RELEASE_OUTPUT/OmniCrawler-$APP_VERSION-macOS-Portable.dmg"
# -srcfolder 指向父目录，使 dmg 卷内含 OmniCrawler/ 顶层文件夹（与 Windows zip /
# Linux tar.gz 的顶层 OmniCrawler/ 对齐）；tar.gz 回退同理。
if hdiutil create -volname "OmniCrawler" -srcfolder "$BUILD_ROOT/release" \
    -ov -format UDZO "$DMG_ARCHIVE" >/dev/null 2>&1; then
  echo "Portable archive: $DMG_ARCHIVE"
  # dmg 轻量校验：文件存在且非空（内部校验由 runtime-verify 在组装期完成）
  [[ -s "$DMG_ARCHIVE" ]] || { echo "dmg 产物为空" >&2; exit 1; }
else
  echo "[WARN] hdiutil 失败，回退 tar.gz"
  TAR_ARCHIVE="$RELEASE_OUTPUT/OmniCrawler-$APP_VERSION-macOS-Portable.tar.gz"
  # 排除运行期 logs/（与 RUNTIME-MANIFEST 排除规则一致，同 Linux tar 打包）
  tar -czf "$TAR_ARCHIVE" -C "$BUILD_ROOT/release" --exclude='OmniCrawler/logs' OmniCrawler
  echo "Portable archive: $TAR_ARCHIVE"
  # P5：macOS tar.gz 回退产物跑容器级深校验
  "$BUILDER_PYTHON" "$PROJECT_ROOT/tools/gates/check_release_integrity.py" "$PROJECT_ROOT" \
    --portable-tar "$TAR_ARCHIVE" --portable-platform mac --portable-deep \
    || { echo "macOS portable tar.gz 深校验失败" >&2; exit 1; }
fi

# ---- 生成无签名更新清单（本平台本版本一份）-------------------------------------
# ★ macOS 主产物是 .dmg（磁盘镜像，纯 Python 读不了内部）⇒ 这一版出**只声明 assets** 的
#   清单，该平台走**全量更新**。与其让 macOS 完全没有清单（客户端直接报错），不如给一份
#   能用的：全量路径本来就是老版本用户唯一可走的路。
# ★ 与 Linux/Windows 一致：CI 只产无签名清单（不持密钥），签名在维护者本机。
EDITION_LC="$(echo "$EDITION" | tr '[:upper:]' '[:lower:]')"
# 摘要走文件（与 Linux/Windows 一致）：避免任何 argv 编码转码路径。
UPDATE_NOTES_FILE="$BUILD_ROOT/update-notes.txt"
printf '%s' "见本 Release 说明；本版要点亦见 CHANGELOG.md" > "$UPDATE_NOTES_FILE"

# ---- 变更包（相对最近 K 个已发布版本）-----------------------------------------
# ★ macOS 的载荷是 `.dmg`（纯 Python 读不了内部）⇒ 本平台**没有逐文件清单**，
#   因此**也产不出变更包**（差集需要逐文件哈希）。这里仍然调用一次工具：
#   它会在"基线清单没有 payload.files"时**明确跳过并打日志**，而不是静默什么都不做 ——
#   "该平台走全量"这件事要看得见。
DELTA_ARGS_FILE="$BUILD_ROOT/.delta-args.txt"
PREV_ARGS_FILE="$BUILD_ROOT/.previous-args.txt"
: > "$DELTA_ARGS_FILE"
: > "$PREV_ARGS_FILE"
MAC_ARCHIVE="${TAR_ARCHIVE:-}"
if [[ -f "$DMG_ARCHIVE" ]]; then
  MAC_ARCHIVE="$DMG_ARCHIVE"
fi
[[ -n "$MAC_ARCHIVE" ]] || { echo "既没有 dmg 也没有 tar.gz 产物" >&2; exit 1; }
if [[ -n "${OMNICRAWL_DELTA_BASELINES:-}" ]]; then
  "$BUILDER_PYTHON" "$PROJECT_ROOT/tools/builders/build_update_delta.py" \
    --payload-archive "$MAC_ARCHIVE" \
    --version "$APP_VERSION" --platform macos --edition "$EDITION_LC" \
    --baselines "$OMNICRAWL_DELTA_BASELINES" \
    --baseline-url-base "$OMNICRAWL_RELEASE_URL_BASE" \
    --out-dir "$RELEASE_OUTPUT" --scratch-dir "$BUILD_ROOT" \
    --emit-args "$DELTA_ARGS_FILE" --emit-previous-args "$PREV_ARGS_FILE" \
    || echo "[WARN] 变更包产出失败（macOS 本就只走全量）" >&2
fi

"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/builders/build_update_manifest.py" \
  --no-payload \
  --version "$APP_VERSION" --platform macos --edition "$EDITION_LC" \
  --notes-file "$UPDATE_NOTES_FILE" \
  --asset "macos-$EDITION_LC=$MAC_ARCHIVE" \
  --delta-file "$DELTA_ARGS_FILE" \
  --previous-manifest-file "$PREV_ARGS_FILE" \
  --emit-unsigned "$RELEASE_OUTPUT/update-macos-$EDITION_LC.unsigned.json" \
  || { echo "macOS 更新清单生成失败" >&2; exit 1; }

echo "Build staging: $RELEASE_ROOT"
echo "Portable archive: $MAC_ARCHIVE"
echo "Update manifest (unsigned): $RELEASE_OUTPUT/update-macos-$EDITION_LC.unsigned.json"
echo "CLI: $RELEASE_ROOT/OmniCrawler.app/Contents/MacOS/omnicrawler-cli --help"
