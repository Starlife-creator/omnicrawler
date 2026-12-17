#!/usr/bin/env bash
# =============================================================================
# build_linux.sh — Linux 便携包构建
#
# 与 build_windows.ps1 对齐的质量模式（隔离 venv / 三重版本校验 / 冒烟测试 /
# 完整性清单），但为 Linux 独立实现，不依赖 Windows 专属工具链。
#
# 用法：
#   ./build_linux.sh                     # Standard 便携包（GUI+CLI+Chromium）
#
# ★ 2026-12-04：Full Edition 构建路径已删除（从未发布过、无 CI 构建）。
#   重依赖（PaddleOCR / Tesseract / Selenium / Scrapy 等）改由市场组件提供：
#   `omnicrawler components install ocr-paddle` / `tesseract-chi-sim`。
#
# 产物：
#   OmniCrawler-<version>-Linux-Portable.tar.xz
# 暂存目录（未压缩完整包）：
#   <BuildRoot>/release/OmniCrawler/
# =============================================================================
set -euo pipefail
cd "$(dirname "$0")"

EDITION="Standard"
BUILD_ROOT=""
RELEASE_OUTPUT=""
BROWSER_CACHE_PATH=""
BASELINE_CACHE_PATH=""
SKIP_BROWSER_DOWNLOAD=0
PREPARE_CACHE_ONLY=0
OFFLINE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --edition) EDITION="$2"; shift 2 ;;
    --build-root) BUILD_ROOT="$2"; shift 2 ;;
    --release-output) RELEASE_OUTPUT="$2"; shift 2 ;;
    --browser-cache-path) BROWSER_CACHE_PATH="$2"; shift 2 ;;
    --baseline-cache-path) BASELINE_CACHE_PATH="$2"; shift 2 ;;
    --skip-browser-download) SKIP_BROWSER_DOWNLOAD=1; shift ;;
    --prepare-cache-only) PREPARE_CACHE_ONLY=1; shift ;;
    --offline) OFFLINE=1; shift ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

case "$EDITION" in
  Standard) ;;
  *) echo "Edition must be Standard (Full Edition 构建路径已于 2026-12-04 删除；重依赖改用市场组件)，got: $EDITION" >&2; exit 2 ;;
esac

PROJECT_ROOT="$(pwd)"

if [[ "$PREPARE_CACHE_ONLY" -ne 1 ]]; then
  if ! SOURCE_PREFIX="$(git --no-replace-objects -C "$PROJECT_ROOT" rev-parse --show-prefix)" || [[ -n "$SOURCE_PREFIX" ]] ||
     ! SOURCE_COMMIT="$(git --no-replace-objects -C "$PROJECT_ROOT" rev-parse --verify 'HEAD^{commit}')"; then
    echo "Portable builds require Git and the root of a local Git checkout/worktree (not an extracted source ZIP)." >&2
    exit 1
  fi
fi
if [[ "$OFFLINE" -eq 1 ]]; then
  if [[ -z "$BROWSER_CACHE_PATH" || "$PREPARE_CACHE_ONLY" -eq 1 ]]; then
    echo "--offline requires --browser-cache-path and a previously prepared dependency cache." >&2
    exit 2
  fi
  if [[ -n "${OMNICRAWL_DELTA_BASELINES:-}" && ! -d "$BASELINE_CACHE_PATH" ]]; then
    echo "--offline with delta baselines requires --baseline-cache-path." >&2
    exit 2
  fi
  export UV_OFFLINE=1
fi

# ---- Python 版本断言（与 pyproject requires-python >=3.13 对齐）-----------
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info>=(3,13) else 1)' 2>/dev/null; then
  echo "需 Python ≥3.13，当前：$(python3 --version 2>&1 || echo '未找到 python3')" >&2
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
SPEC_FILE="$PROJECT_ROOT/packaging/OmniCrawler-Linux.spec"

# ---- 架构断言：便携包仅面向 64 位 x86_64 / aarch64 -------------------------
ARCH="$(uname -m)"
case "$ARCH" in
  x86_64|aarch64) ;;
  *) echo "OmniCrawler Linux 便携包仅支持 x86_64 / aarch64，检测到 $ARCH" >&2; exit 1 ;;
