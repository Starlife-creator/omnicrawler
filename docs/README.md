# OmniCrawler 文档导航

当前版本 **1.3.2**，配置协议 **v5**，覆盖率门禁 **≥75%**。

本页是仓库内文档的唯一索引入口。未出现在本页的 `docs/*.md` 视为孤儿页，会被
`tools/gates/check_docs_consistency.py` 拦截。新增或删除顶层文档时必须同步更新第 2 节。

## 1. 从这里开始

| 你是谁 | 先看这几篇 |
|---|---|
| 终端用户 | [用户指南](../OmniCrawler-用户指南.md)（从安装到排障的完整说明）、[低门槛使用指南](UX_GUIDE.md)、[FAQ](FAQ.md) |
| 运维 / 部署 | [安装、运行与平台矩阵](INSTALLATION.md)、[生产部署指南](PRODUCTION_GUIDE.md)、[生产运行、恢复与质量验收](OPERATIONS.md) |
| 桌面 GUI 用户 | [桌面运行、工作区与组件](DESKTOP_RUNTIME_1.4.md)、[桌面视觉与交互规范](GUI_DESIGN_2.1.md) |
| 插件作者 | [插件契约](PLUGIN_CONTRACT.md)、[插件作者指南](AUTHOR_GUIDE.md)、[SDK 使用指南](SDK_USAGE.md) |
| 代码贡献者 | 根目录 [CONTRIBUTING.md](../CONTRIBUTING.md)、[编码规范](CODING_STANDARDS.md)、[架构](ARCHITECTURE.md) |
| AI / 自动化脚本 | [Agent 使用指南](AGENT_GUIDE.md)（先取机器契约：`python tools/gates/check_agent_surface.py --json`） |

## 2. 现行文档

### 架构与设计

- [架构](ARCHITECTURE.md)：模块边界、执行模型与兼容性原则。
- [配置参考](CONFIG_REFERENCE.md)：YAML 配置协议 v5 字段全集。
- [编码规范](CODING_STANDARDS.md)
- [GUI 状态加载线程边界](GUI_STATE_LOADING.md)：直连点位基线、后台迁移触发条件与线程纪律。
- [MainWindow 拆分迁移计划](MAINWINDOW_REFACTOR.md)：组合根上帝对象的委派拆分路线与门禁口径。
- [能力成熟度矩阵](CAPABILITY_MATURITY.md)
- [支持矩阵](SUPPORT_MATRIX.md)
- [兼容与回滚](COMPATIBILITY_1.3.2.md)

### 安装、运行与运维

- [安装、运行与平台矩阵](INSTALLATION.md)
- [生产部署指南](PRODUCTION_GUIDE.md)
- [生产运行、恢复与质量验收](OPERATIONS.md)
- [可验证的数据交付](DATA_DELIVERY.md)：选择字段、预览和离线验收交付包。
- [离线检查结果与通知规则](OFFLINE_RESULT_REVIEW.md)：整次运行质量分面和通知预演。
- [困难 OCR 的有界重试](ADAPTIVE_OCR.md)：低质触发、预算、备选文本保留与强制复核。
- [发现清单与选择性补采](DISCOVERY_COVERAGE.md)：未跟随链接、拒绝原因、历史线索与安全重访。
- [低门槛使用指南](UX_GUIDE.md)
- [完全离线运行（本地模型）](LOCAL_MODEL_OFFLINE.md)：用 Ollama 等本机 OpenAI 兼容端点让 AI 增强能力「数据不出本机」；含能力边界声明、模型许可核对与三条明确不做。
- [FAQ](FAQ.md)

### 桌面与交互

- [桌面运行、工作区与组件](DESKTOP_RUNTIME_1.4.md)
- [可选组件管理](COMPONENTS.md)：离线信任、注册表事务、回滚和搬迁；**市场 recipe 装配与 Wheel-Pack 隔离子进程运行**（2026-11-19 起）。
- [2026-10-04 全面优化实施与验收](COMPREHENSIVE_OPTIMIZATION_2026-10-04.md)：**已归档（2026-11-19）**，入口页列出原文位置、仍有效的三条边界与未完成项的去处。
- [本地证据驱动的提取修复](REPAIR_WORKFLOW.md)：候选预览、分级应用、观察与恢复。
- [选定交付文档分析](ARCHIVE_ANALYSIS.md)：事实回链、可选模型解释和阶段恢复。
- [工作流参数化复用](TASK_REUSE_WORKFLOW.md)：试跑摘要、脱敏捕获、参数重填和重新验收。
- [公开论文下载验收](PAPER_DOWNLOAD_ACCEPTANCE.md)：选定失败重试、累计校验清单与市场插件停止证据。
- [桌面视觉与交互规范](GUI_DESIGN_2.1.md)

