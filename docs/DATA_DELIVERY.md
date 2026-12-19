# 可验证的数据交付

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行

从已结束的指定运行中选择要交付的字段：

    omnicrawler delivery create -c job.yaml --run-id RUN_ID --field id --field price -o results.zip
    omnicrawler delivery verify results.zip

数据 ZIP 包含所选字段组成的 JSONL 和清单。示例的 id、price 应换成任务实际字段名；字段名按原始 JSON 对象的顶层键匹配。显式选入对象时，其内部字段也会按当前交付脱敏规则处理。内容来自只读数据库快照，目标路径须为新文件。

插件记录批次的预览和交付是两步。已结束的批次仍可用 `delivery view-preview` 查看选定字段；`delivery create` 无论按字段还是命名视图，都要求该运行成功、已封存且原选来源的数量和摘要与投影回执一致。未封存、取消或回执不一致时不创建 ZIP。切换配置不会改变已有批次的封存状态。普通非批次运行仍可交付部分结果；旧包无需原数据库即可继续离线验证。

收件人可将 ZIP 移到其他目录离线验证：核对成员、SHA-256、行数、字段类型，并区分缺失与 JSON null。运行已失败、取消，或可见信息表明范围未跑完时标为 partial；其余标为 not_asserted，并未声称覆盖全部来源。验证通过只表示文件与清单一致，不是发行者认证，也不能防止整份 ZIP 与清单一并被替换。当前版本每包仅一个表，最多 256 MiB；单行最多 4 MiB。

`delivery verify` 不核对 ZIP 外的 CSV、XLSX 或 `summary.json`。需要成套使用这些文件时，请等同一次运行的导出结束，
保留一整批副本和可信的逐文件摘要，不要混用不同运行的同名文件。

## 同时交付原始标价和数额

做金额比较时可以把同一输入取两次，而不必在计算方便和原貌之间二选一：

```yaml
extract:
  mode: html
  fields:
    price_raw: {selector: .price, type: text}
    amount: {selector: .price}
quality:
  normalize:
    types: {amount: money}
```

输入 `£51.77` 时，原始标价字段保留 `£51.77`，数额字段为 `51.77`。宿主不把 `$` 推定为 USD，也不做汇率换算。原始标价是抽取的显示文本（不是原始 HTML 字节）。`type: string` 与 `type: text` 都能阻止类型推断覆盖文本；如果显式在 `quality.normalize.types` 将同一字段配置为 `money`，则以这条清洗配置为准。没有声明文本契约的旧字段仍按原规则推断。内置的电商价格追踪模板已同时提供 `price` 和 `price_raw`；不因此给其他任务的 CSV 添加列。

**如何保留已有的 `price_raw` 字段？** `_raw` 后缀本身不指定类型。自动生成的标价列与已有字段重名且值不同时，系统会给标价列另取名字。例如同一行的 `price` 为 `$51.77`，另有供应商字段 `price_raw` 为 `£49.00`。如果只有这两列、均未声明类型且都被识别为金额，原字段会分别给出 `51.77` 和 `49`，两份标价分别保存在 `price_raw_2` 和 `price_raw_raw`。实际列名见记录证据的 `_normalization.<字段名>.source_display_field`，不要依赖固定后缀。要让供应商字段直接保留 `£49.00`，请在 `extract.fields.price_raw` 中声明 `type: text`，并确认 `quality.normalize.types` 未将该字段指定为 `money`。

## 命名视图

在 JSON 文件中保存字段顺序及可选质量状态，例如：

    {"version":1,"name":"review-small","fields":["price","id"],"quality":["review"]}

    omnicrawler delivery view-save view.json --view-dir work/delivery_views
    omnicrawler delivery view-preview -c job.yaml --run-id RUN_ID --view review-small --view-dir work/delivery_views
    omnicrawler delivery create -c job.yaml --run-id RUN_ID --view review-small --view-dir work/delivery_views -o results.zip

预览和交付使用同一投影及过滤逻辑。预览遇到扫描或显示限额会明确标注截断。字段缺失不会补成 null。超过输入或输出限额的正式交付会报错，不留下一个看似完成的 ZIP。

需要从对象中只交付部分子字段时，使用版本 2 的命名视图。

    {"version":2,"name":"monthly","fields":["id"],"field_paths":[["amounts","net"],["amounts","tax"]]}

路径的每一段匹配一个 JSON 对象键。上例保留 `amounts` 下选中的两项及原有层级。选择 `fields` 中的 `"amounts.net"` 则匹配名为 `amounts.net` 的顶层键。对象与它的子字段不能同时选中。路径可以穿过对象，数组作为整体选取；选中对象或数组字段会包含其完整内容。版本 2 交付包在清单中对选中的子字段分别记录路径、类型及缺失计数，接收端需要支持该版本。

## 交付研究复现包或备份

`research-package` 和 `backup create` 不是字段交付：它们也会纳入工作区输出、已有状态数据库等内容。只需分享选定字段时请用上面的 `delivery create`。

复现包和备份可在同一路径重新生成，即使目标在工作区的 `output/` 中，也不会把目标 ZIP 本身收进去。新包关闭且算出整包摘要后才替换旧包；创建失败不会覆盖上次的副本。收件人可用 `omnicrawler backup restore 包路径 --target 空目录` 校验并恢复。清单核对的是每个文件实际写入的字节，不表示所有源文件都来自同一时刻；如果各文件必须属于同一批次，请先等写入任务结束。

恢复后，先进入接收目录，用 `omnicrawler status -c project/config.redacted.yaml` 查看归档的运行。有状态库且任务配置可在本机加载时，即使原工作区已移走，也可以用相同配置和归档的 run ID 执行 `delivery create`，不必重抓。新包的这份配置把项目根和工作区都指定为配置所在目录；`project/config.source.redacted.yaml` 仅保留发送端的脱敏设置供对照，不要用它定位恢复的数据库。旧包如果没有这份对照文件，请先复制其脱敏配置，在同目录的副本里把 `project.root` 与 `project.workspace` 都改成 `.` 再查看。

查看已存结果不等于可以原样续跑。原始输入、自定义目录、外部依赖、插件和凭据可能不在包内；历史记录中的路径也不会被重写。确需续跑时，先逐项检查，在恢复目录的副本中用 `omnicrawler resume -c project/config.redacted.yaml`。如果创建包时没有状态库，就没有可恢复的历史运行。
## 交付脱敏

在桌面版「设置 → 交付脱敏」配置 Profile。GUI 和 CLI 共用应用数据目录下的设置。新任务默认按 Profile 处理交付副本。既有任务可添加 `outputs.privacy: {}` 启用相同设置，分享用的 `delivery` 命令默认应用 Profile。

组件的 JSON 结果可用 `components run --delivery-config task.yaml` 应用同一策略。

任务配置可以覆盖默认动作和敏感类型，也可以按精确路径加例外。例如以下规则删除供应商内部备注，保留订单编号。

```yaml
outputs:
  privacy:
    enabled: true
    action: label
    kinds: [email, phone, id_card, bank_card]
    rules:
      - path: [supplier, internal_note]
        action: remove
      - path: [order_id]
        action: keep
```

`label` 替换为带类型的标记，`mask` 部分遮盖，`remove` 删除字段或正文中的匹配片段，`alias` 生成同项目内稳定的代号。桌面版选择代号时会在宿主凭据库保存密钥。无界面环境可通过宿主凭据 `delivery_privacy_alias_key` 配置。字面上含点的字段名使用单个路径段。

