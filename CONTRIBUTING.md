# OmniCrawler 贡献指南

感谢你对 OmniCrawler 项目的关注！本文档描述了参与开发需要遵循的规范和流程。

## 文档在哪里

完整文档索引见 **[docs/README.md](docs/README.md)**，按架构、安装运维、桌面交互、插件生态、
安全打包、质量报告、ADR 分区组织。改文档前先去那里定位，别在 `docs/` 里翻。

- **新增或删除 `docs/` 顶层 Markdown 时，必须同步更新 `docs/README.md` 的索引**，
  否则 `tools/gates/check_docs_consistency.py` 会判定为孤儿页并让门禁失败。
- `docs/archive/` 是历史归档，描述过去状态，不作为当前行为依据。
- `docs/releases/` 由 `tools/releasing/bump_version.py` 自动生成，不要手写编辑。

## 快速开始

```bash
# 克隆仓库
git clone <repo-url> && cd OmniCrawler

# 安装开发依赖
pip install -e ".[full,dev]"

# 安装 pre-commit hooks
pip install pre-commit && pre-commit install

# 运行测试
pytest

# 运行质量门禁（与 CI 同一范围；清单唯一来源是 tools/gate_registry.py）
ruff check src tests tools
mypy src/omnicrawler            # 全量，含 gui（已全包严格档）；排除项见 pyproject 的 mypy.exclude
python -m compileall -q src tests examples
```

## 质量门禁（红线）

所有提交必须通过门禁，任何一项不通过即不可合入。

**门禁清单只有一份**：[`tools/gate_registry.py`](tools/gate_registry.py)。CI 执行的就是这个清单，
本地自证走同一个入口——不需要读 workflow YAML 去猜该跑什么：

```bash
python tools/self_verify.py                        # static：干净检出即可跑（本机约 1 分钟，见下方说明）
python tools/self_verify.py --set static,tests     # 追加测试套件
python tools/self_verify.py --json evidence.json   # 写出机器可读的证据报告
```

`tests/unit/tools/test_gate_registry.py` 会断言清单与 workflow **双向一致**（漏登记 / 漏接线都会失败），
因此「文档漏写、CI 少跑」不会再悄悄发生——此前就发生过：CI 跑了 14 项，本文档只列了 5 项。

| 集合 | 何时能跑 | 内容 |
|---|---|---|
| `static` | 干净的开发检出 | compileall、ruff、mypy、模板校验，以及全部 `tools/check_*.py`（架构、SDK 契约、CLI 文档、文档一致性、编码与行尾策略、shell 脚本、网络边界、发布完整性、豁免预算、GUI 约定、编码规范、锁一致性、依赖一致性、GUI 测试布局与线程状态、主窗口体积、最小安装、市场内容、agent 面）——**具体条目以 `tools/gate_registry.py` 为准，本文档不重复记账**（写死的数量必然漂移） |
| `tests` | 同上（较慢） | 测试套件 |
| `coverage` | 先跑一次覆盖率统计 | 覆盖率下限与分组门禁（需 `coverage.json`；总体 `>= 75%`，长期目标 80%） |
| `install` | 逐 extras profile 安装 | 每个 profile 可独立安装且导入完整 |
| `release` | 有构建产物后 | SBOM 与许可护栏、产物体积预算 |

报告如实区分**通过 / 失败 / 跳过**，并且结论是**三态**：`passed` / `failed` / `unverified`。
跳过的三种来源都会写明原因：缺前置产物（`requires_file`）、需 CI 提供的参数（`needs_args`）、
或门禁**自己探测到运行环境缺能力**并以 `tools.gate_registry.SKIP_EXIT_CODE`（77）退出。
**跳过不会被当成通过**——全部跳过（或选中 0 条门禁）判 `unverified` 并返回非 0，
因为「一条都没跑」不等于「全部通过」。

第三种跳过专治**环境假红**：Git for Windows 的 bash 在被禁命名管道的沙箱里连启动都做不到，
`bash -n` 会对每个脚本返回非 0；不区分时 9 个没坏的脚本会被同时写成「语法错误」。
现在 `tools/gates/check_shell_scripts.py` 先探 bash 能力，探不通就以 77 退出并只跑结构检查——
**放行的只有「跑不了语法检查」这一件事**，pipefail / venv 守卫 / 版本断言 / extras 语义照旧判红。

pre-commit hooks 会在提交时自动运行 ruff 和 mypy，从源头防止退化。

## 交付自证：目标 → 门禁 → 证据链

本项目由「单人 + AI」维护，因此每批交付都必须**自带证据**——不是「我改好了」，
而是「这条命令跑出了这个结果」。提交说明与 PR 描述按三段写：

1. **目标（对什么负责）**：这批改动服务于哪条**最终效果**？说出具体条目，不要写「提升质量」；
   若属于项目优化方案，直接引用其章节号。
2. **门禁（机器判定）**：跑了哪个集合、结果如何（`python tools/self_verify.py --set static,tests`），
   以及新增/修改的测试**锁定了什么性质**。
