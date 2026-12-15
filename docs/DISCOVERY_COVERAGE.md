# 发现清单与选择性补采

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行

记录质量只检查已经提取的内容。发现清单另行保存未跟随链接及原因，帮助定位深度上限、主题预过滤、follow_xpath、范围和安全规则造成的候选遗漏。深度边界页仍解析链接，但不会自动继续抓取。

清单中的“未跟随”包含符合配置预期的排除项，不等于确认这些地址都应该抓取。范围、安全规则和 robots 不因召回优先而失效。没有进入页面、API 或来源诊断的隐藏地址仍不可知，`site_coverage` 始终为 `unknown`，不生成虚假的全站覆盖百分比。

## 查看

GUI 的任务工具增加“发现遗漏与补采”：读取清单、查看拒绝原因与父页面、本页勾选、读取下一页。任务完成时若发现仍有缺口，日志会提醒；执行成功与发现完整性分别报告。历史遗漏可能过时，需要按运行 ID 核对。

```powershell
omnicrawler recovery --config task.yaml coverage --limit 100 --offset 0
omnicrawler recovery --config task.yaml coverage --run-id RUN_ID --limit 100 --offset 100
```

`gap_paths_total` 是本次清单路径数量；`known_discovery_gaps` 按子请求指纹去重，同一个链接可以有多个发现父页面。`gap_paths` 包含子链接、父请求指纹、拒绝原因和当前队列状态。已在当前工作区完成的子请求不再列为未解决项。输出明确给出 `truncated` 和 `next_offset`，分页最多每页 1000 项，底层已观察到的路径不会随显示分页截断。

发现决策属于指定运行；`workspace_frontier` 是当前工作区队列，包含待处理、处理中、失败与策略拦截。历史未解决路径单独列出运行标识，避免恢复运行后线索消失。旧运行没有逐链接清单时报告 `unrecorded_discovery_steps`，完整性为未知。来源内部没有提供诊断的过滤仍不可见。

状态文本的「结束细节」只补充同一已结束运行留存的主请求/页数截断及运行错误。活跃队列不是历史证据；缺少有效的同次回执时不猜原因。结束细节不改变覆盖判断、JSON 或便携交付标签。

## 只读核对两份已归档的清单

如果链接已走完，但你另有同一届次、同一范围、同一对象粒度的独立名录，可以检查主清单是否整组未见。先确认两份材料不是彼此的转载或镜像。**不要仅因为文件名不同就声明独立。**

限定为同一成功运行中两份本地 JSON 数组，`source.kind: file`，`source.local_files` 列出配置目录内的两个 JSON 文件名。可用配置示例：内置 JSON 提取（`item_path: "$[*]"`、`fields: {}`）和本地原文归档（`incremental.archive_raw: true`）。核验以实际归档和同序、逐行相等的七字段观察为准，不认证产生这批记录的提取器。每份最多 2,000 行、1 MiB，不得超过任务本身的响应限额。每行只含下列七个字符串字段，来源方法须先统一键和参与口径：

```json
{"scope_key":"spring-expo","period_key":"2026","entity_grain":"exhibitor","lineage_key":"roster","group_key":"hall-a","member_key":"org-02","participation":"included"}
```

前三项约定相同业务范围、时间窗和对象粒度；每份表只用一个稳定血缘标识 `lineage_key`，两表不同。组和成员用稳定键，不按相似名称推断。键非空、无首尾空白，最长 128 字符。`participation` 由来源方法明确给出：`included` 已核参与、`excluded` 明确排除（例如空位、撤出）、`unknown` 未核；后两类无成员时可给空字符串。

```powershell
omnicrawler recovery --config task.yaml coverage --run-id RUN_ID --independent-lists 1 2
```

上例显式声明已核来源独立，主清单是 `local_files` 的第 1 份，旁证是第 2 份；反向比较写 `2 1`。该声明不是系统验真（`independence: declared_only`）。仅复核所选运行的配置、任务、两份响应、归档摘要和逐行观察；不重新打开现场清单、发出请求或修改结果。两表至少有一个共同且无冲突的参与关系。材料不足、同源、跨届、混粒度、档案或回执不一致时不给出整组结论。