模板可以通过 `extract.fields.<字段名>.sensitive_type` 标注邮箱、手机号等字段类型。交付策略据此完整处理字段值。宿主代号密钥由应用使用，任务和插件的凭据授权均无法引用。

预览与交付包使用同一策略，导出回执附带规则摘要和处理计数。含脱敏回执的 ZIP 使用交付协议 v3，可在支持 v3 的应用中验证。原始工作区、附件和历史备份留作本地复核，分享时选择本次交付文件或指定字段的交付包。

## 把网页正文读成 Markdown，而不是导出结果表

    omnicrawler delivery page-markdown -c job.yaml --run-id RUN_ID -o pages.md
    omnicrawler delivery page-markdown -c job.yaml --run-id RUN_ID --record-id RECORD_ID -o one-page.md

这两个命令只读指定运行已产生记录的 HTML 来源。一个页面有多条记录也只写一次；选中记录则导出**这条记录所在的整个页面正文**，不是选定字段。先正常运行任务并保留本地原始响应（默认 `incremental.archive_raw: true`）；正文需要现有的 `html` 扩展（Beautiful Soup）。离线交付会核对每页原始字节与归档的 SHA-256，不会重抓网站、补历史原文或运行脚本。默认不主动执行命令时，不写 Markdown，也不改变 CSV、JSONL、工作区记录或已有双文件交付 ZIP。

每页先去掉导航、侧栏、表单、脚本、隐藏元素等，再选唯一的语义文章（`article`），其次是主区（`main` 或 `role=main`）；结构不明确时尝试明确的正文标记，最后保留清理过的页面（`body-fallback`）。多篇文章的列表不会随意只留第一篇。每页标出来源请求指纹和选区，命令回执还给出输入/输出摘要、实际页数、非 HTML 等跳过原因。来源标记不含本机文件名或带参数的原始 URL。回执证明与本次归档一致，不证明来源真实或自动选区完整。

标题、段落、普通列表、代码缩进、简单表格和安全的 HTTP(S) 链接会保留。图片只保留替代文本；脚本、表单、含凭据/查询/片段的链接不带入可点击目标。本地 HTML 的相对链接只保留文字；网页内的相对链接可按原页面地址解析。复杂合并表格没有 Excel 的行列还原语义。此入口复用宿主现有的 HTML/Markdown 降维逻辑，不会暗中安装或调用市场的 trafilatura、markdownify 组件。页面是按原始来源生成的正文，不套用结果字段的筛选、翻译或编辑。它与桌面结果表上的“导出 Markdown”不是同一用途。

分享前请看一遍正文。命令沿用分享脱敏 Profile；遇到无法可靠映射到自由文本的字段级脱敏规则或字段标注，会拒绝整页导出，保留 `delivery create --field …` 这条路。单次最多 100 个有记录的来源，原始 HTML 每页 2 MiB、合计 16 MiB，每页正文 100,000 字符、输出合计 4 MiB。原始归档丢失/被改动、限额不足或没有可读 HTML 都会显式报错，不留下半份文件，也不覆盖同名文件。

要让普通任务一次运行就交付网页正文，可显式配置：

```yaml
outputs:
  page_markdown: true
```

本机归档管线在本次运行以成功或部分成功结束、原始导出已经提交后，写入工作区 `output/pages-<run-id>.md`。默认不启用；这是本机现有正文转换器，不需要安装市场组件。使用与上面的命令相同的已产记录的归档来源范围、安全选区、分享隐私与限额；非本机归档的 Scrapy/Redis 数据源不支持此设置。回执在运行结果 `page_markdown` 字段，与主采集 `status` 独立。部分成功的原运行在回执中仍标为部分，未产记录的页面不会被偷偷纳入。

失败时检查独立回执的原因，修复归档、权限或目标文件冲突后，可以不重跑采集，只重试该运行的完整正文交付：

    omnicrawler delivery page-markdown -c job.yaml --run-id RUN_ID --retry-auto -o recovered-pages.md

重试只接受原先已选择自动交付、且待完成或失败的运行；须使用原任务配置，并保持已记录的分享脱敏策略。始终指定一个新的输出路径；不覆盖原有或人工编辑过的文件，也不修改结构化结果。本次重试回执写回该运行数据库，不会覆盖工作区“最近运行”的 `pipeline_summary.json` 历史快照。已完成的交付若要另存，使用普通 `page-markdown -o 新文件.md`。如果进程在写出文件与保存回执之间中断，现有文件不会被擅自当成成功回执。

## 本地源码性能复测

用 `python tools/benchmarks/benchmark_local_startup.py --baseline <旧源码目录> --candidate <新源码目录> --output local-startup.json` 在相同的 Python 环境和同一文件系统上，对合成输入比较冷进程和常驻执行。脚本通过夹具核对产物；其原始计时与统计解释见 [启动性能复验](benchmarks/startup-dec08/README.md)。


## 必需的附加导出器失败时，从哪里取结果？

默认主导出搭配严格隔离、只读本次记录并通过宿主写产物的附加导出器（例如 Feed）时，如果固定目录里的上一份完整交付通过数据库回执与哈希复验，宿主先把本次主交付写入 `output/delivery-attempts/required-…/`，在所有必需的附加导出器成功后才更新固定路径。附加交付失败时：

- `output/records.csv`、`output/records.jsonl`、`output/summary.json` 仍是上一份完整的主交付。
- 本次的新记录没有消失：按本次运行的 `export.files` 打开独立目录里的文件。最新 `output/pipeline_summary.json` 是运行状态，不是固定主交付的产品清单。独立文件也是数据库回执的校验对象，请勿手动删除。
- 第一次运行没有可核对的旧交付时，固定路径仍会保留本次的主结果供排查。只有可选附加项失败时，按既有规则保留新主结果并报告部分成功。只重试一个附加导出器不会替换主结果。

这不是所有扩展的文件系统事务：需要读取固定输出文件的进程内导出器、其他权限的扩展、降级执行环境继续沿用原有顺序。已写出的其他插件产物与外部副作用不会回滚；有多个必需项时仍应逐项查看回执。

对开启 `outputs.retain_verified_previous` 且未启用 `page_markdown` 的普通内置默认交付，如果新一轮属于同一任务键、完整配置摘要相同（GUI 重跑可能生成内容相同但路径不同的快照配置），且业务数据、来源、记录类型、实际导出顺序（`created_at, record_id`）、执行计划与附件回执都与当前已验证交付完全一致，本轮只保存采集运行，不重发公开滚动文件，也不创建本轮默认导出回执；运行时 `delivery_outcome` 标为 `not_published/no_business_change` 并给出 `previous_run_id`。比较按规范化业务投影忽略运行性 evidence 标注；应按已验证的上一运行 ID 读回。任何业务、顺序或合同差异都会恢复普通发布。

### 按原运行核对中断的本机交付

对明确开启 `outputs.retain_verified_previous` 的已标识本机文件任务，若进程在必需收尾已完成但运行终态尚未落库时退出，可以按原运行标识尝试确认：

```bash
omnicrawler recovery -c task.yaml continue --run-id RUN_ID
```

这不是补跑或重导。只有已持久记录收尾完成、原配置与控制代次仍有效、原输入和本次默认产物均通过复验、上一份交付仍可从原回滚材料读取时，才确认原运行。不补做钩子、不发送通知、不删除原回滚材料。已确认的同一运行不会再次迁移。旧版或未经确认的状态库不会升级；存在未合并的 SQLite WAL 或回滚日志时不尝试确认。启用独立 PDF 原件清单、附加导出或外部收尾，已停止或材料失配时同样拒绝。请保留原工作区。无 `--run-id` 的普通恢复行为不变。

