# 纠正非空的投标截止日期（仅预览）

当旧规则唯一选中了答疑截止，字段并不为空，常规缺失检测不会触发。
这里增加一个明确的人工纠正入口，不修改默认检测、任务配置或生效规则。
它校验所选本地日期材料和人工声明的一致性，不核实发布者或操作者身份。

## 先准备本机材料

用单独的比较任务。保持同一任务路径、工作区、原规则和全部证据。
选择正式 `tender-review` 已核对的公告版本及标段，并把原件哈希、定位、收据和
独立人工核验记录留在本机。不要附带原始 XML、联系方式、密钥或自动生成的人工签名。

- 任务为 `extract.mode: html`，`item_selector: .lot`，唯一字段为
  `deadline: {selector: "p:last-child > time"}`，或已明确选错答疑的
  `time.demande-dinformations-complementaires`。前者是可复跑的对照规则，
  不是说线上以前使用它，也不是公告交付支持的选择器。
- 格式 1 的本地 JSON 为 `training` 一个对象和 `current`、`historical` 两个非空列表；
  每例提供不同的 `sample_id` 和正文、`url`、`html`。后两组须各自提供完整
  `expected: [{"deadline": "核验过的原始日期文本"}]`。训练样本允许不填 expected，
  如填则必须一致。不得通过删字段或虚构空值来触发生成。
- 训练 HTML 是 `omnicrawler.extraction.french_tenders.date_projection(rows)` 的原样结果。
  选同一标段，依次取投标截止和更早的答疑截止两行，每行是
  `(法文标签, raw, locator)`。只接受规范化的两日期投影、相同明确偏移，
  如 `22/07/2031 14:00:00 (UTC+02:00)`，不接受附注、其他属性或自拟片段。
  示例为合成时间，不是真实标注。
- 留出和历史样本只参与本地比较。另由未参与训练的人封存陌生案例和答案；
  这些不属于比较输入，不能把本地回放算首次盲测。

## 从草稿到复跑

```text
omnicrawler repair preview -c task.yaml --evidence dates.json --review-deadline
omnicrawler repair preview -c task.yaml --evidence dates.json --review-deadline correction.json
```

第一条只返回 `awaiting_annotation`。将其中 `annotation` 对象单独保存为 UTF-8 JSON。
由实际独立核验人对照原件填写 `operator_role`（仅接受 `independent_human`）、
`operator_ref`（本机留档代号，1–64 位字母、数字、下划线或短横线）、
`confirmed_utc`（UTC，精确到秒，末尾 Z）、`correct_value` 和
`public_training_dates`（确认所选日期是公开材料才设为 true）。
`approved_for_model` 默认 false，只有明确同意外发这一小段才设为 true。
不要更改原观察、任务或证据摘要。第二条仍不生成或应用规则。
`identity_verified: false` 表示只核对声明而非鉴别人或权限，缺失真实核验就停在草稿。

## 新入口的外发门槛

只有单个已配置并获准的提供方可用，不允许备选链。任务 `ai.privacy.allow_page_text`
和工作区 `ai_config.json` 的 `privacy.allow_page_text` 都必须是布尔 true。
工作区文件须为普通本地 JSON；重复键、字符串或数字均不代表同意。
纠正草稿绑定任务、证据及工作区相关权限、预算、路由和价格摘要；
有变更应由核验人重新审核。不能通过半自动补填人工声明来绕过复核。

为该任务提供以下本机配置，不要把真实配置、授权或原件加入示例：

- `ai.providers.<default_provider>.pricing` 必须明确 `currency`（USD、CNY、EUR、JPY、GBP 之一）
  和 `input_per_million`、`output_per_million`、`cached_input_per_million`、
  `cache_write_per_million`。输入、输出价格须为正，其余须显式非负。缺价不按免费处理。
  工作区可通过 `providers.<同名>.pricing` 或顶层 `pricing` 加严，币种须一致，取较高费率。
- 任务 `ai.budget`、工作区 `budget` 或相应提供方的 `budget` 必须至少有一处给出
  明确的正费用上限。所有有效正上限取最严值，同时检查 `maximum_cost`、`max_cost`；
  预算的 `currency` 如有声明也须与费率一致。沿用现有约定，数值 0 表示未提供该上限，
  不代表免费。字符上限、总 Token 上限及每次回复长度限制同样不得被放宽。
- 不截短指令或日期。按整个序列化请求的 UTF-8 字节数加 256 的协议余量估算保守输入上界，
  加上最大允许回复（不超过 256 Token，低于 64 则拒绝）检查总 Token 及费用。
  输入按普通、缓存读取和写入中的最高价格预留。此为本机准入预算，不是提供方结算凭证。
  提供方无可靠计量时留待核对。

### 单次批准的范围

每次命令最多尝试一次，不重试、不转交。仅在这个显式入口，发出请求前还要在同一受信任的
本机工作区排他占用该份批准。先验证权限、费率、预算和工作区，再写入并同步
`.deadline-consent-<规范化声明摘要>.used`，只记版本，不写身份、正文、路径或密钥。
摘要覆盖完整声明（含观察、纠正、证据、任务、物理工作区绑定、策略、核验人及确认时间）。
改文件名、键顺序、转义或缩进不能重用。工作区迁移或重建后应重新取草稿并核验。

取草稿、本地校验、预审未通过、离线复跑均不占用；校验通过不代表尚有外发机会。
已占用后即使中断、请求失败、用量未知或预览无法保存也不自动退还；
占用记录缺损时同样拒绝重用。先核对原请求与费用，确需再试须由真实核验人另行确认，
不得由程序改时间或身份来代签。该入口只检查声明一致性，不核实签署人身份。
请保护本机占用记录，不要删除或回退；这不是跨设备或抗本地篡改的全局计费保障。

另行批准后才可在已配置 AI、隐私和预算的任务上进行单轮生成：

```text
omnicrawler repair preview -c task.yaml --evidence dates.json --review-deadline correction.json --generate
omnicrawler repair replay -c task.yaml --evidence dates.json --from-preview PREVIEW --candidate-id ID
```

生成只把公开训练日期投影、已核准的正确值、固定字段/原规则和请求指令交给原提供方。
不发送任务、外部身份、样本地址、留出或历史内容。若任务配置变化，先重新核对草稿。
`deadline_review.provider_counts` 仅转录提供方返回的计数；未知不是零，也不证明真实计费。
使用返回的 `report` 路径和候选编号复跑。新预览以内容摘要命名，不覆盖原预览。
只有 `comparison.improves_safely` 为真且独立复跑一致，才考虑交给
`delivery tender-review` 的 `rule: {preview, candidate_id}` 再次预览；
仍须独立核对范围和确认，不能自动应用、发布或交付。