`group_check.groups` 只返回核查线索：`reference_row` / `primary_row` 从 1 开始，按本轮旁证 / 主清单的归档数组定位。主清单未出现的组如有独立的参与行，可标 `pending`，仍须核对范围与遗漏原因；空位、状态冲突、已有主体跨组等只标 `unknown`。优先列待核组，再按举证行排列，最多 100 组，超出标 `truncated`。`no_group_signal` 只指本次对照未见整组线索，不排除组内漏项。没有新企业计数、补采或自动入表；既有路径统计和 `site_coverage: unknown` 不变。

## 核对已归档的有限全称命题

```powershell
omnicrawler recovery -c task.yaml coverage --run-id RUN_ID --check-all 1 2
```

只问「**列出的每一个渠道**在指定时点是否都是某个值」。两个序号对应 `source.local_files` 的命题和检查记录，按实际顺序也可以是 `2 1`，不要同用 `--independent-lists`。与上面的双清单对照一样，需要这次成功运行的两份本地 JSON 数组、配置摘要、本地原件与同序观察回执。不是新的访问、购买或授权操作，不改变覆盖统计。

例如针对一个渠道，两个数组分别为：

```json
[{"subject_key":"sku17","variant_key":"size42","region_key":"east","method_key":"availability.v1","channel_key":"store-a","quantifier":"all","window_start":"2020-01-02T00:00:00Z","as_of":"2020-01-02T12:00:00Z","expected_value":"off","counterexample_value":"ready"}]
```

```json
[{"subject_key":"sku17","variant_key":"size42","region_key":"east","method_key":"availability.v1","channel_key":"store-a","lineage_key":"catalog-a","observed_at":"2020-01-02T11:00:00Z","valid_until":"2020-01-02T13:00:00Z","review":"verified","value":"ready"}]
```

- 命题每个渠道一行（1–100 个，不能重复），仅渠道可不同。明确对象、规格、地区、判定方法版本、预期值和与其互斥的反例值。时间均为上示 UTC 秒格式，须 `window_start ≤ observed_at ≤ as_of < valid_until`，且评估时刻不晚于运行结束。历史结论不代表当前状态。
- 检查记录最多 2000 行。除时间外都是最多 96 位的小写标识（首位为英文字母或数字，另允许 `_.:-`，不可用 `unknown/none/null/na/true/false`）。`review` 为 `verified`（输入方已核）、`unverified` 或 `unavailable`（不可达，可用空字符串作值）。来源相同的转载填写同一 `lineage_key`；它们不能跨渠道举证。核对的是归档行和输入方声明，不会认证来源独立或替你判断「预售」是否等于「在售」。
- `proposition_check.channels` 按命题顺序列出原因和两份数组的 1 起算行号。一个无争议反例即可 `refuted`，即使另一路无法访问。同一渠道中互斥的已核值为 `conflict`，不遮蔽其他渠道的明确反例。只有列出的所有渠道都逐项支持且无疑点才返回 `supported_in_list`，不证明现实渠道已列全。其他情况 `unresolved`：核查缺失、失效、同源或未确定的条目；无匹配反例不等于命题成立。

## 只问名册中后一年度的参与数是否较少

```powershell
omnicrawler recovery -c task.yaml coverage --run-id RUN_ID --fewer-listed 1 2
```

这是一次已完成运行的回看，不会停止采集、补采、删除、封存或发布。问题只限于这份名册列出的稳定 ID；不能外推到真实全集，或据此报告节省了多少次访问。沿用上面两份本机 JSON 数组和逐行回执的要求；按 `source.local_files` 依次给名册和观察的序号，也可 `2 1`。请勿与 `--independent-lists`、`--check-all` 同用。

两件均须为你获准使用的材料。先明确同一范围、每个 ID 至多代表一个对象的粒度、相同判定方法版本和相邻两个年度。示例名册：

```json
[
  {"scope_key":"spring","method_key":"audit.v1","entity_grain":"org","period_key":"2023","member_key":"unit-04"},
  {"scope_key":"spring","method_key":"audit.v1","entity_grain":"org","period_key":"2024","member_key":"unit-04"}
]
```

取名册文件最终字节的 SHA-256 小写值（含换行和空格），例如 `(Get-FileHash .\roster.json -Algorithm SHA256).Hash.ToLowerInvariant()`。观察数组每行重复对应名册行的五个字段，另外须有：