esac

# ---- 依赖安装（uv.lock → 隔离 venv） -----------------------------------------
if ! command -v uv >/dev/null 2>&1; then
  echo "缺少 uv；请安装 constraints/quality.txt 固定的版本后再构建。" >&2
  exit 1
fi
EXTRAS="gui,html,pdf,pdf-write,document,browser,async-http,security"
# C-#11：构建 venv 只装运行时 extras + `build`（PyInstaller 打包工具）；
# 测试/lint 工具留在 `dev` extra，不进生产构建环境。`--no-dev` 同时排除 dev 依赖组。
SYNC_ARGS=(sync --locked --no-dev --python python3 --extra build)
IFS=',' read -r -a EXTRA_LIST <<< "$EXTRAS"
for extra in "${EXTRA_LIST[@]}"; do SYNC_ARGS+=(--extra "$extra"); done
UV_PROJECT_ENVIRONMENT="$BUILDER_VENV" uv "${SYNC_ARGS[@]}"

# ---- 三重版本校验（src __version__ == pyproject == installed） -------------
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
echo "  OmniCrawler $APP_VERSION — $EDITION edition Linux portable build"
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
# ★★ 2026-12-04：`chromium_headless_shell` 的裁剪从 `prepare_linux_runtime.sh` 搬到这里。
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

if [[ "$PREPARE_CACHE_ONLY" -eq 1 ]]; then
  echo "Locked dependencies and Chromium cache are prepared."
  exit 0
fi

# ---- PyInstaller 构建 --------------------------------------------------------
rm -rf "$BINARY_ROOT" "$WORK_ROOT"
mkdir -p "$BINARY_ROOT" "$WORK_ROOT"
"$BUILDER_PYTHON" -m PyInstaller --noconfirm --clean \
  --distpath "$BINARY_ROOT" --workpath "$WORK_ROOT" "$SPEC_FILE"

BUILT_FOLDER="$BINARY_ROOT/OmniCrawler"
for required in OmniCrawler omnicrawler omnicrawler-worker _internal; do
  if [[ ! -e "$BUILT_FOLDER/$required" ]]; then
    echo "PyInstaller output is incomplete: $required" >&2; exit 1
  fi
done

# ---- 组装暂存目录 ------------------------------------------------------------
rm -rf "$RELEASE_ROOT"
mkdir -p "$RELEASE_ROOT"
# -L：PyInstaller 6.15 Linux onedir 的 _internal/ 库是 symlink（指向构建 venv），
# 原样复制时 create_runtime_manifest 的 resolve() 把它们解析到 venv 外部而跳过，
# runtime-verify 报 unknown。dereference 后 portable 包自包含真实文件。
cp -rL "$BUILT_FOLDER/." "$RELEASE_ROOT/"
cp -r "$BROWSERS_ROOT" "$RELEASE_ROOT/browsers"
cp "$PROJECT_ROOT/README.md" "$PROJECT_ROOT/LICENSE" "$PROJECT_ROOT/packaging/THIRD_PARTY_NOTICES.md" "$RELEASE_ROOT/"
# ★ 2026-12-04：包名去了 `-Standard`，EDITION.txt 也跟着去掉。
echo "OmniCrawler portable edition" > "$RELEASE_ROOT/EDITION.txt"
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/builders/stage_portable_configs.py" \
  --project-root "$PROJECT_ROOT" --release-root "$RELEASE_ROOT" --commit "$SOURCE_COMMIT"
for directory in examples market; do
  cp -r "$PROJECT_ROOT/$directory" "$RELEASE_ROOT/"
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
touch "$RELEASE_ROOT/PORTABLE.flag"
for relative_dir in data/input data/pdfs work output logs; do
  mkdir -p "$RELEASE_ROOT/$relative_dir"
done