### 插件、模板与市场生态

- [插件契约](PLUGIN_CONTRACT.md)：插件 API v1。
- [插件作者指南](AUTHOR_GUIDE.md)：契约 2 插件从创建、私下分享到可选市场投稿的完整流程。
- [SDK 使用指南](SDK_USAGE.md)
- [模板市场固定样本试用](TEMPLATE_MARKET_TRIAL.md)：离线预演、样本验收与独立草稿。
- [已验的官方本地模板启动](VERIFIED_LOCAL_TEMPLATE_LAUNCH.md)：启动回执与验证边界。
- [2.0 SDK 与插件兼容政策](SDK_PLUGIN_2.0.md)
- [市场生态与分发协议](MARKET_ECOSYSTEM.md)：三栏（插件/模板/组件）多源聚合、四类下载通道、官方站与镜像站差异、换源提示边界
- [插件市场人工审核清单](PLUGIN_REVIEW_CHECKLIST.md)：`reviewed` 质量档的人工审核流程。
- [新增站点：优先模板，必要时插件](ADDING_A_SITE.md)
- [生态观察清单](ECOSYSTEM_OBSERVATION.md)
- [分布式与外部服务扩展](DISTRIBUTED.md)
- [发布说明固定格式](RELEASE_NOTES_FORMAT.md)

### 安全、打包与发布

- [安全与合规](SECURITY_AND_COMPLIANCE.md)
- [发布签名](SIGNING.md)：GPG 签名清单（已启用）、Windows/macOS 签名现状与原因、
  用户如何三层验证（SHA-256 / GPG / SLSA）、维护者如何配置密钥。
- [隐私政策与数据留存说明（终端用户）](PRIVACY.md)：本地数据清单、无遥测承诺、日志/缓存/凭据位置与卸载清理范围。
- [便携版构建（Windows / Linux / macOS）](PORTABLE_PACKAGING.md)：**只构建 Standard（不再构建 Full）**、组件装齐验证、三平台构建流程
- [Linux 用户级安装（应用菜单条目与图标）](LINUX_INSTALL.md)
- [Windows 便携版构建](WINDOWS_PACKAGING.md)
- [发布流水线故障排查手册](RELEASE_PIPELINE_TROUBLESHOOTING.md)：案例基于 v0.9.1 全轮次复盘，排查方法长期有效。

### 研究与规划

- [第二期对标与默认数据保真](BENCHMARK_PHASE2_FOLLOWUP.md)：已修、配置入口、兼容和后续验收。
- [两轮审计逐项对账](AUDIT_CLOSURE.md)：逐条记录证据、复验状态和仍未核实的范围。
- [组件消费者逐项对账](MARKET_COMPONENT_CONSUMERS.md)：当前目录声明、实际消费与待证边界。
- [离线对标重跑](BENCHMARK_REPLAY.md)：使用 `python -m tools.benchmarks.benchmark_audit_replay --help`（入口文件 `tools/benchmarks/benchmark_audit_replay.py`） 查看固定样本复跑参数。
- [成熟项目研究、融合映射与许可边界](RESEARCH_AND_FUSION.md)
- [优化实施方案（2026-09）· 已归档](archive/OPTIMIZATION_PLAN_2026-09.md)：W0–W9 实施记录与性能样本保留于此；现行优化方案与审查记录为维护者工作区文档，不在本仓库内。

### 自动化与 AI

- [Agent 使用指南](AGENT_GUIDE.md)：AI / 脚本接管 CLI 的调用面契约 —— 命令、参数、退出码、stdout 形态，
  以及哪些命令**不是** JSON（避免把 YAML / 文本当 JSON 解析）。

### 质量报告