- `roster_sha256`：上述摘要。旧摘要不能用于修改过的名册。明示来源与审核只认输入声明，摘要仅绑定本次内容，不证明事实或身份真实。
- `participation`：`included`、`excluded`、`unknown`；`review`：`verified`、`unverified`、`inflight`、`failed`。例如两行都已审核，前者确认参与、后者明确排除，就分别填写 included / verified 和 excluded / verified。
- 年度须为四位数字，不晚于运行结束所在 UTC 年。其余四个标识为 1–96 个字符，小写英文字母开头，之后还允许数字及 `_.:-`，拒绝常见未知占位符。ID 按字面匹配，请先解决别名和歧义。跨范围、名册外 ID、错版或归档不可信时不提供数字界限。

同年相同 ID 只计一次，跨年分别计算。只有一致且已核的参与给下界，一致且已核的排除不进上界。无观察、未核、在途、失败、矛盾或未知，各占该年上界中的一名可能对象。即使同一 ID 另有一条肯定或否定，若还存在未核或失败的观察，也保守记为未决，不声称区间最紧。
`listed_comparison` 给出两份回执摘要和 `earlier` / `later` 的 `lower`、`upper`、排除及未决数；`witnesses` 按名册与观察的 1 起算原行号列出依据，不按路径页长截断。后一年度上界小于前一年下界时为 `fewer_in_list`；后一年度下界大于等于前一年上界时为 `not_fewer_in_list`；否则 `unresolved`。例如前一年恰有 100 名，后一年已确认 81 名，另有至多 18 名时可判较少，至多 19 名时仍未决。名册没有列出的对象不属于这个问题，`site_coverage` 仍为 `unknown`。

## 补采

先核对原因，必要时调整任务的深度、过滤或允许范围。GUI 在配置变化后需重新打开工具并重新读取。选择清单中的父请求指纹：

```powershell
omnicrawler recovery --config task.yaml retry-discovery --run-id RUN_ID --fingerprint PARENT_FINGERPRINT
omnicrawler run --config task.yaml --resume
```

`retry-discovery` 只将明确选中的 GET 父页面放回队列，不直接抓取被拒绝的子链接。一次最多选择 100 个不同父请求，选择无效、父页面处理中、带请求体或不符合当前范围/深度时，整批拒绝且不改变队列。入队和审计一起提交，原记录与人工编辑不被清除；实际重访继续经过 EgressBroker、robots、范围和资源预算。

本次重访请求正文，避免条件请求的 304 响应导致无法重新发现链接。成功完成发现后移除一次性标记，正常条件请求可以继续使用。人工修订来源产生重提取候选时，也继续发现链接，避免保护人工值同时截断采集路径。

失败抓取沿用 `recovery failures`、`recovery retry-failed`；已有待处理页面沿用 `resume -c <配置>`。补采不修改已有导出文件，不自动扩大任务授权范围，不自动判断全站总量。旋转文档、跨页表格和真实业务质量校准属于后续独立工作。

账本不保存敏感请求头。如果脱敏后无法还原父请求身份，补采预检明确拒绝，需用当前配置重建入口；不会报告实际未更新的请求为“已入队”。入队完成也不等于抓取完成，应在恢复运行后重新核对清单。

## HTTP 410 时定位上一批

`omnicrawler --json recovery failures -c task.yaml` 仍按失败请求分页。若最新已结束运行中，内置单机 GET 分页的后继请求有 HTTP 410 失败记录，返回项可附 `pagination_position`。其中 `status: confirmed_parent` 表示上一批已确认，`confirmed_sequence`、`failed_sequence` 分别是上一批和失败批的序号（从 1 开始）；`run_id`、`chain_id` 和 `parent_fingerprint` 供核对。这个对象不含网址、原始游标或异常文本。

只核对相邻两批、同一任务和配置、前一批已提交的抓取回执、明确声明的后继及真实入队记录。每次最多读取当前运行最近 1,000 条错误作旁证。证据缺失、记录矛盾、超出窗口或来源不支持时，位置为 `unknown` 或不附该字段。HTTP 410 本身不能证明令牌永久失效，也不保证前一页仍可访问。查询不会补抓、入队或改变重试策略；先核查来源能否继续使用已发放的后继，不要自行拼接下一页地址。
