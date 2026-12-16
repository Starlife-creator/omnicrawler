# Agent 使用指南（AI / 脚本如何稳定接管 CLI）

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行（历史状态见归档；功能验证以验收账本为准）

## 先读契约，再调命令

不要靠 `--help` 的文本猜。机器可读的契约在这里拿：

```bash
python tools/gates/check_agent_surface.py --json     # 完整契约（命令 / 参数 / 退出码 / stdout 形态）
python tools/gates/check_agent_surface.py            # 一行一个命令的摘要
python tools/gates/check_agent_surface.py --check    # 校验契约完整性（CI 门禁同款）
```

契约里每个命令都有：`options`（参数与默认值）、`observed_exit_codes`（源码里静态提取到的退出码）、
`stdout` 与 `stdout_source`。

## 只补跑本地记录批次里失败的输入

先修正失败输入，再执行 `omnicrawler run -c task.yaml --retry-batch-from RUN_ID`。
这不是断点续跑，不会接管共享队列，也不能配合 `--max-pages`。宿主只在可核对原选源、生产者和已接收结果时沿用成功输入；无法证明时会拒绝，并要求完整重跑。新运行不改写原运行；成功摘要的 `batch_retry` 回执分别记录基准运行、复用来源数和补跑来源数。

## stdout 形态：先确认，别默认它是 JSON

`stdout_source` 只有三种取值，含义不同：

| 取值 | 含义 | 你可以怎么用 |
|---|---|---|
| `verified` | 该命令的 handler 源码里确有 `_json(...)` 调用 ⇒ stdout **是纯 JSON** | 可直接 `json.loads` |
| `declared` | 无法从源码验证，已**显式声明**（如 `text` / `yaml` / `none`） | 按声明的形态处理 |
| `unknown` | 既不可验证也未声明 | ★ **门禁会判红并点名** —— 出现即视为缺陷，不要猜 |

★ 已知的非 JSON 例外（已在契约里声明）：`import-easyspider` 默认输出 **YAML**；
`serve` / `visual-select` / `wizard` / `workbench` 无 stdout 契约（交互或长运行）；
`pdf` / `auto-analyze` / `c4a-fetch` / `gen-templates` / `benchmark` / `stealth-fingerprint` 默认文本。

需要机器消费时优先用命令自带的开关：`--format json`（`plugins audit --report`、
`import-easyspider`）、`--json`（`stealth-fingerprint`）、`--quiet`（`convert`，把人类摘要关掉）。

## 退出码

约定：

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | 运行期失败（结果未达成） |
| 2 | 用法或校验失败（参数 / 配置不合法） |

契约里的 `observed_exit_codes` 是从源码静态提取到的**实际**码值；两者冲突时以源码为准，并当作缺陷登记。

全局 `--json` 的错误 envelope 可通过 `error.reason` 分支处理，并读取同对象中的
`is_retryable` 和 `suggestion`。命令自带 JSON 时，已有字段保留，明确声明的退出原因
放在顶层 `exit_reason` 对象。原因尚未迁移时，请结合退出码和原始输出判断。

常见稳定原因包括 `policy_blocked`、`budget_exhausted`、`config_invalid`、
`transient_network`、`component_invalid`、`runtime_integrity` 和
`browser_navigation_incomplete`、`collection_contract_mismatch`。请用
`is_retryable` 判断是否原样重试，避免用日志关键词分类。

`workspace_create_denied` 表示创建配置指定的工作区时被本机拒绝，采集未启动；退出码仍为 1，
`is_retryable` 为 false。确认当前用户的目录权限或改用已有权限的可写工作区后可以重试。
此诊断不把文件已存在、运行中读写文件失败或访问网站被拒绝归为同一原因。

## 非 TTY 环境下的既定行为

- **插件信任询问**：非 TTY（脚本 / 管道）一律**自动拒绝**（`cli/_handlers.py` 的 `_cli_trust_prompter`）。
  也就是说，agent 调用不会被一个交互提示挂住 —— 但**未受信任的插件会直接加载失败**，这是预期行为。
- **长运行命令**：`serve` / `worker` 类命令不会返回；agent 调用时要自行设超时。

## 最小可用示例