3. **证据链（可复核）**：**实际执行过的命令 + 实际输出**（关键数字、失败再修复的过程），
   以及**剩余限制**与**与原原则的差异**——若触动了架构原则或既有约束，说明影响与理由。

### 什么不算证据

| 不算证据 | 为什么 | 应该写成 |
|---|---|---|
| 「已测试通过」 | 无法复核 | 跑 `pytest tests/gui`，贴出实际输出（收集项数、通过数与跳过原因） |
| 「行数下降了 70%」 | 用易得指标代替产品水平 | 改一个能力域需读的文件规模从千行级降到百行级 |
| 「工作量很大」 | 工作量不是成效 | 用户影响 / 证据强度 / 发生场景 / 改动风险 / 维护成本 |
| 「理论上不会影响 X」 | 推测不是验证 | 实测了哪个用例、观察到了什么 |

### 边界

- 触碰**架构原则**（见下节）时必须显式声明，不能夹带。
- 门禁只覆盖它能覆盖的：真实点击、视觉观感、实机便携性由人工走查补
  （见 [`docs/MANUAL_WALKTHROUGH.md`](docs/MANUAL_WALKTHROUGH.md)），两者互不可替代。
- 不确定的结论要写成「尚未验证」，不要写成「应该没问题」。

## 架构原则（宪法）

以下 6 条原则不可违反，触及前必须先说明影响并征得确认：

1. **分层隔离** — 按"差异来源"分层（source/template → fetcher → parser/extractor → transformer → exporter）
2. **Pipeline 只编排** — 九阶段管线只编排不干活，具体能力下沉到组件
3. **统一入口** — 所有外部调用经 ApplicationService，返回 dict DTO
4. **配置先编译为 Task IR** — 不得新增"跳过 IR 直接跑"的捷径
5. **持久化走 Repository Port** — 上层不得直接 import sqlite3
6. **异常隔离** — 单 URL 失败不拖垮整轮 run

详见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

## 问题反馈与讨论入口

仓库的 Issues 与 Discussions 一直是开着的，但「发现问题该去哪说」此前没有写在本文档里。
按下面的分流选入口；不确定时先开 Discussion，不直接提 PR。

| 你要反馈的 | 去哪里 | 写法要点 |
|---|---|---|
| 可复现的 Bug | Issue（`Bug 报告` 模板） | 填版本、操作系统、Python 版本、安装方式；附脱敏后的最小配置片段与错误日志 |
| 功能或改进想法 | 先开 Discussion（Ideas），有共识后再开 Issue 或提 PR | 说清要解决的问题与使用场景，不只写「希望加个 X」 |
| 使用问题 | Discussion 的 Q&A | 写明试过什么、期望什么结果 |
| 安全漏洞 | **不要**开公开 Issue，按 [`SECURITY.md`](SECURITY.md) 私下报告 | 见该文件给出的私密报告通道 |

Issue 模板在 `.github/ISSUE_TEMPLATE/` 下；新开 Issue 时按模板逐项填写即可。

## 提交流程

1. **创建分支**：`feat/`、`fix/`、`refactor/`、`docs/`、`test/` 前缀
2. **编写代码**：遵循类型注解规范（PEP 604 风格：`str | None` 而非 `Optional[str]`）
3. **补充测试**：新增功能必须带对应测试；可选/重型能力用 skip 优雅降级
4. **本地验证**：运行 `pre-commit run --all-files` 确保门禁全绿
5. **提交 PR**：PR 描述包含变更摘要、测试方式、是否触及架构原则
6. **代码审查**：至少 1 人 approve 后合入；架构变更需 2 人 approve

## PR 行为约束

- **PR <= 400 行**（目标占比 >80%），大型重构拆分为多个 PR
- **不跳过 hooks**（不使用 `--no-verify`），除非用户明确要求
- **不引入未使用导入**，不吞咽异常
- **日志用英文**，GUI 用户提示用中文，异常消息用英文

## 插件与模板贡献

插件和模板首先是作者拥有的文件夹。作者完成内容并签署整个目录后，既可以私下分享，
也可以选择投稿市场；上传不是生成可分享包的前置条件。

### 普通贡献者

1. 新插件使用契约 2 脚手架，入口为 `handle(operation, payload) -> dict`；不要为新插件使用
   `register(registry)` 旧契约。
2. 在本地工作目录完成 `plugin.py`、`plugin.yaml`、`listing.md` 和测试；模板完成
   `template.yaml`、`listing.md` 和必要的验证素材。
3. 运行本地审计和契约测试，确认权限、域名、输入文件、依赖、许可与实际行为一致。
4. 使用自己的本地身份签署整个目录，生成 `package.manifest.json`、
   `package.manifest.creator.sig` 和 `creator.identity`。
5. 需要市场发布时，明确接受 DCO，把同一份创作者签名包提交到市场仓库的
   `submissions/`。贡献者不得修改正式目录、作者记录、catalog 或维护者签名。

创作者签名证明包来自某把创作者密钥，但不代表市场审核或项目背书。

### 市场发布