- [代表性任务验收账本](TASK_ACCEPTANCE_LEDGER.md)：代表性工作流的逐项历史证据及复验入口。
- [首个任务旅程 · 人工走查清单](MANUAL_WALKTHROUGH.md)：第四阶段「人工走查」部分的可执行步骤，
  与自动回归 `tests/integration/test_first_task_journey.py` 构成双证据。
- [统一实机验收清单](RELEASE_ACCEPTANCE_CHECKLIST.md)：全部优化闭环后**一次**收拢的「真人上手」验收入口
  （先决条件 + A–F 六组条目），与上两篇构成「账本 → 走查 → 总验收」链条。

- [测试报告](TEST_REPORT.md)：近期源码验收、CI 与历史回归基线。
- [E2E 测试结果](E2E_TEST_REPORT.md)：历史本地 E2E 记录。
- [性能基准：可复现与公平对比](BENCHMARKING.md)：档位语义、复现方式、`ok`/`usable` 判据与已知限制。

### 架构决策记录（ADR）

索引与判据见 [`adr/README.md`](adr/README.md)（是什么／不是什么、只读纪律、新增步骤、
「没有后果的 ADR 不是决策记录」）。

- [ADR-000 模板](adr/0000-template.md)
- [ADR-0001 DuckDB 列白名单](adr/0001-duckdb-column-whitelist.md)
- [ADR-005 配置字段审计](adr/ADR-005-config-field-audit.md)

> ADR-001（插件市场 Catalog 托管与双仓就绪设计，状态已取代）与
> 任务创建体验重构 PRD（草案，目标已由"任务工作台"实现）已于 2026-09-20 移入
> [`archive/`](archive/README.md) —— 那里是决策追溯件，不代表当前行为。

## 3. 自动生成产物

以下位置由工具链写入，**不要手写编辑**：

- [docs/releases/](releases/README.md)：按版本存放的发布报告。`tools/releasing/bump_version.py` 在版本
  bump 时自动重命名旧报告并生成占位；**`tools/releasing/post_bump_steps.py` 补它没做的那几步**
  （`uv.lock` 的项目版本、本目录 README 的版本引用、`docs/*.md` 的 `> 适用版本：` 头、
  以及把发布报告草稿落成真实内容），并可用 `--check` **只读**核对是否还有遗漏；
  `tools/gates/check_docs_consistency.py` 会校验当前版本报告存在。

## 4. 归档（内容已冻结，不作为当前行为依据）

- [docs/archive/](archive/README.md)：历史审计、评估报告与旧版兼容文档。**描述的是过去的
  状态，不代表当前行为**，仅在追溯决策理由时查阅。

  注意：其中 `omnicrawler-evaluation-report/_shared/` 下存放随仓再分发的第三方字体与 JS 资产，
  根目录 `THIRD_PARTY_NOTICES.md` 依赖这些文件完成许可声明。清理归档时**不得删除该目录**。

### 归档入口（顶层桩页）

- [2026-12-07 文档更新快照](archive/2026-12-07-document-refresh/INDEX.md)

以下四篇正文已冻结进 `archive/`，顶层只保留**入口桩页**
（抬头标注「维护状态：归档入口」），供历史链接与工具链（版本刷新、一致性门禁、用例）继续解析：

- [2026-10-02 实机问题优化记录](LOCAL_OPTIMIZATION_2026-10-02.md)
- [2026-10-03 专项优化执行记录](OPTIMIZATION_EXECUTION_2026-10-03.md)
- [2026-10-03 专项优化基线](OPTIMIZATION_BASELINE_2026-10-03.md)
- [能力强度与依赖利用实施](DEPENDENCY_DEPTH_IMPLEMENTATION.md)：证据、OCR、浏览器与桥接契约的落地和验收边界。（2026-12-04 归档）

## 维护约定

`tools/gates/check_docs_consistency.py` 强制以下四条，防止文档再次腐化：

1. 本页必须被根目录 `README.md` 与 `CONTRIBUTING.md` 引用（防导航页变孤儿）。
2. `docs/` 下每个顶层 Markdown 都必须被本页收录（现行文档进第 2 节，归档入口进第 4 节；防文档变孤儿）。
3. `docs/archive/` 与 `docs/releases/` 必须各有一份门页 README。
4. 每篇现行文档首部须带版本元信息（适用版本 / 配置协议 / 维护状态）。