```bash
# 1) 拿契约
python tools/gates/check_agent_surface.py --json > /tmp/surface.json

# 2) 转换：stdout 是纯 JSON，可直接解析
omnicrawler convert --from in.csv --to out.jsonl --quiet

# 3) 插件环境诊断：显式选 json
omnicrawler plugins audit --report --format json
```

`omnicrawler status -c task.yaml --format text` 显示最近一次运行状态及整个工作区的队列。
队列的“已处理”包括已完成、失败和已拦截的请求，不等于全部采集成功。脚本使用默认 JSON
或显式 `--json`（优先于 `--format text`），从 `crawl.totals.frontier` 读取各状态计数。

最近一次运行结束后，若要判断实际交付的范围，另读 `crawl.coverage_at_run_end`。它使用结束时的快照，不随之后的队列操作更新；已知遍历缺口会标为部分覆盖，历史缺证据则标为未知。即使已走完所观测路径，也不能据此断言抓全站点。

`omnicrawler --json doctor -c task.yaml` 的 `plugin_worker` 只预检明确引用插件的隔离前提，不执行插件。受当前系统限制的必选强制子进程会给出阻断原因；执行模式尚不能确定的插件只提示可能受影响。预检通过不等于验签、依赖检查或插件实跑通过。

## 格式转换（convertx）

`convert` 的 stdout 仍是纯 JSON；新增 `status`（`completed` / `completed_with_warnings` /
`completed_with_errors` / `skipped`）与结构化 `issues`，批处理不要只看退出码。
如果 document-workbench 在读取预设或执行转换时返回错误，CLI 以 1 退出；
从 `operation` 区分 `convertx.preset`（尚未调用转换）与 `convertx.convert`，
从 `error.code` 和 `error.message` 读取插件原因。通用码 `plugin_failure` 本身不说明能否重试。
`--quiet` 不会移除这些 JSON 字段。

```bash
# 输出命名/冲突/时间戳（库层与 GUI 共用同一策略）
omnicrawler convert --from in.csv --to out.xlsx --on-conflict rename --preserve-timestamps
omnicrawler convert --from in.csv --to out.xlsx --output-dir delivered --name-template "{name}_{date}{ext}"

# 具名配方：内置 + 自定义 JSON（未知键/枚举降级并告警，不炸旧配置）
omnicrawler convert --from in.csv --to out.parquet --preset table-archive
omnicrawler convert --from in.csv --to out.parquet --preset my-preset --preset-file my-preset.json
```

> ★ 2026-12-01：本节原来还列了 6 条 `python -m omnicrawler.convertx ...` 的示例
> （`--list-presets` / `--list-paths` / `--plan` / `--watch`）。
> **`omnicrawler.convertx` 已整体迁出宿主**（现在是可选插件 document-workbench 的
> `omnicrawler_docs.convertx`），宿主侧执行 `python -m omnicrawler.convertx` 会直接
> `No module named omnicrawler.convertx`。那 6 条命令**一条都跑不通**，
> 而它们躺在「agent 面」文档里 —— 照着做的 agent 会连续失败。
> 现只保留宿主真正提供的 `omnicrawler convert`（配方、冲突策略、命名模板都在它上面）。

文档族出口：`txt/md/html/docx/pdf/xlsx`（表格与标题层级保留）；图片族：
`png/jpg/webp/bmp/tiff/gif`（Pillow）。图片只与图片互转，不做图片→表格。

## 记录全文检索（search）

`omnicrawler search` 对**已采集记录**做全文检索：SQLite 内置 FTS5（倒排索引 +
BM25 排序 + `snippet()` 高亮），**零新依赖**。默认关闭。将任务配置中的
`storage.records_fts_enabled` 设为 `true`，首次运行任务或调用 `search` 会索引现有记录。

```bash
omnicrawler search -c task.yaml --text "价格表"
omnicrawler search -c task.yaml --text "charlie delta" --run-id <run_id> --limit 20 --offset 40
```

stdout 是纯 JSON：`{"query", "run_id", "total", "limit", "offset", "engine",
"results": [{"record_id", "run_id", "source_url", "record_type", "data",
"score", "snippet"}], "workspace", "database"}`。`snippet` 里命中片段用
`<b>…</b>` 标出。

★ **两条必须知道的边界**：