## 两个本地公开目录任务之间的字段引用

仅用于同一用户控制的可信本机目录。来源任务和目标任务分别完成一次成功交付后，所有者可显式授权目标引用尚缺的厂商、型号或价格。引用不替代目标采集，不覆盖原交付，不写入新的响应或观察。

### 可复现的最小输入

准备两个独立目录，各放一个 `task.json` 和一个 UTF-8 `catalog.json`。目前只接受下列固定配置，字段必须与单条输入完全对应，全部使用非空字符串，最长 128 个字符。公开性由所有者确认，不要授权登录后取得的数据、个人信息或受限资料。

来源 catalog.json

```json
[{"namespace":"tools","sku":"sku-58","variant":"green","region":"CN","currency":"CNY","tax":"included","unit":"box","model":"A19","maker":"North","price":"100"}]
```

来源 task.json

```json
{
  "project":{"name":"source","workspace":"work","task_id":"source","root":"."},
  "source":{"kind":"file","local_files":["catalog.json"]},
  "extract":{"mode":"json","item_path":"$[*]","fields":{
    "namespace":{"path":"namespace"},"sku":{"path":"sku"},"variant":{"path":"variant"},
    "region":{"path":"region"},"currency":{"path":"currency"},"tax":{"path":"tax"},
    "unit":{"path":"unit"},"model":{"path":"model"},"maker":{"path":"maker"},"price":{"path":"price"}
  }},
  "updates":{"identity_fields":["namespace","sku","variant","region","currency","tax","unit"]},
  "outputs":{"jsonl":true,"csv":false,"xlsx":false}
}
```

目标任务把 name 和 task_id 改成 target，在任务 fields 和目录记录里同时去掉 model、maker、price。七个身份和口径字段须完全相同。字段定义按 public-catalog-v1 固定。经编辑、列修订或存在未合并数据库日志的工作区不能使用此入口。

```bash
omnicrawler run -c source/task.json
omnicrawler run -c target/task.json
omnicrawler delivery fact-grant -c source/task.json --target target/task.json --field model=86400 --field maker=86400 --field price=300
omnicrawler delivery fact-grant -c source/task.json --target target/task.json --field model=86400 --field maker=86400 --field price=300 --confirm-public "<预览的confirm_sha256>"
omnicrawler delivery fact-use -c source/task.json --target target/task.json --grant "<授权回执的grant_id>"
omnicrawler delivery fact-revoke -c source/task.json --grant "<同一grant_id>"
```

### 时效、证据和撤销

期限单位为秒，从来源任务实际读取本地文件的时刻起算，不保证供应商的原始资料仍为最新。型号和厂商至多 30 天，价格至多 1 小时。引用时再次核验两个任务、当前原件、归档、字段证据和默认 JSONL 的交付摘要。已过期的字段进入 `needs_collection`，不会自动发出请求。全过期、授权撤回、任务或运行变化等情况统一返回 `unavailable`。授权前应另行核对数据来源和使用范围。

授权、互斥锁与撤销标记保存在来源 work 下。目标 work 中的 `fact-reference-*.json` 记录引用依据及原观察时间，不保存复用值。值仅随成功调用返回，请妥善处理终端输出。撤销和最终引用使用同一进程间锁。撤销只能阻止后续调用，不能追回已经读出的值。重新授权产生新编号，不能复活已撤销的旧授权。请勿手动删除撤销标记或单独恢复历史授权文件。本机文件权限是信任边界，此机制不抵御有权改写整个工作区的操作者。

### 用另一份已采集报价补价或核对价格

在撤销主授权之前，可以加入第三个本地目录任务 quote。沿用上面的来源示例，把 name 和 task_id 改为 quote，在字段定义和记录中同时去掉 maker、model，填入独立取得的 price。主授权必须包含价格，补充授权只允许价格，两者须匹配同一目标运行及七个身份和口径字段。

```bash
omnicrawler run -c quote/task.json
omnicrawler delivery fact-grant -c quote/task.json --target target/task.json --field price=300
omnicrawler delivery fact-grant -c quote/task.json --target target/task.json --field price=300 --confirm-public "<报价预览摘要>"
omnicrawler delivery fact-use -c source/task.json --target target/task.json --grant "<主授权编号>" --supplement quote/task.json "<报价授权编号>"
```

- 主价格已过期时，只接受观察时间严格更晚、仍在有效期内的补充价格。时间取自本机读取记录，需自行确认报价资料的新旧。
- 两份价格均有效时按原字符串比较。完全相同则沿用主价格和原时间。不同则返回 `status=conflict`，在 `conflicts` 和 `needs_collection` 列出 price，保留其他有效字段。若采集时原值 100.00 被清洗为 100，因原值与交付值不一致，授权预览就会拒绝该任务。
- 双来源结果用 `observed_at_by_field` 标明各字段观察时间。回执中的 `sources` 保留两方证据索引，`fields_by_grant` 列出实际采用的字段。任一授权被撤销、补充价格过期或证据校验失败，整次调用返回 `unavailable`。单来源调用格式保持不变。

### 价格过期时按需运行一次本地报价任务

如果报价还没有运行过，可以使用 `fact-refresh`。主授权必须包含 price。在与 source 和 target 并列的新目录 fresh 中准备 task.json 和 catalog.json，采用上面的 quote 字段定义，将 name 和 task_id 改为 fresh。只提供七个身份和口径字段及 price。不要预先运行 fresh 或创建它的 work 目录。

```bash
omnicrawler delivery fact-refresh -c source/task.json --target target/task.json --grant "<主授权编号>" --quote fresh/task.json --price-ttl 300
omnicrawler delivery fact-refresh -c source/task.json --target target/task.json --grant "<主授权编号>" --quote fresh/task.json --price-ttl 300 --confirm-public "<本次预览的confirm_sha256>"
```

主价格仍有效时返回 `current`，跳过报价文件读取和任务运行。过期后第一次调用只预览。报价文件的修改时间须晚于主来源的观察时间，不能是未来时间或硬链接。修改时间不能证明供应商的报价日期，请先确认资料确实更新且可以公开共享。确认摘要绑定主授权、目标运行、报价路径、配置、文件内容、修改时间和期限。期限为 1 至 3600 秒，从本次读取报价文件起算。

确认后程序创建独立的 work 目录，运行一次本地文件采集并复核交付证据。成功时返回 `referenced`、可用值和逐字段观察时间。其他过期字段仍列在 `needs_collection`。目标只写引用回执，报价任务保留本次采集的原件和交付文件，不产生可重复使用的报价授权。默认的本地文件模式不会联网获取报价。

确认内容变化、已有 work、授权被撤销或交付核验失败时返回 `unavailable`。如果已启动采集，独立工作目录将保留以便检查。请勿删除旧目录来重复使用确认摘要。已完成的报价任务可按上一节单独授权并用 `fact-use --supplement` 核对。

### 按需请求一份获准的公开 HTTPS 报价

只有明确添加 `--public-https` 才允许网络模式。请先确认自己有权访问并公开共享报价。请用全新目录 online，保存下列 online/task.json。把示例域名在三处同步替换成获准的实际域名，填写公开路径，不需要 catalog.json。

