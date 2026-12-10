# docs/archive — 归档区（内容已冻结）

> **本目录下所有内容描述的是历史状态，不代表当前行为。**
> 查阅当前行为请以 [文档导航](../README.md) 第 2 节的现行文档为准。

## 为什么保留

这些材料记录了当时的决策理由、审计过程与评估结论。删除会丢失可追溯性，因此保留在仓库内，
但从现行文档索引中移除，避免被误当作操作依据。

## ⚠️ 阅读前必读：许可陈述同理（AGPL 时期的历史文本）

归档中的评估报告、审计产物写于**AGPL-3.0 时期**（例如
`omnicrawler-assessment/omnicrawler-assessment.html` 的「版本 0.3.0 · AGPL-3.0」）。
其中一切「本项目许可」的陈述**都不是现状**：当前许可为 **Apache-2.0**
（见仓库根 `LICENSE` 与 `pyproject.toml`）。

按**归档只读纪律**，归档件原文**一律不改写**；本声明是唯一权威口径。
★ 注意区分：`omnicrawler-evaluation-report/_shared/js/LICENSES.txt` 里的 AGPL 字样属于
**随仓分发的第三方组件许可正文**（逐字取自上游），**不是**本项目许可陈述，**不在**本声明范围。

## ⚠️ 阅读前必读：版本号经历过重置

`docs/archive/releases/` 下的 `RELEASE_REPORT_1.x` / `2.x` 属于**旧编号体系**。

当前版本线为 **1.3.2**（见 `pyproject.toml` 与 `src/omnicrawler/_version.py`）。
归档中的 `RELEASE_REPORT_2.3.1.md` 等文件版本号虽然"更大"，但**时间上更早**，
把它与当前 1.2.5 做任何大小比较都是错的。当前版本的发布报告位于
[`docs/releases/`](../releases/README.md)。

## 内容构成

| 路径 | 内容 |
|---|---|
| `compatibility/` | 旧版本（1.1.2 起）的兼容性与迁移说明，共 17 篇 |
| `releases/` | 旧编号体系下的发布报告（1.0.0 – 2.6.0），共 18 篇 |
| `audit-20260805/` | 2026-08-05 全量代码审计报告，含各子模块报告与自身 README |
| `final-release-audit-20260725/` | 2026-07-25 发布前审计，含 SHA256SUMS |
| `omnicrawler-assessment/` | 项目评估 HTML 报告 |
| `omnicrawler-evaluation-report/` | 项目评估 HTML 报告（含第三方静态资产，见下） |
| `OPTIMIZATION_PLAN_*.md`、`optimization-plan-v3.md` | 历史优化方案与跟踪记录 |
| `ADR-001-plugin-catalog.md` | 已取代的插件市场托管 ADR（2026-09-20 冻结；现行为 `MARKET_ECOSYSTEM.md` / `PLUGIN_CONTRACT.md`） |
| `WIZARD_UX_PRD.md` | 任务创建体验重构 PRD 草案（2026-09-20 冻结；目标已由"任务工作台"实现） |
| `OmniCrawler-0.5.0-*.md` | 早期 Agent 上下文与提示词存档 |
| `omnicrawler-final-summary.html` | 历史总结报告 |

## ⚠️ 禁止清理的部分

`omnicrawler-evaluation-report/_shared/` 下存放**随仓库再分发的第三方资产**：

- `_shared/js/mermaid.min.js`（MIT）
- `_shared/js/echarts.min.js`（Apache-2.0）
- `_shared/fonts/*.ttf`（Instrument Sans / JetBrains Mono / Outfit，SIL OFL 1.1）

根目录 [`THIRD_PARTY_NOTICES.md`](../../THIRD_PARTY_NOTICES.md) 通过引用这些路径完成许可声明。
**删除该目录会让许可声明悬空，造成合规缺口。** 任何清理动作都必须先处理许可声明。

## 2026-12-04 归档：能力强度与依赖利用实施

[原文](2026-12-04-consolidation/DEPENDENCY_DEPTH_IMPLEMENTATION.md) —— 27788 B，
sha256 见同目录 `MANIFEST.tsv`，归档后已重算比对一致。

顶层 `docs/DEPENDENCY_DEPTH_IMPLEMENTATION.md` 保留为**入口桩页**（标注归档状态），
供历史链接与工具链继续解析。

归档理由：它是**一轮**已完成优化的实施与验收记录（原文通篇「本轮…」），
继续以正文形式留在 `docs/` 下会被当成当前状态。

---

## 维护约定

- 新文档默认不进归档区；确需归档时在文件首部标注冻结版本与归档日期。
- 本门页由 `tools/check_docs_consistency.py` 校验存在性，请勿删除。

## 2026-10-04 全面优化前快照

[快照索引](2026-10-04-before-comprehensive/README.md)：归档完成记录及所有现行文档修改前原文。混合文档保留规则和未完成条件；完整哈希清单在维护者 user-test-runs 全面优化 evidence/documentation-archive.json。