1. **检索词至少 3 个字符**。分词器是 `trigram`（按 3 字符滑窗建索引，中英文都能
   子串命中），短于 3 字符的查询**命中不到任何东西**。这不是缺陷而是分词器性质，
   所以检索层**显式拒绝**并说明原因（退出码 2），而不是悄悄返回空结果 ——
   后者会让 agent 得出「库里没有这条记录」的错误结论。
2. **不新增 `query` 子命令**。SDK 的 `omnicrawler.sdk.query()` 查的是「最近一次
   运行的状态与结果」，不含文本检索；CLI 另起一个同名命令会让同一个词在两个面
   指两件事。检索因此叫 `search`。

检索词里的 FTS5 运算符（`AND` / `OR` / `NOT` / `:` / `*` / `(` / `)`）一律按**字面量**
处理（内部包成短语），不会变成语法错误。

## 边界（如实说明）

提取修复使用结构化 CLI：先 `omnicrawler repair preview -c task.yaml --evidence evidence.json --candidate candidate.json`，确认完整留出与历史证据后显式 apply，后续 observe 或 rollback。详情见 [修复工作流](REPAIR_WORKFLOW.md)；缺证据不覆盖配置，模型网页内容不能扩展工具权限。

任务复用按 `validate → plan → sample → templates capture → render → validate/plan/sample → run`，参见 [任务复用](TASK_REUSE_WORKFLOW.md)。历史试跑只是参考，新参数不能跳过验证；登录、API、分页等复杂捕获会明确拒绝。模板导入/导出仅验证哈希，不替代市场签名。合成离线场景位于 examples/task_reuse/templates/public_list.yaml，可在该示例目录用 `templates export-pack examples/public-list -o scene.zip` 导出，包内原文与 expected 为离线验证输入，不会请求 example.test。

选定交付分析用 `analyze-archive --manifest manifest.json -o report`，默认本地事实；仅显式 --ai 和任务隐私/预算允许时调用模型。status=paused 时保留事实，需判断 next_action 后重试；模型解释仍 requires_review=true。参见 [证据报告](ARCHIVE_ANALYSIS.md)。公开 PDF 下载用 [论文交付流程](PAPER_DOWNLOAD_ACCEPTANCE.md)，先 `recovery failures` 读取指纹，再 `recovery retry-failed --fingerprint ...` 与 resume；普通 HTTP 403 不解释成登录失效。

- 契约描述的是**调用面**（命令 / 参数 / 输出形态），**不承诺**任何单个命令的业务语义；
  业务语义以各命令的 `--help` 与对应文档为准。
- `stdout_source=unknown` 一旦出现就是缺陷：它意味着新增命令时既没接 `_json()`、
  也没在 `tools/gates/check_agent_surface.py` 的 `DECLARED_OUTPUT` 里声明形态。


## 组件（components）—— 装什么、能不能跑，都要显式确认

组件的 CLI 面与其它命令同规矩：**默认不联网、默认不写盘**，破坏性/外联动作必须显式。

```bash
# 1) 只读：看要拉哪些 URL、多大、什么哈希（一个字节都不下载）
omnicrawler components inspect-recipe --recipe recipe.json

# 2) 装配：默认只展示计划；加 --download 才真的从上游拉字节
omnicrawler components install-recipe --recipe recipe.json --download

# 3) 运行：在**隔离子进程**里跑已装配的 Wheel-Pack 组件
omnicrawler components run --component-dir <已装配目录> --payload '{"...":1}'
```

- **退出码与 `stdout` 形态**：`install-recipe` 的 `stdout` 是**给人看的文本**
  （`组件：` / `安装到：` / `入口：` / `recipe 摘要：`），**不是 JSON**。
  脚本要从里面取安装路径，解析 `安装到：` 那一行；`run` 的 `stdout` 才是 JSON。
- **`run` 的协议**：组件从 `stdin` 读一个 JSON 对象，向 `stdout` 写一个 JSON 对象；
  失败时也写 JSON（`{"ok": false, "stage": ..., "error": ...}`）。
  `stage` 指明炸在 `import_component` 还是 `backend`——**先看 stage，不要只看退出码**。
- **`--payload` 缺省为 `{}`**；传 `@文件路径` 可读文件。
- **纯数据组件**（如 Tesseract 语言包）没有 `runner`，装好即完成，**不该调用 `run`**
  （它没有 `site-packages`，`run` 会报「不是 Wheel-Pack 形态」）。