```json
{
  "project":{"name":"online","workspace":"work","task_id":"online","root":"."},
  "source":{"kind":"rest","seeds":["https://catalog.example/prices/sku-58.json"]},
  "session":{"bridge_to_http":false},
  "http":{"engine":"urllib","auto_browser_fallback":false,"max_redirects":0,"retries":0,
          "robots_require_verified_response":true,"max_response_bytes":65536},
  "egress":{"enabled":true,"allowed_schemes":["https"],"allowed_ports":[443],
            "allowed_domains":["catalog.example"],"maximum_requests":2},
  "crawl":{"max_depth":0,"max_pages":1,"concurrency":1,"allow_domains":["catalog.example"]},
  "extract":{"mode":"json","item_path":"$[*]","fields":{
    "namespace":{"path":"namespace"},"sku":{"path":"sku"},"variant":{"path":"variant"},
    "region":{"path":"region"},"currency":{"path":"currency"},"tax":{"path":"tax"},
    "unit":{"path":"unit"},"price":{"path":"price"}
  }},
  "updates":{"identity_fields":["namespace","sku","variant","region","currency","tax","unit"]},
  "outputs":{"jsonl":true,"csv":false,"xlsx":false}
}
```

```bash
omnicrawler delivery fact-refresh -c source/task.json --target target/task.json --grant "<主授权编号>" --quote online/task.json --price-ttl 300 --public-https
omnicrawler delivery fact-refresh -c source/task.json --target target/task.json --grant "<主授权编号>" --quote online/task.json --price-ttl 300 --public-https --confirm-public "<本次预览的confirm_sha256>"
```

价格仍有效时返回 `current`。预览不联网，确认前核对预览中的完整 URL，它会写入目标回执。只允许小写域名、默认 HTTPS 端口和以 .json 结尾的简单路径。路径中不能含密钥或身份信息，不接受登录、查询串、重定向、代理、自定义头或其他配置扩展。

确认绑定请求地址及配置。远端内容只能在请求后核对。程序先按[严格 robots 规则](CONFIG_REFERENCE.md)核实访问策略，允许时才读取一次报价。仅接受直接返回的 200 JSON 单行数组，字段与上例完全匹配，身份和计价口径与目标一致，原值与交付值一致。目标只记录通过复核的引用。已发请求无法撤回，失败时请检查独立报价工作区。引用时间取本机接收时间，不证明供应商报价日期。网络报价只供本次确认使用。

## 只跟踪法语采购公告的收件截止时间

使用 `delivery tender-review` 可以按项目和标段核对连续的法语 eForms 公告。准备同一项目的 2–32 份按时间排列的 UTF-8 文本或 HTML。每份不超过 2 MiB，总计不超过 16 MiB。已授权的公开 HTML 可使用 [采集示例](../examples/announcement_changes/collect_tenders.py)，按顺序传入一个新目录和同站的公告地址。它使用普通任务的 robots、域名和预算限制，核对本次运行的归档摘要后生成 notices.json。动态页面、扫描件及原始 PDF 需先在适用的工具中转换并核对文本层。

本地原件还支持法国 DILA 开放档案中四种已核对的 BOAMP XML。整组使用同型 `.xml` 原始文件，来源标识是对应 `https://echanges.dila.gouv.fr/OPENDATA/BOAMP/` 下的 `FluxHistorique/Boamp_v240/年/月/日/公告号.xml`（三种历史型）或 `年/月/日/公告号.xml`（日档型）。按文件内发布日期和 IDWEB 核对地址，不联网，不据此宣称来源已鉴真。本入口不解析内嵌 HTML；XML 不匹配时停在待核，不回退到全文搜索。

- 只认 3.2.5 的 `ann/DONNEES/EFORMS/ContractNotice`、法语 UBL 2.3 / eforms-sdk-1.13 以及各自明确的日期字段。结构化日期和时刻的 UTC 偏移必须显式且一致。以投标收件截止为唯一业务值，用另一种日期做对照，继续核验所选日期规则；原始日期、时刻、偏移及节点位置保留在预览中，成品保持原来的当地钟面值及原件证据。
- 每件 IDWEB 唯一；更正须同时指向上一件的公告版本和 IDWEB。上述各型均先核全表再筛选，不从标段顺序或技术号末尾猜业务号。
- 历史编号型用答疑截止作为对照，要求明确编号的标段标题和简明 `cor-buy` 变更头。只支持主项目法语说明以明确的 `Report de la date limite …` 开头、指明单标、两标或全部标段且截止时间确实延后的情形。说明中如另列 `… est reportée au …`，也须与逐标表的时间相符。提前、撤销、其他更正结构、缺证或与全表差异不符均待核。
- 历史单标双日期型限定一个明确的技术标键（不从尾号推业务号），项目和标段内部标识、标题分别相同，两版描述稳定。仅在同一更正段逐一明确“收件原值→新值、提问原值→新值”且与两份原件全部相符时接受。提问时刻只认标段说明中独立的书面咨询请求和唯一明确的提问句。须为完整短说明，或以独立大写“咨询中补充信息”题头开段、以已识别的下节题头或文末收束；只接受已列明的请求语法，后文仅允许礼貌收尾或明确的逾期提问处理。超出已支持文法、额外限定、跨段回指或另述日期均待核。题头以外的文字须保持不变且不能授予日期；唯一例外是文件修改相对提问截止次日的非赋值说明。标段说明只允许原文的该处时刻变化。预览 `questions_present=false`，在 `contrasts` 中仅以 `unverified_question_mention` 标明未经确认的原文、定位与未知偏移，不充当结构化提问期，不提供提问截止字段或法律适用性结论。文件变动标志和日期另核，不能授权延期。两组时间必须各自后移；只交付带原件定位的收件截止，基线不能缺该型更正的前件。
- 历史全标型只认同一项目中无标号的稳定标名和说明。唯一 `Change` 直接列出全部技术标段，无单独变更描述（BT-141）；整体原因（BT-762）必须明确是投标延期，且每个实际收件截止（BT-131）确实延后。内部号缺席明确留空，不从他件补写；已给出的编号跨标冲突时停审。答疑或开标整段可缺失，半段待核；即使没有对照日期也须明确选择收件，不能用宽泛的 `time`。
- 时间可显式使用 `Z`（按 `+00:00` 比较）或数字偏移，秒后仅接收 1–9 位全零小数，不截断非零小数；保留原字面及定位，不推算地理时区。
- 日档型以开标时间作为对照，限无答疑日期、项目说明不变、标题无标号的单项 `cor-buy`。技术标段以唯一 `Change/ChangedSection/ChangedSectionIdentifier` 为准。法语更正说明须明确一标收件和开标同时延期、给出两组日期时间、其余标段不变，原因说明须复述同一业务标号。逐项校验时间、标段标题及内部 ID 稳定性；本型的项目内部 ID 与明示标号拼接只用于核对矛盾，不能用来选标。其他格式或歧义停审，不向另一型回退。

手工准备的 notices.json 示例

```json
{
  "rule": {"selector": "time.reception-des-offres"},
  "notices": [
    {"source": "https://public.example/original", "file": "original.txt"},
    {"source": "https://public.example/change", "file": "change.html"}
  ]
}
```

使用真实来源替换示例地址。审核命令仅读取清单目录下的本地材料。用 `lots` 数组选择要跟踪的标段，例如 `["LOT-0002"]`。省略时检查所有标段。导出包含全部基线，未选中标段保留原值。

