# 离线检查结果与通知规则

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行

## 全量结果质量分面

    omnicrawler result-facets -c job.yaml --run-id RUN_ID --status unassessed --limit 20

计数和记录 ID 来自同一个只读运行快照，而不是当前 CSV 页。质量分类包括 valid（已检查且无需复核）、review（需要复核）和 unassessed（未评价或无法读取评价）。未指定运行则取最近启动的一次。预算超限时 counts 为 null，reason 解释原因，不把未统计写成零。默认至多处理 10,000 条、读取 16 MiB 持久化文本。

## 在桌面核对记录的运行时间线

在「结果与复核」选中记录，打开证据查看器，再点时间线的「刷新」。如果该记录有运行 ID 且交付工作区里有对应日志，时间线显示那次运行的全部动作，不只限于当前记录。可以用「运行」下拉框切换；刷新不会换成别的运行，所选日志已移走时不显示其他日志代替。

直接拖入 CSV 时仍可查看配套 JSONL 的记录证据，但文件本身不能证明它属于哪个工作区，证据查看器不会借用当前编辑任务的运行日志或重提取候选。

## 比较两次运行的删除记录

    omnicrawler compare-runs -c job.yaml BEFORE_RUN AFTER_RUN --json

后一次运行的 `after_run_status: "succeeded"` 不等于所有请求都已完成。若当时的队列仍有处理中、被拦截或其他未完成的请求，`deletion_confirmation_reasons` 会含 `collection_incomplete`。消失的记录计入 `possibly_removed`（`confirmed: false`），而非 `removed`；已实际观察到的新增记录仍会列出。稍后清空或跑完工作区队列不会改变这份历史报告。不要仅凭进程退出码判断某条记录已删除。

## 对照通知规则

    omnicrawler preview-notifications history.json

输入包含 history、previous_policy 和 proposed_policy。history 是同一个实体从初始基线起的顺序观察，每条含 observed_at（ISO 时间）和 data（当时的对象）；规则用和任务配置相同的通知策略字段。报告区分会发送、被抑制和证据不足，给出原因。预演不改生产规则、基线和队列，不发送通知。它不读取线上发送回执；不要把模拟结果当成实际投递证明。