- **启动前二次校验**：`run` 会按 `component.json` 重算每个文件哈希。
  组件目录被改动过就跑不起来——这是判据，不是故障。
- **子进程隔离**：组件不继承宿主的 `LD_LIBRARY_PATH` / `DYLD_LIBRARY_PATH`
  （冻结包里那两个变量指向宿主 `_internal/`，泄漏进去会让组件调用的外部命令
  命中宿主打包的旧版系统库）。

组件的形态判据、颗粒度原则、可选能力声明与「什么该拆成组件」见
[组件体系](COMPONENTS.md)，以及项目根《优化方案.md》§十五。

### 自动分析保留中文需求

`omnicrawler auto-analyze <URL> --request "从 <URL> 采集前两页名言正文、作者和全部标签，导出 Excel。" -o task.yaml`
将需求页数、字段、多值及输出格式写入自动配置；无法可靠推断的字段或不支持的自动操作明确报错，不写假成功配置。随后按常规先试跑再运行。HTML 下一页使用 `source.follow_xpath` 仅跟进已识别的下一页链接，避免登录或导航消耗页面预算；它不关闭域名、robots 或出网边界。

自动列表中，标题属性仅在对应可见标题时采用；标签用 `all: true` 保留数组。稳定详情链接对应 `extract.deduplicate_by` 时，同实体、同数据在同轮只交付一次，内容变化或标识缺失保留原记录，不按同名标题合并。

### 抓取性能开关（2026-11-27）

两个**默认关闭**的可选开关，装上都有实测收益，默认关闭是为了「不配置时行为与今天
逐字节相同」：

```yaml
http:
  keep_alive: true     # 连接复用：同一站点连取 10 页 14.0s -> 3.7s
```

`keep_alive` 只对**幂等 GET/HEAD** 生效（POST 复用有重放风险）。开启后仍逐请求走
`EgressBroker`、仍固定到已批准的 IP（防 DNS rebinding）、TLS 的 SNI 与证书校验
仍用原域名 —— 它换的只是「连接是否重建」，不换任何安全边界。

★ **两条路径必须逐字节等价**，由 `tests/unit/fetching/test_keepalive_fetch.py` 守着。
  这不是空话：该特性落地当天就因「自己发请求」漏掉三件 urllib 免费提供的事，
  每一件都是**静默的错误数据**：

| 漏了什么 | 症状 |
|---|---|
| 跟随重定向 | 301 被当正文返回（`status=301, body=b"moved"`）|
| 发送/保存 cookie | 登录态完全不生效（服务端看到每条请求都是未登录的）|
| 每请求只占一个 egress 并发槽 | `maximum_concurrency: 1` 时每遇跳转就报预算耗尽 |

因此这条开关的判据不是「快不快」，而是「**与 urllib 路径同结果**」；
组的末尾有两条 `test_both_paths_agree_on_*` 直接比对两条路径的输出。

### SPA 的内嵌数据（2026-11-27）

现代前端（Next.js / Nuxt / Gatsby）把整页数据放在 `<script type="application/json">`
或 `window.__INITIAL_STATE__ = {...}` 里，DOM 只剩一个空挂载点。这类页面**不必开浏览器**：

* `auto-analyze` 在「HTML 结构给不出列表」时会自动改用内嵌数据，产出
  `extract.embedded_json`（`item_path` + `source`）与 `source.kind: static_html`；
* 手工配置时字段规则写 `source: embedded_json` 即从**整页**取一次（文档级）；
  再加 `record_level: true` 才是「相对当前记录取值」—— 不加就会广播给每一行；
* `application/ld+json` 仍归 `jsonld` 来源，两者不重复提取。

判断顺序是**先 DOM 后内嵌数据**：有可用列表 DOM 的站点行为完全不变。

发现遗漏用 `recovery coverage --limit 100 --offset 0`，可用 `--run-id` 核对历史。明确选择父请求后 `recovery retry-discovery --fingerprint ...`，再 `resume -c <配置>`；范围、robots 与预算仍生效。参见 [发现清单与补采](DISCOVERY_COVERAGE.md)。

### 只读试算选中的缺失字段