# ---- 版本无关入口（启动器）-----------------------------------------------------
# ★ 为什么必须在**安装根**放启动器：`--to-versions` 把新版装到 `versions/<版本>/`，
#   靠 `versions/current.txt` 决定当前生效的是哪一份；只有读指针的入口才会启动新版。
#   Windows 一直有它（`OmniCrawler-Launcher.bat`），Linux 之前没有 ⇒ 装了新版没人启动。
# ★ 指针格式与 Windows **完全一致**（同一份 `versions/current.txt`），三平台一个心智模型。
# ★ 用 POSIX sh 而不是 bash：它是用户**唯一**能启动应用的入口，`/bin/sh` 由 POSIX 保证存在。
#   （形态判据见 tools/gates/check_linux_delivery.py 的 DELIVERY_POSIX_SCRIPTS。）
for launcher in OmniCrawler-launcher omnicrawler-cli-launcher; do
  cp "$PROJECT_ROOT/packaging/linux/$launcher" "$RELEASE_ROOT/"
  chmod +x "$RELEASE_ROOT/$launcher"
done

# ---- 用户级安装件（I1a/I1b）：脚本 + hicolor 图标 ----------------------------
# ★ 本段必须落在 create_runtime_manifest.py 之前 —— 否则新文件不在
#   RUNTIME-MANIFEST 里，runtime-verify 的双向核对立刻红（白烧一轮 CI）。
DELIVERY_LINUX="$PROJECT_ROOT/packaging/linux"
INSTALL_DIR="$RELEASE_ROOT/installer"
BRANDING_SRC="$PROJECT_ROOT/src/omnicrawler/gui/branding"

# 交付件判据**只留一处**：LF / 无 BOM / 脚本头 / .desktop 契约字段 / 图标源齐备，
# 全在 tools/gates/check_linux_delivery.py 里；单测把 CRLF、BOM、缺图标装回去验证它会红。
# （.sh / .desktop 若以 CRLF 交付，用户侧 `/usr/bin/env: 'bash\r'` 直接失败，
#   而构建机是 Linux、本地看不出来 ⇒ 判据必须前移到装配期。）
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/gates/check_linux_delivery.py" \
  --delivery-dir "$DELIVERY_LINUX" --branding-src "$BRANDING_SRC"

mkdir -p "$INSTALL_DIR/icons/hicolor"
cp "$DELIVERY_LINUX/install-user.sh" "$DELIVERY_LINUX/uninstall-user.sh" \
   "$DELIVERY_LINUX/omnicrawler.desktop.in" "$INSTALL_DIR/"
chmod +x "$INSTALL_DIR/install-user.sh" "$INSTALL_DIR/uninstall-user.sh"

# hicolor 图标：单一真源在 src/omnicrawler/gui/branding/（随 PyInstaller 进
# _internal/，不出现在 release root 的可预期路径上）⇒ 必须显式复制。
# 「构建期复制」不是仓库副本 ⇒ 零副本纪律不破。
icon_total=0
for size in 16 24 32 48 64 128 256; do
  icon_src="$BRANDING_SRC/omnicrawler-icon-$size.png"
  [[ -f "$icon_src" ]] || { echo "缺品牌图标：$icon_src" >&2; exit 1; }
  dest_dir="$INSTALL_DIR/icons/hicolor/${size}x${size}/apps"
  mkdir -p "$dest_dir"
  cp "$icon_src" "$dest_dir/omnicrawler.png"
  icon_total=$((icon_total + 1))
done
echo "[I1] installer bundle: 3 scripts + $icon_total hicolor icons -> $INSTALL_DIR"

# ---- 产物级测试（SBOM + CLI 冒烟 + portable 冒烟 + 完整性清单）--------------
# 与 Windows 构建对齐：落盘 CAPABILITIES.json / RELEASE-INFO.json 并重刷清单
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/releasing/generate_sbom.py" --output "$RELEASE_ROOT/SBOM.json"
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/gates/check_guardrails.py" --producer-sbom "$RELEASE_ROOT/SBOM.json"
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/gates/check_sbom_lock.py" \
  --sbom "$RELEASE_ROOT/SBOM.json" --lock "$PROJECT_ROOT/uv.lock"
"$RELEASE_ROOT/omnicrawler" --version
"$RELEASE_ROOT/omnicrawler" templates validate
"$RELEASE_ROOT/omnicrawler" capabilities --verify-imports --portable-paths > "$RELEASE_ROOT/CAPABILITIES.json"
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/releasing/generate_release_info.py" \
    --project-root "$PROJECT_ROOT" --release-root "$RELEASE_ROOT" --edition "$EDITION"