要复用已比较的 AI 候选，把 `rule` 换成 `{"preview":"repair-preview.json","candidate_id":"已选编号"}`。只接受已通过改善判定的 deadline CSS 候选。预览文件须由你信任，编号校验不认证来源。训练时把一个标段内起始为日/月/年的各日期行按原顺序放在同一 div.lot 中，每行 p 包含字段名与 time，time 类名取字段名去重音后的最后三个英文字符词，以连字符连接。可用投标收件日期作标注，澄清和开标日期作反例。规则作用于此结构，不直接应用到未整理的网页 DOM。重新核对时不调用模型，不需要密钥。

```bash
omnicrawler delivery tender-review notices.json
omnicrawler delivery tender-review notices.json --confirm "<confirm_sha256>" --with-baseline -o reviewed.json
```

确认前检查 `affected_lots`、变化前后的原文位置、`unknown_offsets` 和基线是否还有更早的前件。每份公告的 `contrasts` 为每标列出至多一条易混淆的澄清或开标日期，便于对照所选收件时间。比较字段为当地钟面时间 wall_deadline，不补未知时区或推断 UTC。HTML 使用正文块序号，普通文本使用行号，带 L 行号的材料保留原标记。保留审核报告、原文件与回执。核对的摘要覆盖清单、所选规则与材料，实际写入前再次校验。只在 ready_for_review 时产生确认摘要。

续接时在预览和确认两条命令中都加上 `--previous-input 上次清单.json --previous-sha256 上次成品摘要`。新清单保留原链并追加修订，规则及选取范围保持一致。先前材料应仍可读取。查看 `pending_changes` 获取本轮待处理项，`changes` 保留历史。没有新增选中变化时返回 no_selected_changes，无需写文件或重取详情。针对提供独立标段接口的任务，见 [按变更键补采与取消恢复](../examples/announcement_changes/LOT_CORRECTIONS.md)。

选择要导出的标段前，先用相邻公告的全部截止时间核对更正范围。例如只声明第二标延期、实际却只有第一标改变，即使只选第一标也会停审。同一更正小节中的 `Identifiant de la section` 按技术标识核对，独立小节只汇总明确涉及投标截止的范围，不合并无关的材料更正。带引号的截止字段也可由本字段内紧邻的 `Au lieu de … LIRE …` 两个日期说明更改；`Informations complémentaires` 中明确的单标延期可跨行，业务编号须由标段标题或内部标识唯一对应，不按出现顺序猜测。已识别的范围不明或彼此矛盾时，查看 `issues` 和 `scope_locators`，核实原文后重新预览。该检查只会阻止交付，不按说明改写表中日期。

- **日档累计全标型**是另一种窄形态：内部项目 ID 和内部标段 ID 均缺席，保持空值；采购程序 UUID、公告修订和技术标 ID 分别来自各自 UBL 字段，不拿标题、列表顺序或另一类 ID 代填。相邻两件必须同程序且后件唯一 eForms 前件修订等于前件；BOAMP 累计历史集合只准增加这件前件的 IDWEB。原文说明和附注只准同步追加可核对的该件 BOAMP 编号及发布日期；其中附列的 JOUE 引用不作身份凭据。全表标段、其余 UBL 证据和各标非截止内容须一致；明确声明且结构化列出全部技术标，且每标投标收件时间确实延后。采购文件改动日期只保存为独立的回执证据，从不作为投标时间。签发与发布日期按各自时钟严格排序，不将签发偏移代作标段偏移。同一公告 UUID 在全链再次出现时版本必须递增；首件声明但未提供的前件版本只用于拒绝回退，不作前件核实。仅本审核入口显式提供非空、唯一的 `lots` 时启用此型，反查及其他调用维持原准入。即使只选一个标也先核整表；未明确选择时不给确认摘要。

DILA 日档 XML 可读取但虽缺内部项目 ID 又不满足已支持窄形态，或内部项目 ID 出现多次时，报告 `dila_format_not_supported`，`format_gate` 分别为 `daily_project_id_missing`、`daily_project_id_ambiguous`。这不表示原件丢失：不使用采购程序 ID 代填，不放行或重新下载，也不改动旧交付。

遇到缺件、重复标段、断链、显式偏移冲突，或者更正说明提到延期而表格未变等情况，needs_review 阻止导出。按 issues 核对原文并补齐材料，重新预览。说明冲突检测只覆盖部分法语表述，不能取代人工复核。清单第一个版本是自选基线，可以是较早的更正件。此流程不证明发布者身份，也不判断公告的法律效力。

断链问题以 `predecessor_mismatch` 报告，`notice_index` 是断点后的当前公告（从 0 起）。`recovery_action=verify_predecessor` 表示核对项目、前件版本及适用的公告号；`review_separate_branches` 仅表示相邻两件声明同一前件，不表示任一支线有效。对照原件与旧交付后，只重新预览经核可续接的一条；不能确认就保留旧交付。不能拼接支线或沿用旧确认摘要，本提示不改变待核与确认条件。

## 从论文更正样例到采购标段

`delivery transfer-reference` 只读核对一个问题：后发文件是否明确更正了指定原件中的指定部分？先从已标注的论文样例中选择唯一能解释正反例的前件字段，再用下节的 DILA 归档反查核对目标标段。整个过程不联网，不采纳或发布更正。

可以先用[合成教学样例](examples/paper-reference.json)和下节准备的独立索引。确认两份文件内容与使用权限后，用 `Get-FileHash -Algorithm SHA256` 分别取文件字节摘要，转为小写。

```bash
omnicrawler delivery transfer-reference index.json --original 31-101 --lot LOT-0002 --index-sha256 "<索引摘要>" --examples docs/examples/paper-reference.json --examples-sha256 "<教学样例摘要>"
```

教学文件最多 128 KiB、64 组。每组提供原件 original、待判断文件 later 和布尔标签 applies。两件均有 DOI、部分编号 section 和发布日期 published。待判断文件另有类型 kind（correction 或 citation）及 1 至 8 个候选前件字段 links。每组使用同一套候选字段名，后件 DOI 不得重复。只接受样例所示的简化 DOI、日期和编号格式。

至少提供一条正例及四种单独违反一个条件的反例。样例中，普通引用、另一张表、同日发布及指向其他原件分别排除了四类误判。最后一条里 prior 与 related 不同，只有 prior 能解释标签。若返回 `needs_teaching`，不会读取目标索引。遇到 `distinct_predecessors`，请找一条两个候选字段指向不同论文且已核准标签的样例。遇到 `isolated_negatives`，按 missing 补足单项反例。

目标绑定固定为 DILA。原件由公告号与版本双重核对，范围由技术标段及截止时间变化核对，另验更正声明和发布日期严格递增。同日发布不能据此推断先后。候选证据仅来自目标 XML，见 target 中的摘要、标段定位、前件定位及 time_evidence。结果只覆盖索引内的直接后件，`no_match_in_index` 表示本批未找到，`incomplete` 表示证据不足。这个入口不自动发现新站字段，也不把论文 DOI 当作公告号。

## 从 Crossref 原始响应复核论文更正

已有 Crossref REST API 保存的 JSON 时，可以直接运行 `delivery transfer-crossref`。它读取本机文件，不联网、不改写归档。先核对教学样例、原件响应和更新响应的来源、内容与使用权限，再用已核准的 SHA-256 校验。以下 PowerShell 示例在主程序仓库根目录运行。