`omnicrawler reprocess -c task.yaml --run-id RUN_ID --selection cells.json` 接受格式 1
的选区，例如：

```json
{"format":1,"cells":[{"record_id":"RECORD_ID","field":"price","json_path":"price"}]}
```

只查已核对的 JSON 归档；不请求网站、不启动重提取、不写记录、复核状态或交付。
同一次最多 64 个格、16 组来源和规则。同源同规则合并验证，输出仅含明确选中的格，
已有值（包括 null、0、false 和空文本）不当成缺项。
标为 `ready_for_review` 的格可单独复核；过期或缺原件不补写，其他格不受影响。

### 在同一份交付视图上预览多个本地分支

`omnicrawler delivery branch-preview -c task.yaml --run-id RUN_ID --view Products --conditions branches.json`
只读扫描同一次成功运行中的现有视图，不复制工作区，不采集，不发布。
使用原任务配置和工作区。父运行路径、任务身份或启动配置不符，或预览范围内有人工更正时拒绝混用。
`parent_config_check: matched_setup` 表示核对了启动配置和默认交付记录，不证明当前文件字节、独立授权或全量数据完整。
旧式同名同路径、无稳定任务 ID 的历史库，仅在该运行无 `setup`、`export`、`export_input` 且整库无交付回执时允许只读预览。
此时标记 `legacy_unverified`，不能视为已绑定的父快照。混有其他轮次的交付回执时，不推断旧运行的归属，拒绝旧式回退。

```json
{"version":1,"branches":[{"name":"All","conditions":[]},{"name":"Budget","conditions":[{"path":["price"],"op":"lte","value":50}]}]}
```

仅用视图允许展示的字段做类型明确的比较；缺字段、脱敏或类型无法核对记为未知，不当作不匹配。
返回父运行、视图和已扫描证据的摘要。扫描达到上限时标记截断，计数不是全量；结果不是新的交付。

### 回看两个日期窗口的实体趋势

使用 `omnicrawler delivery trend-preview -c task.yaml --run-id RUN_ID --view Suppliers --definition windows.json`
从同一份已选交付证据对照两个不重叠的日期窗口，例如：

```json
{"version":1,"date_path":["date"],"entity_path":["supplier"],"previous":["2030-01-01","2030-02-01"],"current":["2030-02-01","2030-03-01"]}
```

只接受日期值 `YYYY-MM-DD`，不把时间戳擅自转换为日期，截止日不计入。
分别报告贡献行、去重实体和已知缺席样本，保留日期或实体无法判断的行数。
观察到的跌幅不是原因，也不是源站删除证明。扫描截断时不报告跌幅或缺席总数；命令不联网、不改交付。


已结束运行的只读预估：`omnicrawler plan -c task.yaml --impact-run RUN_ID --compare proposal.yaml`。
仅变更本地文件任务的非主键 JSON 字段时，`local_request_links: consistent_receipts` 表示同次运行的请求、200 响应、成功抓取与观察回执和已保存记录能直接对应。下一步仍须核验原件（`verify_source_before_projection`）。
仅在原任务与提案指向同一组相邻的 1–8 个 JSON 文件、至多 10,000 条记录且各核对回执或记录不超过 1 MiB 时，才可能缩小范围。使用额外去重或关联规则、缺件、重复、主键不清或超限时，`review_required` 要求扩大核对范围（`review_full_scope`）。
预估读取配置和历史状态库，不读取当前输入或归档内容，不联网，不改业务记录或交付，不发起重算；不证明依赖图完整、原件可用或旧结果可复用。SQLite 只读连接仍可能创建或更新 WAL/SHM 协调文件。

多任务匿名种子共享预估：omnicrawler plan -c task-a.yaml --share-preview task-b.yaml（可重复指定，最多 10 个任务）。
只比较选中的独立工作区、明确允许域上的无查询 HTTPS REST GET 种子，以及相同的配置路由。
输出中的逻辑种子槽、暂定组数是纸面预估，不是互联网可达性、已共享响应或已经节省的请求数。
预估仅读配置，不作 DNS、robots 或网络调用，不写工作区，不授予后续网络访问权限。
认证、条件请求、插件、不同的语言/路由以及不确定的目标不共用；实际协调器必须单独验证各自预算、终址和响应。

