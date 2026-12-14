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

## 核对同一事件各标段的阶段记录

    omnicrawler compare-runs -c job.yaml BEFORE_RUN AFTER_RUN --event-history phase --json

这个只读模式逐次核对两个运行之间的来源原件、观察回执和字段轨迹（含首尾）。例如同一项目二标先获批、再排班、最后撤回，不影响一标。只显示来源写明的阶段，不把排班当成实际运行，不发通知、不登记调度，也不改原交付。不能和 `-o`、字段时钟或时效选项混用。

`source_stage_v1` 要求原配置有稳定的 `project.task_id`，开启 `updates` 并采用 `coverage: observations`，用 `identity_fields: [event, lot]` 依次声明事件和范围两个字段。字段名可换；两个键和阶段列均须是 JSON 直接同名路径，例如 `phase: {path: phase, preserve_null: true}`。只支持配置同目录显式列出的一个本地 JSON 文件（例如 `source: {kind: file, local_files: [input.json]}`，不支持独立输入根目录、显式种子或网络来源），列表路径限 `$[*]` 或 `$.items[*]`。每轮须为同一原始请求、一次 200 且保留原始归档，字段的路径、规则、位置和原值都必须能对上。连续 2–8 次成功运行，最多 256 个不同组合。缺少可核对的原件、运行中断、口径变化或只有条件核验时，返回 `needs_review`，不发布部分轨迹。

阶段只认精确标签 `proposed`（提议）、`discussed`（讨论）、`approved`（获批）、`scheduled`（排班）、`postponed`（延期）、`withdrawn`（撤回），也接受括号内中文。按 `tracks[].identity` 区分双键，以 `run_id` 在 `sources` 中回查观察时间、来源摘要及请求指纹，`position` 为该次输入数组内从 1 开始的位置。版本仅在所选窗口的一段连续观测中有效：同一阶段复用版本，阶段变化时指向上一版本。未观测到该行、字段缺失、空值或不认识的标签都只记待证，不推断撤回；缺口后的观测不自动衔接。回放按采集时间，不推算业务生效日，不证明来源声明真实。

## 延期后，下一份应查什么议程？

    omnicrawler compare-runs -c job.yaml BEFORE_RUN AFTER_RUN --agenda-preview --json

这是对所选历史窗口的**离线预览**，不是定时任务。只回答：原有规则下，是否还应核对一份正式修订议程？不要据此认定会议已举行、发布方真实，或程序已获准访问其他来源。没有这个选项时，普通对比、字段时钟、事件回放和既有调度都不变。

采集前，在上节的本地 JSON 配置中加入规则。限一个同目录文件，以下文件名与 `source.local_files` 一致；不要把规则放进来源数据。用原任务的启动回执核对配置，事后修改时间窗、费用或目标不能用来追认旧结果。

```yaml
task:
  agenda_watch:
    version: 1
    event: "M"
    lot: "A"
    source_file: input.json
    material: revised_agenda
    earliest_at: "2030-01-10T09:00:00+08:00"
    latest_at: "2030-01-15T17:00:00+08:00"
    interval_seconds: 3600
    cost_per_check: 2
    budget: 10
```

沿用 `identity_fields: [event, lot]`，每次一行，正好直取 `event`、`lot`、`phase`、`revision`、`agenda` 五列（均为同名路径，保留 null）。首轮例如：

```json
{"items":[{"event":"M","lot":"A","phase":"scheduled",
  "revision":{"id":"R1","start_at":"2030-01-20T10:00:00+08:00","replaces":null},
  "agenda":{"id":"D1","kind":"agenda","status":"published","event":"M","lot":"A",
    "revision":"R1","start_at":"2030-01-20T10:00:00+08:00","replaces":null,
    "items":[{"id":"a","title":"审议一月预算"}]}}]}
```

- 第二轮须在原计划时间前明确延期：`phase: postponed`，例如版本 R2 指向 R1，开始时间推迟到 1 月 27 日，`agenda: null`。只变标签、不写前件、不明确时区均不产生建议。再次延期须指向上一版本；旧建议失效，不重置总额度。明确撤回须保留当前版本、`agenda: null`，不再建议检查。
- 之后另一次成功采集才可核对新版材料：仍为延期阶段及当前版本，议程类型 `revised_agenda`、新 ID、`replaces: D1`、`status: published`，事件、标段、版本与开始时间精确一致，含 1–64 条有确定编号及标题的事项。原版及新版事项都必须只有编号和标题。标题限至少两个汉字、或至少两个以单个空格分隔的纯英文单词，可带阿拉伯数字。单独链接、相对路径、含链接或标点的混合标题均留待复核；草案、错标或缺失原件不算取得。此窄模式不接收同轮发布、结案后另起一轮、脱敏投影或多行来源。
- 以末次成功运行的结束时间为准，不看今天的时钟。只接收有唯一开始和结束事件、时间不重叠、结束摘要一致的原生运行；同轮须先锁定配置再取得原件，交付阶段须覆盖提交及输入回执，结束与封账跨越截止时暂不下结论。窗口最长 31 天，间隔 60–86400 秒，费用为自定正整数单位，总额至多 10000。首个建议时点取“首次延期核验后一个间隔”和最早时间中的较晚者，之后只列同一时间表内下一格；再延期不重领格数。五格只是上限，不代表已经执行、花费或实际触发。超过截止仅表示窗口内未核到合格材料；迟到时另记首次观察与核验时间，不倒填为按时。
- `sources` 给出各轮请求指纹、原件与历史 JSONL 摘要。核对原始归档、字段轨迹，并从当时的无人工编辑记录重建同平台单行 JSONL 与当轮交付回执比对，不把今天覆盖的输出当作历史原件，也不重算过去的全工作区状态。任一环无法核对时只返回 `needs_review`。此入口不发通知、不写事实、不授权执行，不可搭配文件输出或其他对比模式。

## 对照通知规则

    omnicrawler preview-notifications history.json

输入包含 history、previous_policy 和 proposed_policy。history 是同一个实体从初始基线起的顺序观察，每条含 observed_at（ISO 时间）和 data（当时的对象）；规则用和任务配置相同的通知策略字段。报告区分会发送、被抑制和证据不足，给出原因。预演不改生产规则、基线和队列，不发送通知。它不读取线上发送回执；不要把模拟结果当成实际投递证明。