```powershell
$lesson = "docs/examples/paper-reference.json"
$original = "parents.json"
$updates = "updates.json"
omnicrawler delivery transfer-crossref --examples $lesson --examples-sha256 (Get-FileHash $lesson).Hash.ToLowerInvariant() --parents $original (Get-FileHash $original).Hash.ToLowerInvariant() --updates $updates (Get-FileHash $updates).Hash.ToLowerInvariant()
```

原件和更新都使用 status 为 ok、message-type 为 work-list、message-version 为 1.0.0 的成功响应，保留 message.total-results 和 message.items。原件需有 DOI、published 和 ISSN，更新另需 update-to。每组可重复传入 1 至 8 个文件，每个不超过 512 KiB，每组总计最多 128 条记录。只覆盖给定页面，不推断全站完整性。页结构、摘要或原件编号无法验证时整批返回 unverified。

本入口沿用论文教学例的四项条件，Crossref 字段对应关系由程序预置。DOI 按大小写不敏感的简化格式精确匹配，支持多段后缀。更新须有出版方明确声明。同一条更新有多条声明时，前件 DOI 和事件类型须一致。原件与更新的 published.date-parts 均须精确到日，更新严格晚于原件。两侧 ISSN 都须通过校验且有交集。期刊相同不能证明某一章节或表格发生变动。

- candidate 表示符合条件的 correction 或 erratum，仍需人工复核。
- excluded 表示已核对为 retraction 或 withdrawal，仅排除其作为更正的可能，不应忽略撤稿本身。
- unknown 表示缺少原件、日期不完整、编号重复、自指、声明冲突、其他类型或证据不足。遇到 original_not_found，可另行获取获准的原件响应，再追加一组 `--parents 文件 摘要` 复核。不要重复加入已有原件。

reviews 与输入更新逐条对应，按传入页序排列。page 从 1 起算，pointer 为该页内的 JSON 指针，数组下标从 0 起算。用 sha256 定位原始页面。摘要只绑定本地字节，不验证站点身份。结果不自动应用或发布。

## 识别另一站点的更正字段

如果目标站没有现成解析器，可以先把已获准的材料整理成原件与后件配对的本地 JSON。`delivery transfer-pairs` 从已标注的事件中选择前件字段、作用范围字段对、发布日期字段对和更正类型字段。它只返回待核候选，不联网，也不改动任何原件或交付。

下面的 PowerShell 示例可从主程序仓库根目录运行。先核对[论文教学样例](examples/paper-reference.json)、[目标站标注样例](examples/transfer-calibration.json)和[独立待核样例](examples/transfer-holdout.json)。三份均为合成材料。

```powershell
$lesson = "docs/examples/paper-reference.json"
$cal = "docs/examples/transfer-calibration.json"
$test = "docs/examples/transfer-holdout.json"
omnicrawler delivery transfer-pairs --examples $lesson --examples-sha256 (Get-FileHash $lesson).Hash.ToLowerInvariant() --calibration $cal --calibration-sha256 (Get-FileHash $cal).Hash.ToLowerInvariant() --holdout $test --holdout-sha256 (Get-FileHash $test).Hash.ToLowerInvariant()
```

每份目标文件最多 256 KiB、128 对。两份的 site、family 及列集合必须一致。original_id 和 later_id 由使用者提供，表示同一站点内稳定的文档编号。原件和后件各含 1 至 12 个扁平字段，值为短字符串或 null。日期使用 YYYY-MM-DD，标识和范围按原字符串精确比较。只提供必要的非敏感列，保留原材料供人工核验。每个后件只出现一次，同一原件的内容必须一致。

标注集至少包括两个不同原件的 match 正例，以及四类只违反一项条件的反例。direct 表示前件指错，scope 表示作用范围不同，later 表示日期不晚于原件，correction 表示普通引用。更正与普通引用各用一个稳定类别值。若多个字段都能解释标注，结果为 needs_binding。按 ambiguous 中列出的候选补充一条能区分它们的已核验事件。缺少适用字段时查看 missing，不要强行给出对应关系。

待核集不带 label。程序选定字段后才打开该文件，检查两批及教学样例中可识别的文档编号是否重叠。无法据此排除使用不同编号的同一事件，仍需按完整事件链划分材料。文件摘要用于复核输入，不能认证站点身份。

示例中只有“前件”能排除指向别人的反例。7 对待核材料应返回 2 个 candidate、4 个 excluded 和 1 个 unknown。新类型“撤销”没有标注，留待人工判断。按 reviews 中的 locators 回到待核 JSON 核实证据，路径里的数组下标从 0 开始。被排除只表示不满足这组直接更正条件。

若多个待核更正指向同一原件及同一作用范围，报告中的 `competing_successor_groups` 会列出每组受影响的 `review_slots`（对应 `reviews[].slot`，从 1 起）。这只提示它们是并列后件，不表示自动排序或择一，也不改变各行的待核状态和数量。普通引用、未知后件及不同作用范围不列入此提示。

### 从两组独立记录自动配对

待核材料还没配对时，可使用 `--auto-pair`。沿用上面的教学文件和标注集，改用[分开的原件和后件示例](examples/transfer-unpaired.json)。确认材料后从仓库根目录运行下面的 PowerShell 命令。

```powershell
$lesson = "docs/examples/paper-reference.json"
$cal = "docs/examples/transfer-calibration.json"
$test = "docs/examples/transfer-unpaired.json"
omnicrawler delivery transfer-pairs --auto-pair --examples $lesson --examples-sha256 (Get-FileHash $lesson).Hash.ToLowerInvariant() --calibration $cal --calibration-sha256 (Get-FileHash $cal).Hash.ToLowerInvariant() --holdout $test --holdout-sha256 (Get-FileHash $test).Hash.ToLowerInvariant()
```

待核文件中 originals 和 updates 各提供 1 至 128 行，每行只有 id 和 fields。列集合分别与标注集的 original 和 later 相同。同一文档可以按标段拆成多行，发布日期必须一致，文档编号与标段的组合不能重复。原件与后件编号不能重叠。任一输入行与标注材料共享文档编号时，整批停止。

程序用识别出的前件列和作用范围精确查找原件，不按名称或行序猜测。结果依照 updates 顺序排列，locators 指向两组记录各自的实际下标。示例的第一个后件对应第三行原件，第二标延期进入候选，第一标普通引用被排除。另外两行分别缺原件和对应标段，均为 unknown。指向其他后件的引用也保留为未知，不递归追踪。

事项必须来自该行标段自己的证据。如果只有整份公告的更正类型，无法确定适用标段，请将对应行的事项留为 null，避免把一次延期算给所有标段。自动配对只检查已提供的结构化字段。对原始 DILA XML 的更正声明和截止时间核验请使用下节的专用入口。

### 直接从嵌套 JSON 学习字段路径

如果原件和后件本身就包含稳定编号，可以用 `--nested` 省去手工展开字段、填写待核编号和逐对配对。使用[嵌套标注样例](examples/nested-calibration.json)和[未配对的待核记录](examples/nested-holdout.json)体验这一模式。两份材料均为合成数据。从主仓根目录运行以下 PowerShell 命令。

```powershell
$lesson = "docs/examples/paper-reference.json"
$cal = "docs/examples/nested-calibration.json"
$test = "docs/examples/nested-holdout.json"
omnicrawler delivery transfer-pairs --nested --examples $lesson --examples-sha256 (Get-FileHash $lesson).Hash.ToLowerInvariant() --calibration $cal --calibration-sha256 (Get-FileHash $cal).Hash.ToLowerInvariant() --holdout $test --holdout-sha256 (Get-FileHash $test).Hash.ToLowerInvariant()
```

