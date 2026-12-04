# 能力强度与依赖利用：实施与验收记录 —— 归档入口

> 适用版本：1.2.7 · 配置协议：v5 · **维护状态：已完成并归档（2026-12-04）**

完整原文已按原始字节归档至
[历史记录](archive/2026-12-04-consolidation/DEPENDENCY_DEPTH_IMPLEMENTATION.md)
（原文 27788 B，sha256 已核对一致）。
历史结论仅对应原日期、提交 `f3278e3` 与环境，**不因归档升级为当前验收通过**。

## 为什么归档

它记录的是一轮**已完成**的优化实施与验收（「本轮保留主架构和依赖版本，落实确定性缺口」），
通篇是当时的过程与证据。继续以正文形式留在 `docs/` 下，会让读者把它当成「当前状态」。
按本仓惯例（见 [`archive/README.md`](archive/README.md)）改为归档入口。

**未完成项不会因归档而消失**，仍登记在下列现行文档：

| 想看什么 | 看哪里 |
|---|---|
| 当前状态与待办（唯一真源） | [`TASK_ACCEPTANCE_LEDGER.md`](TASK_ACCEPTANCE_LEDGER.md) |
| 当前能力成熟度与未验范围 | [`CAPABILITY_MATURITY.md`](CAPABILITY_MATURITY.md) |
| 发布前必须满足的条件 | [`RELEASE_ACCEPTANCE_CHECKLIST.md`](RELEASE_ACCEPTANCE_CHECKLIST.md) |
| 测试范围与结论 | [`TEST_REPORT.md`](TEST_REPORT.md) |

## 原文里仍然有效的一条边界（提炼，不是改写）

**Paddle 隐式管理的模型缓存、远端同名内容与系统默认 Tesseract 可执行文件的实际解析路径
没有完整内容身份，仍不宣称可自动追踪**；此类变化需要显式重跑，或提供有稳定版本/内容身份的组件。
