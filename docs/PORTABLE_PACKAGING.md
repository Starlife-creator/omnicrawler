# 便携版构建（Windows / Linux / macOS）

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行（历史状态见归档；功能验证以验收账本为准）

## 发行规则：只构建 Standard（2026-11-19 定案）

**对外只发一个便携包。Full 冻结包的构建代码已于 2026-12-04 删除。**

| 项 | Standard |
|---|---|
| 公开 Release | ✅ **唯一产物** |
| CI 构建 | ✅ 每次照常 |
| CI 冒烟 | ✅ 归档级 + 运行时 |
| 组件验证 | ✅ **装齐市场组件并逐个跑通** |

### 为什么不再构建 Full（已完全删除，2026-12-04）

原先的做法是「停发不停建」——Full 不挂 Release 但每次照常构建，理由是
它是 PyInstaller 冻结兼容性的试金石。**维护者 2026-11-19 裁定改为不构建**，
理由成立：

1. **代价高**：每平台多跑一轮完整 PyInstaller（Linux 实测多约 40 分钟），
   三平台累计一个多小时，而它产出的包没人用；
2. **证明的不是用户路径**：它验证「所有重依赖在同一个冻结包里能共存」，
   但用户拿到的从来不是那个包——用户拿到的是 **Standard + 按需装组件**；
3. **能力对账是错误判据**：拿两份静态能力 JSON 比数字，报出的缺口大多是
   `full` 档能力（`paddle_models` / `selenium` / `crawl4ai` / `s3`），
   那些本就不该由 Standard 承担。**比数字只能证明「声明齐了」，
   与「装完能用」不是一回事。**

### 现在验证什么

`tools/portable/verify_standard_components.py`，在解压后的真实 Standard 产物上：

1. 按市场快照逐个 `components install-recipe --download`（真实从上游拉构件）；
2. 对每个装好的组件执行 `components run`，确认它在**隔离子进程里真的跑起来**；
3. 任何一步失败都让 CI 红，并指名**哪个组件、哪个阶段**。

判据是确定性的：组件必须**全部装上**、**全部跑通**；空组件列表判失败
（空集合会让"全部通过"恒真）。

### 冒烟也改为 Standard

`portable_archive_smoke.py` 现在用 `--edition Standard`，跑归档级 + 运行时冒烟。
不再需要同时解压两个 edition。

### 与旧流程的关系

历史模块 `standard_equivalence.py` 与 `collect_capability_reports.py`
**保留在仓库里**（项目纪律不用 `git rm`），但已不再接入任何 workflow。
守卫 `tests/unit/tools/test_standard_equivalence.py` 会断言
「旧的 `compare-capabilities` 步骤与 `--edition Full` 都不得回来」。

> ★ 2026-12-04：**Full 的构建代码本身也已删除**（三份 `*-Full.spec`、
> 三个 `prepare_*_runtime` 脚本、三个构建脚本里的 Full 分支、`profiles.toml` 的
> `build-full-*` 三档）。上面那条守卫仍在，现在它守的是“不要把它加回来”。

本文是三平台便携包构建的**总纲**。各平台细节与历史沿革见：

- Windows：`docs/WINDOWS_PACKAGING.md`（build_windows.ps1，两 Edition，含 OCR 运行时打包）
- Linux：`build_linux.sh`（本仓库根目录）
- macOS：`build_macos.sh`（本仓库根目录）

## 构建输入

本地和 CI 的便携包构建都须从 Git 检出或 worktree 的根目录运行。脚本启动时固定提交；
随包发布的 `configs/`、`examples/`、离线市场元数据和现行文档只取该提交中明确列入
公开资源规则的常规文件，不读取工作树副本。历史文档不入包；市场签名和声明保留原始字节。
离线构建也需要已准备好的本地 Git 检出；源码 ZIP 可用于普通源码安装和运行，但不能直接用于构建便携包。
三平台构建脚本均调用 `tools/builders/stage_portable_configs.py`，将固定提交中的公开资源写入独占暂存目录。
调用显式传入 `--project-root`、`--release-root`、`--commit` 和 `--public-material`；
随后调用 `tools/gates/check_portable_doc_manifest.py` 校验暂存目录的文档清单。这是构建时的静态检查，
不等于已经打包、安装或通过运行时验收。

Linux 的 `--prepare-cache-only` 只准备缓存，不组装便携包，不受此限制。
若指定构建暂存路径，应使用构建独占的实体目录；配置暂存不跟随路径上的符号链接或 Windows 重解析点。

正式便携包 CI 另有一道源码边界：从事件的 Git 提交创建任务独占的检出，不复制原工作树的
暂存修改、未跟踪文件、用户配置或本地 Git hooks。Python 构建环境、模块收集和 GUI/语言资源
都取该份源码；原有公开资源、Windows 启动器换行和 Unix 可执行位按仓库规则保留。浏览器及
其他已有缓存仍在检出之外，Linux 在线准备和离线构建使用同一提交的独立检出。
上传前还会核对构建 Python 的项目模块和 editable 元数据，确认它们指向私有检出。直接在本地
开发目录运行三个构建脚本不走这层 CI 隔离，可能读到当地的源码或资源改动；发布应走正式 CI。
此规则不改变源码 ZIP 的普通安装或运行。

### 构建时的冒烟状态不入包

三平台用 `portable_build_smoke.py` 从暂存树运行已构建的 CLI/GUI，但使用构建目录下独立临时
工作目录和应用数据根；冒烟结束只把 `CAPABILITIES.json` 写入暂存树。原有版本、模板、
浏览器和运行清单门禁仍然执行。封包前，若在便携根或 macOS 应用程序的可执行目录发现
自己的设置、非空日志、工作区或产出，立即失败，不靠删除来通过门禁。第三方运行库内
同名目录不在此检查范围；macOS 同时检查 DMG 将镜像的上级目录没有额外内容。