外部 PR 的 CI 只进行规范 JSON、签名、哈希、路径、AST/YAML、依赖、许可、凭据泄漏和
DCO 静态检查，不 import 或执行投稿插件。维护者人工固定 manifest 哈希并完成审核后，
才在冷签名环境对同一份 manifest 原始字节复签。只有维护者整包签名和 catalog 签名都
有效的条目才属于市场发布态。

更新必须由同一创作者指纹签名，使用严格递增的 SemVer；禁止同版本覆盖、降级和换密钥
接管。完整流程见 [`docs/AUTHOR_GUIDE.md`](docs/AUTHOR_GUIDE.md) 和市场仓库的
[`CONTRIBUTING.md`](../OmniCrawler-market/CONTRIBUTING.md)。

### 安全边界

- 插件默认在独立子进程中运行，能力通过 SDK 代理；`in_process` 是限时、显式的高风险申请。
- **OS 隔离按平台分层，不可一概而论**：
  Linux 在导入前安装 Landlock（ABI 1+，实现以 ABI 4+ 为目标）文件与 TCP 网络规则；
  macOS 通过 `sandbox-exec`（Seatbelt）profile 启动；
  **Windows 的 AppContainer / Job Object 仍未接线 —— 探测可用不代表 OS 隔离已启用**。
  因此不能把子进程边界描述成对任意恶意代码的绝对隔离。
  详见 [`SECURITY.md`](SECURITY.md) 与 `docs/SECURITY_AND_COMPLIANCE.md`。
- 私钥、Token、Cookie 和真实凭据不得进入包、日志、测试素材或仓库。
- 网络和文件访问必须使用最小权限与精确白名单；权限扩大需要用户重新确认。
- 模板虽然不执行 Python，也必须经过整包签名、凭据、域名和数据来源条款检查。

## 测试规范

- 测试框架：pytest
- 测试目录：`tests/`，与 `src/` 结构对应
- 命名：`test_<module>.py`，测试函数 `test_<behavior>`
- 因环境缺失依赖而不可跑的测试用 `skip`（带原因），不要注释掉或删除
- 核心模块覆盖率目标 >= 85%

## 文件落点速查

| 你要做什么 | 放在哪里 | 不放在哪里 |
|-----------|---------|-----------|
| 某站点的特殊字段 | source/template 层 | 通用 parser |
| HTTP/浏览器/流式差异 | fetcher 层 | pipeline |
| PDF/OCR/语法解析 | parser/extractor/processor（富文档解析在 `document-workbench` 插件内） | fetcher |
| 字段清洗/归一化 | transformer | exporter |
| 输出格式（CSV/JSON/DB） | exporter | transformer |

## 构建与发布

**Windows 便携版构建详见 [`docs/WINDOWS_PACKAGING.md`](docs/WINDOWS_PACKAGING.md)。**
下面是最关键的规则：

1. **版本号有两处存储、一个改法**：
   `pyproject.toml` 的 `[project].version` 是**官方唯一权威来源**（包元数据、构建脚本与 `bump_version.py`
   都以它为据）；`src/omnicrawler/_version.py` 的 `__version__` 是运行期读取用的镜像值
（叶子模块，`omnicrawler.__version__` 只是对它的惰性 re-export）。
   ★ **两者必须一致**，差开会被 `tools/gates/check_docs_consistency.py` 与构建脚本同时判红。
   改版本**只能**用 `tools/releasing/bump_version.py`，不要手改任一侧。
2. **修改版本号是独立操作**：使用 `tools/releasing/bump_version.py`，不与构建、测试、修复混在一起。
3. **产物归档**：所有构建产物放入 `artifacts/` 版本化目录，规则见 [`artifacts/README.md`](artifacts/README.md)。

### 快速构建命令（离线模式）

```powershell
# 当前版本号由源码决定，不要手动传入版本号
$python = "$PWD\.venv\Scripts\python.exe"

# 便携 ZIP（2026-12-04 起只有这一种形态，`-Edition` 参数仍可省略）
.\build_windows.ps1 -Offline -BuilderPythonPath $python `
  -BuildRootPath "$PWD\artifacts\build\{version}-r1" `
  -ReleaseOutputPath "$PWD\artifacts\release\{version}" `
  -BrowserCachePath "$PWD\build_cache\browsers"

# 源码 ZIP + wheel
.\.venv\Scripts\python.exe tools\builders\build_source_archive.py
```

### 产物清单

每次构建生成 4 类产物，路径规则详见 [`artifacts/README.md`](artifacts/README.md)：

| # | 产物 | 典型路径 |
|---|------|---------|
| 1 | 便携 ZIP（唯一形态） | `artifacts/release/{version}/OmniCrawler-{version}-Windows-Portable.zip` |
| 3 | 源码 ZIP + wheel | `artifacts/python/{version}/OmniCrawler-{version}-Source.zip` |
| 4 | 完整便携目录（压缩前） | `artifacts/build/{version}-{edition}-rN/release/OmniCrawler/` |

## ADR（架构决策记录）

重要架构决策请记录到 `docs/adr/` 目录，使用模板 `docs/adr/0000-template.md`。

ADR 内容包括：上下文、决策、替代方案、后果。一旦写入不可修改（只能标记为 Superseded）。