仍需指定 site、family 和两组材料。标注集采用上面的 pairs 结构，保留 original_id、later_id 和 label，将 original、later 换成相应记录对象。两个编号必须各自与记录中唯一一条稳定的字符串路径相符。若候选路径重复，按 ambiguous 提供能区分它们的标注样例。待核集的 originals、updates 直接填写原始记录对象数组。程序从标注集学到的 paths 用于精确配对，reviews 中的 locators 直接指向待核文件。

示例中 /events/0/parent 才是前件编号，related 只是关联编号。第一条指向第四行原件，第二条是普通引用，第三条的撤销类型没教过，第四条找不到原件。预期 1 个候选、1 个排除、2 个未知。未教过的事件显示 unseen_event。无法解析的字段列在 unresolved_roles 中，不生成虚假的字段定位。

本模式仅处理受限 JSON，沿用每份 256 KiB、每组 128 行的上限。每条记录最多遍历 256 个节点、8 层，每侧最多 32 个共同候选路径。对象键由字母、数字、下划线、点、连字符组成，最多 48 字符。label 作为说明忽略，不要附带答案列。日期接受标准年月日字符串或三整数年月日数组。作用范围可用短字符串或最多 8 项的字符串数组，数组去重后要求集合完全相同。只沿单元素数组进入子对象。多条声明、缺失或不完整的日期都可能使判断保留为未知。编号路径缺失会阻止整批处理。涉及出版方、期刊号校验或多条声明一致性时，请用上面的 Crossref 专用入口。

## 从已有 DILA 归档反查直接更正

只知道原始公告号和技术标段时，可在事先核准的一批本地回执中反查，不必先选出更正件或按日期排列。此命令不联网、不载入任务、不查看索引之外的文件，也不改写成品。

```bash
omnicrawler delivery tender-lookup index.json --original 31-101 --lot LOT-0002 --index-sha256 "<核准索引的 SHA-256>"
```

先按获准的批次范围从既有采集记录准备冻结副本，保留原始工作区不变：

1. 取该批每条已核准的 `responses` 回执，只保留 `url`、`final_url`、`request_fingerprint`、`status_code`、`content_type`、`size_bytes`、`content_sha256` 七个原字段，不填本地路径。限未跳转的匿名普通 GET（无自定义头、无请求体、类型为 page），原始状态 200，类型为 text/xml 或 application/xml。只支持上文列出的 DILA XML 结构。不得用 304、手工补的正文或历史缓存替代本次缺失的回执。
2. 索引为 UTF-8 JSON，顶层仅有 `version`（整数 1）、`complete`（布尔值）和 `receipts`（上述对象组成的数组）。若翻页中断或尚未收齐本批记录，写 `false`。索引不超过 128 KiB，限 1–32 条，单件不超过 2 MiB，累计不超过 16 MiB。把获准的原始字节按原名复制到索引同级的 `raw/<request_fingerprint>_<content_sha256 前12位><后缀>`，不要使用链接。与采集端一样，按本机 MIME 表确定唯一后缀：仅接受 `.xml` 或 application/xml 对应的 `.xsl`。两者均只解析为公告 XML，不执行样式表。跨机映射不一致或遇到其他后缀时停审，请回到原采集环境核对；不会换后缀尝试。先独立复核范围和摘要，再传入已核准的索引文件 SHA-256（小写）。
3. `candidates_for_review` 只表示发现一个待复核的直接延期。按 `original.slot` 与 `candidates[].slot`（从 1 起）定位回执，复核摘要、双重前件标识、标段和日期位置后，另用 `tender-review` 核验。对全标段更正先核对整张标段表：原文缺少内部编号不补猜；已给出的内部编号与技术标段须前后一一对应，即使冲突出现在未选标段也停审。重复回执只计一个候选；不同版本抢指同一原件、同身份异文、缺件、断页或证据不足返回 `incomplete`，补齐后重新审定索引及其摘要。索引或参数无效则拒绝运行。

`no_match_in_index` 仅表示此批未匹配所选标段的直接延期，不表示源站无变化。命令核对回执、归档字节和原文内的身份，不接管生产库；索引摘要只证明文件与核准版本相同，不能认证发布者、采集运行或全站覆盖时间。它不订阅源站、不递归追更、不生成交付确认码。

## 预览逐字段修订链

### 直接核对两版 CSV（本地整数表）

手头已有同一系列、同一单位的两份本地 CSV 时，可用 `revision-table`，不必手写修订链。把下面两份示例 CSV 和 `recipe.json` 放在同一目录。

`first.csv`：

```csv
period,count
2025-01,10
2025-02,20
```

`revised.csv`：

```csv
period,count
2025-01,12
2025-02,20
```

在该目录计算两份文件的 SHA-256。Windows 与 Linux 均可使用已安装的 Python：

```bash
python -c "from pathlib import Path; from hashlib import sha256; print(sha256(Path('first.csv').read_bytes()).hexdigest()); print(sha256(Path('revised.csv').read_bytes()).hexdigest())"
```

将两行摘要分别填入 `recipe.json`。示例地址只作来源标识：

```json
{
  "schema_version": 1,
  "source": "https://example.invalid/statistics",
  "series": "example_count",
  "unit": "items",
  "key_column": "period",
  "value_field": "count",
  "versions": [
    {"id": "first", "file": "first.csv", "sha256": "<第一行摘要>", "value_column": "count"},
    {"id": "revised", "file": "revised.csv", "sha256": "<第二行摘要>", "value_column": "count"}
  ]
}
```

版本按声明顺序填写（先基线，后修订）。每份 CSV 最多 256 KiB、2,000 条数据，须为 UTF-8、恰好两列（先主键，后值列）；两版的主键必须非空、唯一且集合完全相同。只接受整数值；每版可声明自己的值列名，由 `value_field` 统一命名。来源用不带凭据、查询参数或片段的 HTTPS 地址。

```bash
omnicrawler delivery revision-table recipe.json
omnicrawler delivery revision-table recipe.json --confirm "<预览的 confirm_sha256>" --with-baseline --output reviewed.json
```

预览应显示 1 月由整数 10 改为 12。确认后，完整快照还保留未变的 2 月及其基线证据；证据包含声明来源、CSV 摘要和原始行列。使用 **`confirm_sha256`** 确认，不要填 `recipe_sha256` 或 `input_sha256`。改了声明（即使只是空白）或 CSV 后，请重新预览；CSV 改动还需更新对应摘要。目标必须是已有本机目录里的**新 JSON 文件**，不会覆盖旧文件；没有变化不导出。

这个入口只处理显式指定的两份本地 CSV，不下载、不发布，也不认证来源、版本顺序或发布日期。摘要核验不是文件系统原子快照。已有修订链 JSON，或需要续接已交付的历史链，仍使用下面的 `revision-preview` / `revision-export` 流程。

### 核对已有的修订链 JSON

```bash
omnicrawler delivery revision-preview revisions.json --json
```

适用于更正公告、统计数据重估、商品状态修订等。JSON 含 `schema_version: 1`、人工明确选定的 `base_revision` 和 `revisions`。每轮包含 `revision`、`parent`（基线为 null）、`evidence`（`source`、`sha256`）及 `writes`。写入项用字符串数组 `key` 表示稳定业务身份，`values` 声明本轮修改的原始字段，`locators` 一一对应原文位置。可选 `selection.keys` 和 `selection.fields` 只决定预览的范围，不会隐藏修订链冲突。空列表明确表示不选。change_counts 分别报告无争议前缀的全局变化与所选变化，未订阅不代表未改变；input_sha256 对应本次实际输入的字节，不是来源真实性认证。