## 版本号来源（所有平台统一）

构建脚本**不从命令行接收版本号**，直接从源码读取：

```
src/omnicrawler/_version.py  →  __version__
           ↓
构建脚本启动时立刻读取并校验三重一致：
  ① omnicrawler.__version__（对 _version.py 的惰性 re-export，不是第二份真源）
  ② pyproject.toml project.version
  ③ 构建 venv 中 installed 的 omnicrawler-platform 版本
           ↓
OmniCrawler-<version>-<Platform>-Portable.<ext>
```

**因此：构建前不要改版本号。** 版本号变更用 `tools/releasing/bump_version.py` 独立操作，绝不在构建流程中混着改。

## 平台矩阵

| 平台 | 脚本 | PyInstaller spec | 产物格式 | 运行时策略 |
|---|---|---|---|---|
| Windows | `build_windows.ps1` | `packaging/OmniCrawler-Standard.spec` | ZIP（Standard） | 捆绑 Chromium |
| Linux | `build_linux.sh` | `packaging/OmniCrawler-Linux.spec` | tar.xz（Standard） | 捆绑 Chromium |
| macOS | `build_macos.sh` | `packaging/OmniCrawler-macOS.spec` | dmg（Standard） | 捆绑 Chromium |

三个 spec 共享同一套 datas / hiddenimports / excludes 取舍（排除 paddle/torch 等重型可选包、显式收集 lxml 与 playwright driver）。改动跨平台行为时，**三个 spec 必须同步修改**。

## 平台差异说明

### Linux（build_linux.sh）

- 仅支持 x86_64 / aarch64（脚本内 `uname -m` 断言）。
- 在隔离 venv（`<BuildRoot>/venv`）按 edition 安装运行时 extras + `build` extra（PyInstaller 打包工具；测试/lint 工具留在 `dev`，不进生产构建环境）后构建。
- 产物为 `OmniCrawler-<version>-Linux-Portable.tar.xz`，解压后：
  - GUI：`OmniCrawler`
  - CLI：`omnicrawler`
  - worker：`omnicrawler-worker`
- 服务器无桌面时用 CLI，不需要启动 GUI。

### macOS（build_macos.sh）

- 仅能在 macOS 上运行（PyInstaller 不支持交叉编译）。
- 用 `OmniCrawler-macOS.spec`（BUNDLE）生成 `.app`，CLI/worker 两个 console 入口进 `Contents/MacOS`。
- **ad-hoc 签名**：`codesign --force --deep --sign -`，无需开发者证书；但因未公证，Gatekeeper 会拦截首次打开——需右键 → 打开，或 `xattr -dr com.apple.quarantine`。
- 产物为 `OmniCrawler-<version>-macOS-Portable.dmg`；`hdiutil` 失败时回退 tar.gz。
- Tesseract 由 Homebrew 提供：`brew install tesseract tesseract-lang`。

## 发布链路

`release.yml` 是薄编排层：完成版本与快速门禁后，并行调用三个本地 reusable workflow。平台产物经 `actions/upload-artifact` 汇入最终 reusable workflow，统一执行 provenance、供应链完整性检查和发布：

```
release.yml
  ├─ reusable-build-windows.yml ─┐
  ├─ reusable-build-linux.yml   ─┼─▶ reusable-finalize-release.yml
  └─ reusable-build-macos.yml   ─┘   （下载产物 → 安全门禁 → 发布）
```

调用边界使用显式 `workflow_call` inputs 传递 Python 版本与单资产体积上限；构建 job 只获得 `contents: read`、`id-token: write` 和 `attestations: write`，最终发布 job 才获得 `contents: write`。可选 GPG 密钥逐项传递，不使用 `secrets: inherit`。

各平台各自生成 SBOM：`omnicrawler-sbom-<platform>.cdx.json`。

> ★ 2026-12-03（实测）：本条此前还写了 `SHA256SUMS-<platform>.txt`。
> 自 v1.2.0 起**分平台校验清单已废除**，改为 finalize 阶段生成**一份**
> 覆盖全部发布资产的 `SHA256SUMS.txt`（含 GPG detached 签名 `.sig`）。
> `build_windows.ps1` 里也有一段 F31 注释记着这个决定（双份清单冗余）。

## 构建自包含 vs 产物自包含

两个「自包含」目标需要区分，避免误读：

- **产物自包含（硬约束）**：打包后的便携 ZIP 运行时零外部依赖——Chromium、
  ChromeDriver、Tesseract、PaddleOCR 模型全部捆绑进包内。这是不可妥协的
  目标，CI 与本地构建都在满足它。
- **构建自包含（软目标）**：构建过程是否零网络。目前 Python wheel 依赖始终
  通过 `pip install` 联网安装；仅浏览器与 OCR 运行时等大资产支持本地缓存
  复用（`build_cache/browsers`、`build_cache/runtime`），并非「从压缩包解压 wheel」。

发布以 CI（`release.yml` 及其 reusable workflows）为主路径，联网构建；本地 `-Offline` 是 CI 不可用
时的兜底，复用缓存而非从压缩包解压依赖。

## 完全离线重建

Linux/macOS 脚本暂未提供与 Windows `-Offline` 完全等价的离线模式；离线场景先在本机构建好浏览器缓存（`PLAYWRIGHT_BROWSERS_PATH`），用 `--skip-browser-download` 传入。

## 产物归档

三平台产物统一落点见 `artifacts/README.md`（`artifacts/release/<version>/`）。源码 ZIP 与 wheel 由 `tools/builders/build_source_archive.py` + `pip wheel` 独立生成，与便携版构建无关。