# P4-3：portable 冒烟（浏览器/原生运行时）。其 cwd=releaseRoot 会写缓存，
# 必须在完整性清单生成之前运行（与 Windows F11 同约束）。
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/portable/portable_smoke_test.py" "$RELEASE_ROOT" --edition "$EDITION"

# 完整性清单：在新增 CAPABILITIES.json / RELEASE-INFO.json 之后生成，
# 使清单覆盖这两个机器可读文件（与 Windows 同序：先加文件再刷清单）。
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/builders/create_runtime_manifest.py" --release-root "$RELEASE_ROOT"
"$RELEASE_ROOT/omnicrawler" runtime-verify --root "$RELEASE_ROOT"
# F32（2026-10-01）：同上——载荷根跑冒烟会把运行期状态写进 `<root>/.omnicrawler/`；
# 它既不该随包发出，也会被 build_update_manifest 的受保护顶层守卫拒绝（release 预检实测）。
if [[ -e "$RELEASE_ROOT/.omnicrawler" ]]; then
  rm -rf "$RELEASE_ROOT/.omnicrawler"
  echo '[清理] 已移除载荷内的运行期状态目录 .omnicrawler/'
fi
# P5 完整版：Linux tar.xz 的容器级深校验在打包后执行（见下方 check_release_integrity
# --portable-tar --portable-deep），与 Windows 对 zip 的 --portable-zip --portable-deep 对齐。

# ---- 打包 tar.xz --------------------------------------------------------------
# 选 xz 而非 gzip：Linux Full 包 tar.gz -6 实测 2095MB，超 GitHub Release
# 单文件 2GiB 上限（run 32290393108/32299759729 上传被拒）；同样内容
# tar.xz -6 实测 1714MB（余量 334MB），零内容删减、零功能变化。
mkdir -p "$RELEASE_OUTPUT"
cp -- "$RELEASE_ROOT/SBOM.json" "$RELEASE_OUTPUT/omnicrawler-sbom-linux.cdx.json"
# ★ 2026-12-04：Full 已删，只剩一个 edition ⇒ 文件名不再带 `-Standard`。
RELEASE_ARCHIVE="$RELEASE_OUTPUT/OmniCrawler-$APP_VERSION-Linux-Portable.tar.xz"
# 打包 tar.xz：排除运行期 logs/（与 RUNTIME-MANIFEST 的排除规则一致——
# create_runtime_manifest 不记录 logs/，深校验要求 tar 与 manifest 双向一致）。
tar -cJf "$RELEASE_ARCHIVE" -C "$BUILD_ROOT/release" --exclude='OmniCrawler/logs' OmniCrawler

# P5 完整版：Linux tar.xz 容器级深校验（与 Windows zip 对齐）。
# --portable-deep 对包内每个文件做 SHA-256 与 RUNTIME-MANIFEST 双向核对。
"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/gates/check_release_integrity.py" "$PROJECT_ROOT" \
  --portable-tar "$RELEASE_ARCHIVE" --portable-platform linux --portable-deep \
  || { echo "Linux portable tar.xz 深校验失败" >&2; exit 1; }

# ---- 生成无签名更新清单（本平台本版本一份）-------------------------------------
# ★ 就在**打包这里**生成，而不是回到聚合 job 再把归档下载+解包一遍算哈希：
#   归档刚写完、就在本机磁盘上，逐文件 sha256 直接流式读出来即可（tar.xz 顺序读，
#   不落第二个解压目录，内存恒定）。
# ★ 从**归档本体**算而不是从 $RELEASE_ROOT 算：客户端下载的是归档，清单必须与归档里的
#   字节逐字节一致；从暂存目录算就多出一条"打包时排除了什么"（这里是 exclude logs/）
#   的隐含约定 —— 两处不同步时增量校验会**很晚**才失败（用户侧）。
# ★ CI 不持有任何密钥（红线）：这里只产**无签名**清单（哈希是数据，随便算）；
#   签名由维护者本机一条命令完成（tools/signing/sign_update_manifest.py）。
EDITION_LC="$(echo "$EDITION" | tr '[:upper:]' '[:lower:]')"
# 摘要走**文件**而不是 argv：Windows 侧 PS 5.1 传非 ASCII 参数会按控制台代码页转码
# （中文变 ??）。三平台统一走文件，就没有"某个平台摘要变问号"的差异。
UPDATE_NOTES_FILE="$BUILD_ROOT/update-notes.txt"
printf '%s' "见本 Release 说明；本版要点亦见 CHANGELOG.md" > "$UPDATE_NOTES_FILE"