### 单快照覆盖预估（仅本地，不改变采集顺序）

`omnicrawler plan -c job.yaml --coverage-preview coverage.v1.json`

成功时直接输出 JSON。需要统一的错误格式时，在 `plan` 前加全局选项 `--json`。

已有一份**同一时点、同一业务键**的完整清单时，可以比较新空队列按原序取前 K 个种子和有各组下限的选法。
例如 A、B 各有成员 1 和 2，C 有成员 3。预算为两次提交时，原序只能覆盖两个成员，改选第 1、3 槽能覆盖三个，也照顾到第二组。
预估只读这两个本机常规文件，结果仅发往 stdout；不与其他预估、比较、运行修订或文件输出合用。两个路径各指定一次，不接受链接、设备路径、网络路径或上级目录跳转。

`job.yaml`（UTF-8，至多 1 MiB）。这是静态任务子集的示例，不是放宽普通任务的配置规则：

```yaml
source:
  kind: crawl
  seeds: [https://example.org/a, https://example.org/b, https://example.org/c]
crawl: {strategy: priority, max_requests: 2, max_pages: 2, max_depth: 0}
http: {retries: 0, max_redirects: 0, auto_browser_fallback: false}
egress: {allowed_domains: [example.org]}
plugins: {paths: [], enabled_market_plugins: []}
incremental: {skip_unchanged: false}
extract:
  mode: html
  item_selector: article
  fields: {sku: {selector: .sku, required: true}}
  deduplicate_by: [sku]
```

显式正整数提交预算 K = min(max_requests, max_pages, 种子数)。max_pages 至多 1,000,000，预估输入 max_requests 至多 100,000,000。仅同一明确允许域下的匿名 HTTPS GET 静态种子；
路径使用简单 ASCII 段，不含端口、查询或片段。保留严格的 robots、DNS 和 TLS 检查。仅一个必填的 HTML 业务键，也是唯一去重键。
不要加入账户、环境变量、密钥引用、YAML 锚点或标签、插件路径、外部文件、分页、反馈、增量或渲染等其他选项。

`coverage.v1.json`（UTF-8，至多 128 KiB，深度至多 8）。仅为预估提供数据，**不写入任务配置**：

```json
{
  "version": 1, "snapshot": "2026-12-14", "field": "sku", "units": "coordinator_submission",
  "weights": {"1": 1, "2": 1, "3": 1},
  "roster": {"main": ["1", "2"], "small": ["3"]},
  "floors": {"main": 1, "small": 1},
  "candidates": [
    {"seed": "https://example.org/a", "cost": 1, "members": ["1", "2"]},
    {"seed": "https://example.org/b", "cost": 1, "members": ["1", "2"]},
    {"seed": "https://example.org/c", "cost": 1, "members": ["3"]}
  ]
}
```

- 一份清单只声明一个时点，字段名与必填键相同。每个种子按字面值一一对应，2–96 个，每项成本为整数 1，含 1–64 个不同的已知成员。
- 1–1024 个成员各有非负整数权重（至多 100000）。分成 1–8 个互斥且完整的非空组，每组声明下限（0 至该组人数），组名、成员和时点标识为 1–128 个字符。
- `fifo` 和 `recommendation` 中的 `slots` 按 YAML 顺序从 1 起算，`group_slot` 按 roster 顺序从 1 起算。只显示组序号、命中数、分母、下限和比率等摘要，不回显 URL 或标识。先满足各组下限，再最大化去重权重，相同收益优先早槽。
- `predicted` 是可证明的模型选法。组合数不超过 4096 时穷举；超出后只在权重全为 1、候选互不重叠、每项只含一组成员时按各组最短达标前缀再补满余量。已证下限无法满足为 `infeasible_model`，超出可证范围为 `unproven`。未提供名单为 `unknown`，非单位正整数成本为 `unsupported`；这些状态都不推荐槽位。其他格式、标识映射或配额错误会拒绝输入（退出 2），不会退回普通 plan。

预估看不到新页、失败、重定向或成员变化，不能验证名单来源或实际站点覆盖，不折算 robots、重试、流量或费用。
实际命中、成功和覆盖均为 null；不访问网络、工作区或历史数据库，不签发执行许可，正式运行不会读取预估结果。