报告保留每个有效值的来源、摘要、定位符和生效修订 ID。原始日期不自动换时区，显式 null 区别于遗漏；没有写入的字段与未出现的实体不会自动删除。重复内容幂等，乱序输入按明确前驱重新排序；断链、同版冲突和分叉只保留无争议的前缀，其余必须人工核对。可传 --materials 显式选择一份本地 JSON（修订 ID 到相对文件名），按清单所在目录限制读取并复验摘要。摘要一致不等于发布机构身份可信。该命令只输出本地预览，不下载原件、不发通知、不改主数据或发布。

### 将所选更正另存为完整的本地快照

先运行 `omnicrawler delivery revision-preview revisions.json --materials files.json`，核对前件、每项更正及材料。确认后把报告的 `input_sha256` 原样填入以下命令。

```bash
omnicrawler delivery revision-export revisions.json --materials files.json --input-sha256 "<预览的64位摘要>" --with-baseline --output reviewed.json
```

**输出包含全部基线记录和字段。** `selection` 只控制采纳哪些更正。未选中的值和本次没有出现的标段保留基线值及原证据。未指定筛选时采纳所有更正。不要将全量快照当成仅含所选字段的分享文件。

输入摘要、材料摘要、前驱链须全部通过复验。没有选中变化，或选中的写入引入新实体或新字段时停止。显式 null 表示将原值改为空。快照保留选中变化的前后证据，`reviewed_chain` 表示审阅范围，未选中的更正不会生效。材料核验只比对字节摘要，字段抄录、定位符、发布方及时间语义仍需人工核对。

目标须为已有本机目录下的新 JSON 文件，最大 32 MiB。写完后一次性生成，不覆盖已有文件，不修改任务、数据库或原交付。中断后检查目标是否已生成，再用原摘要重试。回执中的 `sha256` 可用于核对成品。

### 从上次已核对的交付继续

保留上次的修订输入原文件、导出回执和材料。准备包含原链及追加修订的完整新输入，先运行 `revision-preview` 核对新内容，再导出到另一个文件。

```bash
omnicrawler delivery revision-export next.json --materials all-files.json --input-sha256 "<本次预览的input_sha256>" --previous-input revisions.json --previous-sha256 "<上次导出回执的sha256>" --with-baseline --output next-reviewed.json
```

两项 `--previous-*` 参数须配对使用。上次输入按原字节绑定，重新排版也会改变摘要。工具在内存中重建上次快照，与提供的成品摘要核对，无需读取旧成品。核对依据是你指定的可信回执，工具不会自动寻找最新版本或确认旧成品当前是否完好。

新输入可以调整修订项的排列顺序，但必须保留原前驱链、选取范围及全部既有修订内容，包括未选中的字段和定位符。保留原有写入行及筛选列表的次序。只允许在链尾追加，至少有一项新的选中变化才会写出文件。全部材料会重新验摘要。回执的 `continuation` 记录上次成品摘要、新增修订数和新增选中字段变化次数，`change_counts` 仍统计完整历史。同一字段连续更正两次计为两次变化。

### 仅预览跨来源前件候选

    omnicrawler delivery revision-preview revisions.json --materials files.json --review-links

这是显式输入的局部检查，不搜索网站、不合并或撤销已保存的记录、不判定优先级或生效时间。
`files.json` 如 `{"a":"original.json","b":"change.json"}`，仅选本机普通文件。示例材料：

```json
{"source":"portal-a","document":"doc-007","version":"v01","kind":"original","predecessor":null,
 "rows":[{"key":["district:authority-8","2026","project-42","02"],"parent_row":null,"values":{"deadline":"2026-10-01"}}]}
```

```json
{"source":"portal-b","document":"corr-009","version":"v02","kind":"correction",
 "predecessor":["portal-a","doc-007","v01"],
 "rows":[{"key":["district:authority-8","2026","project-42","02"],"parent_row":1,"values":{"deadline":"2026-10-09"}}]}
```

使用上面的格式 1 修订包，仅一对直接前后件：基线 a，b 的 `parent` 为 a。各自 `evidence.source` 与材料的来源命名空间完全相同，`sha256` 取实际材料的字节摘要。
`writes` 按本件行序列出同样的 `key`、`values`，每行另有 `locators`，例如首行 `{"deadline":"/rows/0/values/deadline"}`（下标从 0 开始）。
每件最多 2 MiB、1–128 行，键按辖区:机构标识、四位年度、项目、标段精确匹配。标识与字段名为 1–64 位 ASCII 字母数字或 `.-_`，首字符须为字母数字；来源用小写字母起首、分隔符不连续也不结尾。值只接收非空文本，常见未知占位符拒收。不同年份、机构、标段和前导零不归一化。

后件须指明原来源、文号、版本，以及每行的原件行号 `parent_row`（从 1 开始）。只有原件已有字段的文本发生变化，且证据、行指针与键全部吻合，才列入 `links` 待人工审核。
转载、不明前件、同源或两处文号与版本都相同均不建候选。来源与更正类型为输入声明，绝不代表认证、真实独立或与其他材料无冲突。
`selection.keys` 可把预览缩到后件中明确选定的不重复业务键（空列表不选，不能用 `fields`）；核对后才筛选，`excluded` 和 `unresolved` 分开显示。移除筛选即可恢复；不改两份原件。返回的材料摘要按前、后件排序，行号从 1 开始。

## 单独分享已确认的一格新值

已用 `column-accept` 明确确认后，可先在发件端用 `column-show` 核对，再指定一个不存在的新文件：

    omnicrawler delivery column-show -c job.yaml --run-id RUN_ID --record-id RECORD_ID --revision REVISION_ID
    omnicrawler delivery column-share -c job.yaml --run-id RUN_ID --record-id RECORD_ID --revision REVISION_ID --field sku --field price -o correction.zip
    omnicrawler delivery verify correction.zip

例如原记录为 `{"sku":"001","price":"orig"}`，已确认将 `price` 改为 `"modified"`，则这个新包只有一行 `{"sku":"001","price":"modified"}`（若 sku 需要掩码则按实际策略处理）。只选 `--field price` 就只交付这一格。必须明确选入修订列；额外字段只能是任务明确声明的业务键，不自动附加来源、其他列、同页记录、旧值或确认材料。

此操作仅在归档仍可核验时从原任务的原生 JSON 重建，不重抓，不改原数据库、原交付或默认导出。独立数据包沿用 v3 和正常分享脱敏策略。策略未启用、字段受保护无法按要求交付、证据过期、目标值被编辑或复验前后不一致时拒绝生成；不降级为普通导出。请在静止工作区中使用受信任的本地目录和独立的新文件名。程序会在封包前和验包后复核证据与分享策略，发布时使用独占文件名；这不是跨数据库与文件系统的联合事务，不能防护任意进程在最后核对和文件操作之间的恶意替换。原有无关列的编辑不会自动混入交付；发送端 `base_changed_unrelated` 提示原记录其他内容已变化。

发送端 JSON 将确认的 `revision_id` 与文件 `archive_sha256`、单行内容 `records_sha256` 对应起来。收件端可校验整个文件的 SHA-256，再比对 `delivery verify` 的 `resource.sha256` 和 1 行计数；这些摘要只用于完整性核对，不证明发送人身份或修订真实性。修订回执不随包发送，不能据此反查原始记录。