# ---- 变更包（相对最近 K 个已发布版本）-----------------------------------------
# ★ 一次构建 + K 份**旧版清单** ⇒ K 个变更包。不需要重建旧版本，也不需要旧版字节：
#   "哪些文件要下"靠逐文件哈希，而旧版的哈希就在旧版的**已签名清单**里（几十~几百 KB）。
# ★ OMNICRAWL_DELTA_BASELINES 由 release.yml 从 tag 列表推导（K=3）；为空 ⇒ 跳过。
#   清单取不到就**跳过并打日志**（0.15.0 之前根本没有清单，属正常）。
DELTA_ARGS_FILE="$BUILD_ROOT/.delta-args.txt"
PREV_ARGS_FILE="$BUILD_ROOT/.previous-args.txt"
: > "$DELTA_ARGS_FILE"
: > "$PREV_ARGS_FILE"
BASELINE_ARGS=()
if [[ -n "${OMNICRAWL_DELTA_BASELINES:-}" ]]; then
  if [[ "$OFFLINE" -eq 1 ]]; then
    IFS=',' read -r -a BASELINE_VERSIONS <<< "$OMNICRAWL_DELTA_BASELINES"
    for version in "${BASELINE_VERSIONS[@]}"; do
      manifest="$BASELINE_CACHE_PATH/.baseline-$version.json"
      if [[ -f "$manifest" ]]; then
        BASELINE_ARGS+=(--baseline-manifest "$version=$manifest")
      fi
    done
  else
    BASELINE_ARGS=(--baselines "$OMNICRAWL_DELTA_BASELINES" --baseline-url-base "$OMNICRAWL_RELEASE_URL_BASE")
  fi
fi
if [[ "${#BASELINE_ARGS[@]}" -gt 0 ]]; then
  "$BUILDER_PYTHON" "$PROJECT_ROOT/tools/builders/build_update_delta.py" \
    --payload-archive "$RELEASE_ARCHIVE" \
    --version "$APP_VERSION" --platform linux --edition "$EDITION_LC" \
    "${BASELINE_ARGS[@]}" \
    --out-dir "$RELEASE_OUTPUT" --scratch-dir "$BUILD_ROOT" \
    --emit-args "$DELTA_ARGS_FILE" --emit-previous-args "$PREV_ARGS_FILE" \
    || echo "[WARN] 变更包产出失败 ⇒ 本版只发布全量（客户端会走全量，不会卡住）" >&2
fi

"$BUILDER_PYTHON" "$PROJECT_ROOT/tools/builders/build_update_manifest.py" \
  --payload-archive "$RELEASE_ARCHIVE" \
  --version "$APP_VERSION" --platform linux --edition "$EDITION_LC" \
  --notes-file "$UPDATE_NOTES_FILE" \
  --asset "linux-$EDITION_LC=$RELEASE_ARCHIVE" \
  --delta-file "$DELTA_ARGS_FILE" \
  --previous-manifest-file "$PREV_ARGS_FILE" \
  --emit-unsigned "$RELEASE_OUTPUT/update-linux-$EDITION_LC.unsigned.json" \
  || { echo "Linux 更新清单生成失败" >&2; exit 1; }

echo "Build staging: $RELEASE_ROOT"
echo "Portable archive: $RELEASE_ARCHIVE"
echo "Update manifest (unsigned): $RELEASE_OUTPUT/update-linux-$EDITION_LC.unsigned.json"
echo "CLI: $RELEASE_ROOT/omnicrawler --help"
