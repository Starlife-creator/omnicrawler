# OmniCrawler 配置参考

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行

## 用户设置和任务配置

- **用户设置（Profile）** 在启动时可用。界面语言、主题、无障碍、通知、更新源以及默认工作区目录
  等首选项通过「设置」管理。便携版把这些设置保存在应用数据目录的 `settings.ini`。
- **任务配置（Project）** 通过「文件 → 新建任务」或「文件 → 打开任务」进入。每个任务的目标网址、
  采集规则、资源档位、输出格式和插件授权保存在该任务的 YAML 中。「任务」菜单提供试跑、站点识别、
  定时运行和结果对比等操作。

任务配置为 UTF-8 YAML。同一层级的键只写一次。运行和迁移遇到重复键时会报告两处位置，请合并同名设置后重试。未知顶层字段会在迁移和 GUI 往返保存时保留。相对路径以配置文件所在项目根目录解析。

同一层级不能重复写键。例如，两个 `crawl:` 段应合并成一个，否则校验、运行和迁移都会报出两处位置，而不会让后段覆盖前段。使用 YAML 合并键（`<<`）继承默认设置时，仍可显式覆盖继承的值。

## 最小配置

```yaml
config_version: 5
project: {name: demo, workspace: work/demo}
source: {kind: static_html, seeds: [https://example.org/]}
http:
  user_agent: "DemoCrawler/1.0 (+contact: owner@example.org)"
  respect_robots: true
extract: {mode: auto, fields: {}}
outputs: {jsonl: true, csv: true, xlsx: true}
```

## project

- `name`：任务名。
- `root`：可显式指定项目根；相对路径以任务 YAML 所在目录为基准。未指定时先查找所在目录和上级的 `pyproject.toml`，再使用 `configs/` 的父目录或任务 YAML 所在目录。若上级目录拒绝探测，校验会提示你明确指定项目根，不会猜测或跳过不可访问的目录。
- `workspace`：状态库、原始响应、附件、诊断与结果目录。

## source

- `kind`：`static_html`、`crawl`、`focused`、`incremental`、`url_list`、`rest`、`graphql`、`form`、`sitemap`、`feed`、`browser`、`file`、`media`、`websocket`、`sse`、`long_poll`、`redis`、`scrapy`，或插件注册名称。
- `seeds`：URL 字符串，或含 `url/method/headers/payload/render/kind` 的对象。
- `http_first_detail_paths`（可选；不写或 `[]` 均保持继承渲染）：仅当你已核实目录下的详情能直接通过 HTTP 提取时，声明如 `source: {kind: crawl, seeds: ["https://example.org/list"], http_first_detail_paths: ["/catalog/item"]}`。只匹配同源普通链接的**直属一段**（`/catalog/item/123`，不含查询、片段或编码路径），区分大小写；最多 32 个字面目录，每个 2–256 个字符，段首为英文字母、数字、下划线、波浪号或连字符，后续还可含点。它不猜测链接、不授予访问权限，也不是 `crawl.priority_detail_paths` 的排序提示。
  - 生效范围：普通匿名只读 `crawl`，父页因 JavaScript 空壳自动升级，无重定向，子页恰好达到 `crawl.max_depth`。使用内置 `extract.mode: html`、`item_selector` 和至少一个带 `selector`、无默认值的 `required: true` 行字段。须保留 `http.auto_browser_fallback: true` 并关闭 `browser.capture_api_responses`。显式浏览器、认证/会话持久化、自定义请求头、代理、交互、更新监控、分页配置、逐 URL 模板、插件处理器、已识别翻页与附件均不走该优化。
  - 同一目标既是普通链接，又是 `iframe` 来源时，合并后仍沿用父页的浏览器路线。只把实际生效的必填 CSS 行字段当作声明依据：若 `xpath` 或另一组 `selectors` 覆盖了 `selector`，不能靠这个字段改走 HTTP。空白行选择器和切换到内嵌数据的 `embedded_json: {}` 也不符合条件。
  - `browser.capture_api_responses: false` 只关闭响应正文采集，浏览器仍可能记录 API 的地址、状态、方法等元信息。详情改走 HTTP 后不再产生这些浏览器观察；必须确认不依赖这些元信息，不能把关闭开关当作两条路线的证据完全一致。配置了额外 API 来源或依赖结构化来源字段时也保留原路线。
  - 详情如仍是 JavaScript 空壳，按原规则升级。非空壳的字段缺失由原质量检查处理，**不代表自动补齐**；合法空列表仍需 `extract.processor_options.collection_contract.empty_selector`。这不是自动等价证明；若价格、库存或后续发现依赖渲染，不要声明该目录。
- `method/headers/params/payload/content_type`：API 或表单请求参数。
- `pagination`：页码型使用 `type: page`、`parameter/start/end`；服务端 next URL 使用 `next_path`；
  **响应头型**使用 `type: link-header`（可选 `rel`，缺省 `next`）—— 直接从
  `Link: <...>; rel="next"` 取下一页地址，不猜页码、不找字段（GitHub / GitLab /
  EuropePMC / Elasticsearch 等只给响应头的接口只能这样翻页）。
  ★ 它属于 **HTTP 层**，对 `rest`/`graphql` **与普通 HTML 来源**（`crawl` /
  `static_html` / `focused` / `incremental` / `browser`）**都生效**；
  游标（`next_path`）**只对 `rest`/`graphql` 生效**（它要求 JSON 响应体）。
  ★ 两种来源**互斥**：`type: link-header` 时再写 `next_path` 会被校验拒绝 ——
  否则 JSON 里那个字段会变成「看起来生效、实际被忽略」的死键。
  ★ **`location`（`query` ／ `body`，缺省 `query`）** 是分页参数**发到哪里**。
  **真实前置＝该种子请求的 `method` 为 `POST`**（`sources.py` 的判断是
  `template.method == "POST" and pagination.get("location") == "body"`）：不是 POST 时这一支
  不走，页码会照旧拼到 URL query —— **分页仍然工作**，只是位置不是 body。
  `source.payload` **不是前置条件**：缺省即 `{}`，页码照样进请求体；它可以是**映射**
  （如 `{"size": 10}`）或字符串，随 `content_type` 编码。
  ★ 表单里 `location` 渲染为**下拉**（选项即契约的 `choices`，见 `core/pagination.py` 的
  `PAGE_SHAPE`）；`payload` 仍**不在表单**里 —— 它属**透传字段**，从配置加载后**原样保留**，
  需要请求体请手写 YAML（`task_canvas_draft`）。
- `kind: sitemap`：**读 `<priority>` 与 `<lastmod>`**（2026-12-04 起）。
  `priority` 归一进 `[0, 1]` 并写入每条 `CrawlRequest.priority`（影响入队次序：
  sitemap 常有 5 万条而 `max_pages` 只给 100 时，"抓哪 100 条"不再由文档顺序决定）；
  `lastmod` 写进 `meta["sitemap_lastmod"]` 供增量与诊断读取。
  两者都容错（缺失 / 非数字 / 越界 ⇒ 忽略该字段，不猜）。嵌套地图 `<sitemapindex>` 一并支持。
- `kind: feed`：**读条目发布时间**（2026-12-04 起）。RSS 的 `<pubDate>`、
  Atom 的 `<published>`/`<updated>` 取第一个非空，写进 `meta["sitemap_lastmod"]`
  （与 sitemap 同名字段：两者语义都是"这条内容何时更新过"）。
  Atom 的属性式 `<link href>`（优先 `rel="alternate"`）与 RSS 的文本式 `<link>` 都认。
  没有日期就不写该键（不塞空串）。
- `query/query_file/variables`：GraphQL。
- `login`：`url/method/content_type/fields/headers`，先登录再复用 Cookie。
- `max_messages/duration_seconds/subscribe`：流式来源的硬边界。
  显式设置 `duration_seconds` 的内置只读长轮询，在非连接复用、单次尝试的 urllib 入口也限制响应头和正文读取；
  来源窗口先到按已完成事件结束，不读取迟到事件。浏览器、HTTPX、登录和重试等待不属于该读取保证。
  SSE 的只读任务显式设置 `duration_seconds` 时，HTTP 响应头和事件读取按更早的观察窗口或出网时限停止。
  观察窗口先到时只保留已完成事件，不视作采集完整，也不视作出网额度耗尽；不保证 DNS 或整个进程的硬退出时间。
- `source.sse_response_stream: {contract: native-sse-plaintext-v1, maximum_bytes: 65536}`：默认不存在，仅供明确选择的单次原生 urllib SSE GET。整数必须为 1–9223372036854775807。只允许一个不含凭据、查询或片段的直连 HTTP(S) 种子；维持 robots 和 TLS 验证，关闭浏览器回退，显式不加载插件（`plugins: {paths: [], enabled_market_plugins: []}`）。须为未压缩的 200 text/event-stream，且携带唯一、明确、正整数的 `Content-Length`；不支持分块、以断开确定长度的响应、重复或混合的长度/编码声明，也不支持代理、自定义头、登录、持久会话、扩展、外部存储、重定向、续跑或批次补跑。
  只计直接 SSE 响应中原生 HTTP 解析器接入的明文字节，包含状态行、响应头和响应体。不会再读取超过上限的字节；需要继续接收但额度已用尽、对方在声明长度前断开或响应末尾缺少完整事件分隔时，拒绝发布本次观测并保留上一份滚动成品和报告。按既有事件数或时间窗口主动提前停止时，这仍只是窗口内已读取的完整事件，不意味着完整收到了响应。它不包含 robots、DNS、请求、TLS/TCP 实际线路或内核流量，不替代 `http.max_response_bytes` 和 `egress.maximum_bytes`，不累积跨次用量，也不证明发生身份或采集完整。
- `local_files`：**本地文件入口**。`kind: file` 的真正入口，必须明确列出
  1–1000 个文件（相对于 `local_root` 或配置文件目录）。
  ★ **`seeds` 可以为空**：为空时回归全部 `local_files`（`sources/local_files.py` 的 `seed()`）。
  安全约束均由 `declared_files()` 强制：不得超出已解析的本地输入目录、不得是网络共享路径、
  不允许符号链接或目录联接。
- `local_root`：本地文件输入目录，可用绝对路径或相对路径；省略时使用当前配置文件所在目录，相对路径也从该目录解析。
  如果任务配置移到别处，或桌面 Worker 的快照位于不同目录，请确认输入仍是原本要读取的文件；如会变化，请把这个字段明确设为原先已授权的同一个本地输入目录（例如 `C:/example/project-inputs`），不要扩大读取范围。
  保存后重新进行只读试跑；旧试跑不授权变更后的输入位置。

## crawl

- `strategy`：`bfs`、`dfs`、`priority` 或 `random`。
- `max_requests`：普通队列每次成功提交给工作线程的任务计一次，包括随后失败、被拦截或取消的任务；调度重投另计。不是成功页数、底层 HTTP 重试数或实际外发数，不替代 `egress.maximum_requests`。交付的 `delivery.submission_budget` 记录提交上限、总数和互斥角色（附件、入口、分页、普通页、其他），只在正常收尾且用尽提交额度时仍有待抓项才判提交截断。`page_budget_exhausted` 单列页数截断；`budget_exhausted` 汇总两项。累计导出或没有可靠提交证据时不猜次数。
- `max_pages/max_depth/concurrency`：任务硬上限。`max_pages` 默认 100，`max_depth` 默认 3。
- `same_host/allow_domains/allow_patterns/deny_patterns`：范围控制。
- `dedupe_tracking_params`（默认 `true`）：链接发现时剥掉**纯归因**查询参数
  （`utm_*` / `gclid` / `fbclid` / `msclkid` / `yclid` 等）再按最终 URL 去重。
  ★ 同一篇文章的三个 `?utm_source=` 变体过去会**各抓一次**（实测）；
  名单**只含纯归因参数** —— `ref` / `from` / `source` / `spm` 在部分站点上参与内容选择，
  刻意不剥（宁可多抓一次，不可抓错页面）。设为 `false` 恢复旧行为。
- `strip_extra_params`（默认 `[]`）：**按站点**补充"纯追踪"参数名（小写）。
  遇到"这个站点的 `X` 参数确实只是追踪"时在这里显式加 —— 让那条判断成为
  **有记录的站点知识**，而不是散落在源码里的特例。内置名单**只增不减**。
- `focus_keywords`：根据 URL 与锚文本计分。 详情页优先可先尝试 `strategy: priority` 配合站点自己的详情路径关键词；`max_pages`、`max_depth` 和允许范围仍约束执行，不等于为详情分配硬配额。若想跟随页面中的 `source.follow_xpath`，应使用 `source.kind: crawl`，而不是 `static_html`。

- `priority_detail_paths`（默认 `[]`，不改变旧任务）：仅在 `strategy: priority` 下，按区分大小写的站内 URL 路径段优先安排**已发现且获准入队**的详情链接。它不匹配锚文字、不猜测地址，也不是硬配额。URL 的主机、查询参数和通配符不是这里的配置项。原有访问范围、robots、深度和页数预算照常约束；可和 `priority_pagination` 一起使用。例：`priority_detail_paths: ["/books/detail"]` 优先 `/books/detail/a`，不把 `/books/details` 当同一前缀。

- `priority_learning`（默认 `false`，不改变旧任务）：仅在 `source.kind: crawl` 且 `strategy: priority` 时启用运行内的可见特征在线排序。候选特征只来自访问前的 URL 路径词段、查询参数名、锚文本和深度（数字 ID 与查询值不入特征），绝不读取访问后的正文或响应；收益是本页**新入库的业务唯一实体数**（按 `extract.deduplicate_by` 的非空业务键；同键改价不是新实体；`review_required` 或契约失败记录不计；未配置业务键时退回新入库记录数，配置后追踪达到上限则不再给新实体奖励），重复页得 0；每个处理结果后更新一个带裁剪的线性排序器（权重 ±2、预测分 ±4），并在最多 4096 个 pending HTML 链接窗口内重排；静态 `focus_keywords` / `priority_detail_paths` 的优先级保留为基线，翻页轮换、robots、范围、深度、并发和预算仍先于排序生效。不额外发请求，也不承诺每个站点都增益。权重只在本轮内存中；续跑/补跑本轮停用学习并用既有持久优先级，避免新旧模型混用。暂不支持与 `priority_feedback` 同时启用。处理回执写入 `crawl` 检查点的 `priority_learning` 字段。测试入口：`tests/unit/core/test_priority_learning.py` 与 `tests/integration/test_priority_learning.py`。

- `priority_feedback: true`（可选，默认关闭）：只在 `source.kind: crawl`、`strategy: priority` 且指定 `priority_detail_paths` 时尝试用上一批真实入库的详情打破**同分**。要求严格遵守 robots、未放宽写操作保护；不用于登录态、跨站、主题过滤、试跑、断点续跑或自定义处理器。
  普通 HTML 页需有明确的条目选择器和必填、不含默认值的 `extract.deduplicate_by` 字段，且本页恰好新增一条通过质量检查、业务键本轮首次出现的记录；最多记 4096 组键摘要，满后停止提名。只考虑刚发现并正常入队的同源、同目录直属链接；父页和候选在提名和认领时都需有新鲜 robots 缓存中适用的显式 `Allow`。无证据不加权，不为排序发请求。
  若模板监测把**当前详情页**标为失效（如结构突变或字段大量缺失），该页不提名同目录链接，但仍照常记录已验收数据及本轮已见业务键。仅告警不取消资格；后续页面按各自当次结果独立判断。这不是整条路线的降权或恢复探测。
  每次最多保留 32 个候选，仅影响下一次认领，且不覆盖关键词高分、到期翻页、域容量或页面与请求预算。它不改变持久优先级，也不承诺每个站点都有增益。

- `priority_feedback_max_batches`（默认关闭）：仅在显式启用 `priority_feedback: true` 时可设为 1–1000 的整数。例：设为 2，连续两批领到合格同伴后，下一批暂停同分优待，按原排序认领。未领到同伴的非空批次会打断连续计数。空批次不算轮次。不会额外发请求或预留名额，也不改变高分优先、到期翻页、域容量与访问限制。
  适合优质详情不断引出同目录链接、同分浅层入口可能一直排不到的情形。其他入口也可能没有产出，启用后反而少抓有效记录。这是确定性轮换，不保证覆盖其他目录。启用且本轮符合反馈条件时，`crawl` 检查点的 `feedback_rotation` 记录版本、上限、领到合格同伴的批次及有可用提名却恢复原排序的批次；不代表同伴因优待才获选，也不把在途或失败当作收益。
  本地对照（`tests/integration/test_priority_feedback.py`）：入口后每次同目录详情都产出一条并引出下一条。固定 4 次主提交和 1 次 robots 请求，原反馈连续取得 3 条；上限设为 1 后，最后一次改查另一目录。该页产出 2、1、0 条时，总数分别为 4、3、2 条。空目录会少交付 1 条。这是在同分时换取覆盖广度，不是默认提速或增产。

- `priority_pagination`（默认 `{}`，不改变旧任务）：仅在 `strategy: priority` 下，把**已经发现且获准入队**的下一页与已有关键词排序穿插。例如：
  ```yaml
  crawl:
    strategy: priority
    focus_keywords: ["/detail/"]
    priority_pagination: {after: 2, selector: ".pager a.next"}
  ```
  `after` 为 1–1000 的整数。种子不计；认领 N 个普通请求后，如有可认领的 Next，给它下一次机会；同域多个等待中的 Next 在轮换槽按先入队先认领。未发现 Next 或该域暂无并发名额时照常认领，不预留空名额。默认识别已有 `a[rel~=next]`；可选 CSS 选择器用来**替代** HTML 标识，须选中实际 `a[href]`，只认已有允许链接。按当前配置生成的 API 游标/Link 头下一页也可参与。不会猜页码、将普通菜单自动当分页、争抢已执行的请求，或补抓被 `follow_xpath` / 范围 / robots 拦截的页面。可选 `prefer_next: true`（默认 `false`）仅在已经有合法入队 Next 时优先连续认领 Next 链（发现新 Next 仍继续），适用于明确希望翻页链/零产解锁优先的小预算场景；仍受范围、robots、预算、并发和域容量约束，可能推迟普通高分页，默认值保持原轮换语义不变。
  默认 BFS（无关键词/额外分值）按浅层、后按入队顺序；已有关键词计分在 BFS 与 priority 中均先按分数，再按浅层、入队次序，域名并发仍独立约束。并发时这保证的是**认领机会**，不是响应完成顺序或记录产量。可用预算不足以走到下一次轮换时不能保证翻页；恢复/新运行重新计数并沿用既有去重。核对最终交付和 pending 数，不能把预算触顶当作抓全。

## http

- `user_agent`：应含真实维护者联系方式。
- `timeout_seconds/retries/delay_seconds`：超时、重试与每主机间隔。`retries` 为总尝试次数（0 表示不重试，仍会尝试 1 次）。
- `retry_base_seconds/retry_max_seconds/retry_jitter`：指数退避。
- `retry_on_status`：发生重试的状态码列表，默认 `[408, 425, 429, 500, 502, 503, 504]`；设为空数组 `[]` 表示不重试任何 HTTP 状态码。
- `retry_max`：旧轨兼容别名，等价 `retries`，仅在未写 `retries` 时生效（非负整数，0 表示不重试）。
- `respect_robots/robots_fail_closed/robots_cache_ttl_seconds/robots_max_bytes`。
  ★ `respect_robots` 现在**同时**读 `Crawl-delay`：站点声明的节奏会**抬高**该主机的
  实际等待间隔（与 `delay_seconds` 取较大者）。此前只读 `Allow`/`Disallow`，
  即「能不能抓」尊重了、「抓多快」没尊重 —— 后者才是站点最容易因此封禁我们的一项。
  取该值**不额外发请求**（只读已缓存的 robots）。
- `robots_require_verified_response`（可选布尔，缺省关闭）：若任务不能接受规则文件缺失或不明确，请设为 `true`。
  适用于 `rest/crawl/static_html` 的无登录、无请求体 `urllib` GET；只用普通 URL 字符串种子，不含用户信息、查询串或片段。
  须设 `http.max_redirects: 0`、`http.retries: 0`（均为整数）、`http.auto_browser_fallback: false`、
  `session.bridge_to_http: false`，保留 `egress.enabled: true` 和 robots、TLS、DNS 校验及失败关闭。
  不用代理、自定义头、认证配置、持久会话、长连接、分页参数或浏览器动作。仅指配置入口，不检查 URL 路径中的隐含身份；
  请用全新工作区和公开的无凭据 URL，单件任务另限一个种子、一个正文且不发现链接。
  每次检查均需原地址直接返回完整 200：单一 `text/plain`，UTF-8，可核对长度，非分块、非压缩。
  成功策略只供当前检查，不继承缓存、最短重验间隔或条件请求；失败仍可缓存拒绝。每次读规则都计入出网预算，
  单件直接成功至少留两次（规则、正文各一次）。缺省模式仍按原缓存规则工作。
  首版只认一组 `User-agent: *` 后紧接连续的 `Allow` 或 `Disallow` 非空简单路径（以 `/` 开头，仅 ASCII 字母、数字及 `/._~-`）。
  复杂策略或其他指令即使有效也保守停止。所有 4xx（包括 404）、304、空响应、挑战页面或格式不明时都不获取正文。
  成功核验只表示响应符合这个子集，仍按原规则和出网预算判断具体路径；并非网站授权或签名证明。
- `crawl_delay_cap_seconds`（默认 `60`）：`Crawl-delay` 的**上限**秒数。
  **设为 `0` 表示不设上限**（完全照抄站点声明）。默认 60 的理由：真实站点偶有把
  `Crawl-delay` 写成 3600 的（多数是配置错误），照抄会让一次采集停摆一小时。
  ★ 被钳制时**打 WARNING 并记录**（站点声明 X 秒 → 按 Y 秒执行），
  并写进该请求的 `meta["crawl_delay_clamped"]` —— 静默的"变慢"用户无法解释。
- `max_redirects`（默认 `10`）：普通 `urllib` 采集在 YAML 或 JSON 中显式设为**整数 `0`** 时，robots.txt 和正文均不跟随 HTTP 重定向。
  布尔值、字符串和小数不启用这一模式；请使用整数。
  保留 `respect_robots: true` 和 `robots_fail_closed: true` 时，robots.txt 重定向会阻止正文请求。
  如只需要单次 HTTP 尝试，另设 `retries: 0`、`auto_browser_fallback: false`，并使用非浏览器数据源。
  这个限制不控制浏览器导航，也不代替链接发现范围或请求预算。
- `max_response_bytes`：单次响应的字节上限。
- `verify_tls`（默认 `true`）与 `tls_insecure_domains`：**TLS 校验降级必须是有作用域的**。
  这两个键共同构成一个开关，不能被单独使用：
  - `verify_tls: true`（默认）：一切照旧，`tls_insecure_domains` 不生效（若配了会提示「不生效」）。
  - `verify_tls: false`：**必须**用 `tls_insecure_domains` 逐台声明允许免校验的主机，
    否则配置校验直接失败。免校验只对名单内主机生效，**访问名单外主机会被出网层拦截**。
  - 条目只写主机名（不带协议/路径/端口，不支持通配符）；看起来不像内网的主机会产生风险提示。
  - 为什么不能只关全局开关：校验开关在传输栈里是**客户端级**的（httpx / Playwright 无法
    按请求逐主机切换）。若只做一半，就会出现「以为只对 A 放宽、其实对 B 也放宽」。
    因此这里选择明确不可混用，而不是留下看不见的全局降级。
- `allow_private_network`：默认 `false`；仅对自有或已授权内网站点开启。
- `resolve_dns/dns_fail_closed/dns_cache_ttl_seconds`：DNS 结果安全检查。异步 HTTP 传输无法安装
  DNS 固定后端时默认 `dns_fail_closed: true` 并拒绝启动；只有明确接受 DNS 重绑定降级风险时
  才可设为 `false`，其他后端初始化异常不会被该开关吞掉。
- `auto_browser_fallback`：检测到空壳动态页面时升级到浏览器。
  - 例外：匿名只读 `static_html` 使用内置 HTTP 和 HTML 列表规则、显式配置 `collection_contract.empty_selector` 且关闭浏览器 API 响应捕获时，若小型 UTF-8 页面上唯一明确的空标记有文字、没有记录，且脚本都只是 JSON-LD 数据块，系统可保留原 HTTP 结果（指标 `confirmed_inert_empty`）。只识别受限的简单标记和选择器，仍由正式提取确定空集合。可执行脚本、事件处理器、框架、刷新、样式、交互或不能确定的情形仍走原路径。
- `render_missing_fields: [price, stock]`（可选，默认不设）：仅当你知道**同一页内联脚本**会补全这些列时使用。保留 `auto_browser_fallback: true`，指定 1–16 个不重复的明细字段；只在字段当前必填且确实缺失时追加一次只读核验。关闭自动回退时不补证。
  - 适用于匿名 `static_html` 或已达到 `crawl.max_depth` 的 `crawl` 页；内置 urllib GET，严格 robots，200、未跳转、明确 UTF-8 的 HTML（不超过 200,000 字节）。使用内置 `extract.mode: html`、`item_selector`、`processor_options.collection_contract.empty_selector` 和简单文本 `selector`。用 `updates.identity_fields: [sku]` 指定始终可从初始页面提取、非空、同页唯一的必填静态身份。例：`sku: {selector: h2, required: true}`、`price: {selector: b.price, required: true}`。条件必填仅依据另一静态必填字段。合法空集、条件不适用、已有值（含 0）不会额外访问。
  - 只用 Playwright，设 `browser.capture_api_responses: false`，不配置动作、持久会话、代理、登录、额外请求头或插件。此项不改变原有显式浏览器和 JS 空壳路径，不为试跑、身份验证、访问拒绝、限流、定制处理器或未获支持的响应增加路由。未命中上述范围时仍执行原质量检查，不保证缺列都能补回。
  - 每个实际补证尝试关联本次主请求（`field_render` 步骤）。一次额外的同 URL GET 走原有授权、robots、限速和网络额度；正文摘要须一致。浏览器使用独立的离线页面，子资源不外发，不支持依赖外部脚本或 API 的补证。只交付完整且原有实体集和非空值都一致的渲染结果，不拼接字段。304 沿用同任务、同提取范围的有效记录观察；提取范围变化时重取正文。不能仅凭静态 HTML 未变推断过去的动态值仍然新鲜。
  - 开启时预检会增加解析开销。未补齐、实体冲突、正文变化或预算用尽会报告失败或部分成功。未成功的运行保留工作记录和诊断，不自动替换上次主交付。去掉该项可恢复原路径。
- `engine`：`urllib` 或 `httpx_async`。
- `headers/proxy`：全局请求头和单个授权代理。未填写 `proxy` 时不会继承环境代理变量；显式代理
  被视为可信网络边界，OmniCrawler 验证并固定代理地址，但目标域名的最终解析由代理负责。仅接受明确的 HTTP(S) 主机和端口，不接受路径、查询或片段。若需要认证，用户名、口令须同时提供，保留字符须按 URL 编码。验证错误不显示输入值；Playwright 的服务器地址与认证字段分开传递。

## browser

- `startup_budget: owned-egress-v1`（默认未启用）：仅供无会话的只读 `source.kind: browser` 原生 Playwright Chromium GET，要求 `chromium_sandbox: true`、TLS 验证和明确正数 `egress.maximum_runtime_seconds`。不支持自定义启动参数、任务代理/登录、定制请求头、动作、持久资料或试跑；不改变或证明系统代理设置。每次抓取用专属浏览器，不启动、共用或改变普通浏览器池。启动检查沿用既有出网停机开关且不占用请求名额；交给 SDK 的启动超时不超过剩余运行预算，超时或失去授权后才返回的浏览器不建页面。只读描述主导航的 GET 和无动作，子请求仍沿用既有出网策略。本设置不是驱动进程硬中断、整棵浏览器的出网隔离或线路计量，也不涵盖 Selenium。
- `chromium_sandbox: true`（可选）：要求 Playwright Chromium 启用自身进程沙箱。不允许自定义 `launch_args`；若内核或本机环境不支持，不降级到无沙箱启动。除非显式配置已有的可信 `executable_path`，仍用原来的 Chrome for Testing 通道。没有设置时保持原有计划和启动行为；不改变现有出网/TLS 控制，也不代表其他插件或浏览器入口已启用沙箱。
- `engine`：`playwright` 或 `selenium`。
- `headless/pool_size/wait_until`。
  - 普通只读 `source.kind: browser` 的 Playwright 任务，在明确配置 `wait_until: load` 与正数 `egress.maximum_runtime_seconds` 时，
    如果更短的导航时限到期且只得到部分 DOM，该页保持待处理，本轮不发布（`browser_navigation_incomplete`）；已有正式交付不变。
    可用 status 查看不发布原因。续跑仍受未交付记录检查保护；若被拒绝，保留原工作区，另开工作区做完整运行。
    未启用上述组合、带浏览器动作、试跑或插件批次不改变原路径。实际任务网络时限耗尽仍按网络预算另行报告。
- `selenium_fallback_engine`：默认 `none`；显式 `playwright` 允许 Selenium 受保护运行时不可用时使用相同出口策略的 Playwright，并保存 `renderer_fallback` 原因。只适用于公开任务；持久会话、浏览器持久配置或 `source.auth_check` 存在时拒绝回退，避免丢失登录状态。
- `actions`：`wait_for`、`click`、`fill`、`press`、`scroll_bottom`、`wait_ms`。 Playwright 的 `wait_for` 在选择器命中的任一元素可见时完成，适用于等待列表；`click`、`fill` 等仍需要明确的操作目标。
- `readiness.scroll_progress: true`：若最后一步是未指定 `pause_ms` 的 `scroll_bottom` / `scroll`，滚动前先核对 `readiness.selector`、`min_count`、`stable_ms` 和加载信号 `hidden_selector`。每步等待新 `identity_attribute` 值或新 `cursor_selector` 文本；未声明身份时只比较匹配元素的文本，不能证明已抓全。`required_selector` 要求每行有非空子字段且不等于 `text_not`。`end_selector` 可见且字段就绪才结束；若已到终点不再滚动。每步无变化窗口 `progress_timeout_ms` 默认 1000，整个就绪过程受 `timeout_ms` 限制。显式 `pause_ms`、`wait_ms` 不被自适应替换。
- 该模式只读取最终页面。反复覆盖首屏的列表应改用 `collection`（不可和上述自适应滚动并用）。两者可声明 `error_selector`：错误优先于末尾；集合保留已经确认的行并报告 `declared_error`。无变化、次数上限不是到达终点；指定终点却没看到时标为部分。
- `render_timeout_ms`（可选，1–120000）：导航、动作、就绪和收集合用的协作期限，受原线程池或看门狗限制。到期拒收迟到结果；不能强制中断驱动内部的同步命令。未设置时沿用原外层时限。
- `api_capture_origins`：Playwright 默认只保留当前页面同源的 XHR、fetch 和 JSON 响应证据，交付前按最终页面来源再筛一次。来源必须匹配协议、主机和实际端口；HTTPS 默认 443、HTTP 默认 80，不自动包含子域或其他端口。若站点使用独立 API，如页面在 `https://shop.example`、接口在 `https://data.example:8443`，请显式配置 `browser.api_capture_origins: ["https://data.example:8443"]`。只填 HTTP(S) 来源，不填路径、凭据、查询、通配符或片段；国际化域名请用 ASCII 域名编码。
- 此声明只扩展**证据采集**，不授权出网、不放宽 `egress`、不影响页面加载。跨源请求仍可满足显式 `readiness.response_url` 就绪条件，但未声明的跨源内容不进入 API 候选、字段、归档或模板。旧任务若从跨源接口提取字段或生成模板，需补充该接口来源。首次从旧版不限来源的采集结果切换过来，或变更许可来源时，比较范围变化：缺失记录只能视为可能删除，不以此发送确认删除通知。普通 HTTP 任务也可能自动升级到浏览器，因此同样适用。
- `capture_api_responses`：是否读取许可来源的响应体；关闭时仍可记录许可来源的请求及响应元数据。
- `max_api_response_bytes/max_api_capture_bytes`：单响应与单页面总捕获上限。

## session 与 auth

```yaml
session: {persist_cookies: false, name: default}
auth:
  provider: my_auth_plugin
  options: {audience: example}
```

`auth.provider` 在每次请求前调用插件。配置内密钥使用完整值 `secret://name`；运行时从 `OMNICRAW_SECRET_NAME` 或系统 keyring 读取。

## extract

内置 HTML 没有逐条字段规则时，基础正文 `text` 每条最多保留前 5000 个字符。实际超出时，普通任务的
`run` / `resume` 摘要一次提示本轮截断次数（`html_fallback_text_truncations`）。这是提取次数，
不是最终交付行数。需要更长正文时，在 `extract.fields` 为正文指定选择器并核对结果，不用安装扩展。

`extract.json_columnar: true` 可在 JSON 模式中将平行数组转成记录。让 `item_path` 指向数组列所在的对象，
字段路径相对于一行，例如 `accessionNumber`。空数组得到零条记录，各列长度不一致时报告结构错误。

`source.kind: site_oai_pmh` 配合 `extract.mode: oai-pmh` 处理 arXiv OAI-PMH。
`source.params` 设置首轮的 `verb: ListRecords` 和日期窗口，续页只发送 `verb` 与服务器返回的
`resumptionToken`。分页应用任务的页数和深度限制。

- `mode`：`auto/html/json/table/text` 或 processor 插件名。
- `parser/extractor`：独立 parser/extractor 插件；不可同时指定。
- `parser_options/extractor_options`：插件选项。
- `item_selector`：HTML 重复项 CSS 选择器。
- `item_path`：JSON 数组路径，支持点号、数字下标和 `[*]`。
- 内置列表的可选结构契约放在既有的 `extract.processor_options.collection_contract`。JSON 示例：`mode: json`、`item_path: $.products[*]`、`processor_options: {collection_contract: {object_array: true}}`。父路径必须唯一且实际存在；空对象数组交付零行，缺路径、对象代替数组、混入非对象则报提取错误并不交付部分行。HTML 示例：`mode: html`、既有逐行 `item_selector`、`processor_options: {collection_contract: {empty_selector: "#list .empty"}}`。只有页面明确给出空状态且无记录才是合法零条；既无记录又无空标记或两者同时出现均报错。选择器必须与实际网站授权可见的结构对应；协议不判断站点整体为空。未声明者沿用原抽取行为。
- 对已声明 JSON `object_array: true` 的任务，可额外设置 `root_literal: {key: type, value: FeatureCollection}`，要求实际顶层对象内该键恰好出现一次且值为指定字符串。子对象同名键、缺键或不同字面值不算匹配，匹配后仍需通过对象数组结构检查。它不假定通用的错误字段，不改变未配置的任务。该选项仅适用于一个明确列出的本地 JSON 文件和内置本地交付（设置 plugins.paths: []，不使用插件、外部记录库或附件/PDF 后处理）。未通过声明的根标记或数组检查时，本轮报告 collection_contract_mismatch，不替换上一次交付；真正的空数组仍是正常零行。
- `quality_threshold/review_low_confidence`。
- `review_policy`：默认 `recall`，所有配置字段缺失、已提取字段证据未验证或不支持均进入复核；不删除候选记录。`contract` 只按显式必填、证据要求和评分阈值判定，但已有证据冲突、值不匹配或标签不匹配始终要求复核。评分是契约符合程度，不是正确概率。该设置用于通用记录管线及其重提取候选；PDF 工作台使用自身字段校验和 OCR 复核配置。

HTML 字段规则：

```yaml
extract:
  mode: html
  item_selector: article
  fields:
    title:
      selectors: [h1, h2.title, "meta[property='og:title']"]
      attr: content
      required: true
      transforms: [normalize_space]
    price:
      xpath: ".//span[contains(@class, 'price')]"
      regex: "([0-9.,]+)"
      data_type: money
    canonical:
      source: opengraph
      property: url
    schema_name:
      source: jsonld
      path: name
    api_value:
      source: browser_response
      url_pattern: "/api/items"
      path: "items.0.value"
```

通用属性包括 `selector/selectors/xpath/attr/all/join/regex/group/default/transforms`。每个字段保存命中路径、原始值、清洗值、来源 URL 和置信度。

JSON 字段使用 `selector` 或 `path` 与 `type: jsonpath`。质量属性可使用：

- `required`、`required_if`（`equals/in/present`）。
- `data_type`：`string/integer/number/money/date/datetime/enum`。
- `pattern/min_length/max_length/min/max/values`。
- `cross_field`：`equals/not_equals/gt/gte/lt/lte`。
- `duplicate_key` 与 `anomaly`（字段、z-score、最小样本）。

JSONPath 支持的语法：`$` 根、`.key` / `['key']` 键（键名含 `.`、`[`、`]` 时必须用引号）、`[n]` 索引、`[*]` 展开、`[start:end[:step]]` 切片（步长不能为 0）。
不支持的写法一律在配置校验阶段报错：递归 `..`、过滤 `[?(...)]`、负索引 `[-1]`、路径首尾空白、非 ASCII 数字。

## transformers

```yaml
transformers:
  - name: normalize_company
    options: {dictionary: data/companies.csv}
```

按配置顺序在质量检查和存储前执行；插件可返回修改后的记录或字典。

### 本地 HTML：显式复制一个缺失列

不安装转换插件时，可以明确选择主程序内置的 `builtin.copy_missing_alias`。以下示例把同一行的 `title` 字符串复制到新的 `title_copy`；原字段、来源和已有证据保留，不为新列伪造采集证据。

```yaml
project: {name: local_alias, workspace: work/local-alias}
source: {kind: file, local_files: [input.html]}
crawl: {max_depth: 0, max_pages: 1}
egress: {enabled: false}
plugins: {paths: [], enabled_market_plugins: []}
extract:
  mode: html
  item_selector: article
  fields: {title: {selector: h2}}
transformers:
  - name: builtin.copy_missing_alias
    builtin: true
    options: {source: title, target: title_copy}
outputs: {exporter: default, csv: true, jsonl: true, xlsx: false}
```

用 `omnicrawler run -c task.yaml` 发起新运行，只处理明确列出的一个本地 `.html` 或 `.htm` 文件，不续跑、不重提取，也不混用其他转换器、插件导出器或外部记录存储。数据用主 SQLite 和普通导出交付，示例启用 CSV、JSONL。工作区若有不相干待处理项或仍有在途请求，会先拒绝，不清空旧队列。

每个输入须产生 1 至 128 行，每行源值须为非空字符串且最多 1,024 个 UTF-8 字节。任一行缺源值、目标已存在或目标名与保留交付列冲突，整组不发布，已有交付保留；运行失败诊断和原始材料仍可保留。没有 `builtin: true` 不会启用此功能；它不替换已选择的插件，也不是签名插件的批量转换或性能保证。

## download 与 incremental

- `download.enabled/extensions/media`：附件扩展名白名单和媒体下载。
- `incremental.skip_unchanged`：内容哈希不变时跳过派生阶段。
- `incremental.archive_raw`：保留原始响应；阶段级 `reprocess` 依赖此项。
  - **只读预演一列**：`omnicrawler reprocess -c task.yaml --run-id RUN --record-id ID --preview-field price --json-path "offer.price"`。配置文件保持原样；新路径相对于原 `extract.item_path` 下的单个条目。用已有列名预演替换，或用新列名预演新增。两个预演开关和两个 ID 须配齐；任一预演开关出现即禁止进入普通重提取。
  - 仅限已成功结束、写入端已关闭的原生 `extract.mode: json` 任务。原任务必须声明提取字段和 `updates.identity_fields`，且所选行所属的同一响应中每个业务键均完整、唯一。只读本次运行匹配版本的 `application/json` 本地 `.json` 原件，大小不超过 `http.max_response_bytes` 和 8 MiB 两者中的较小值。校验摘要和观察回执后，只按键和目标列提取，不按行号匹配。不会重访网址、读取新输入、调用插件、写回记录或重新导出。
  - 返回 `status: preview` 和**同来源全部记录**的目标列候选（原件摘要、记录 ID、基准版本摘要、旧值是否存在及新旧值），不是已应用或已验收。JSON 的显式 `null` 不等于缺失；任一新路径缺失、非单值、主键冲突、目标列或主键已人工修改、隐私或证据检查未通过时，整组返回 `status: blocked` 和原因，候选为空。非目标人工编辑不被替换。不得把预演当作活动数据库的锁定快照；非空 WAL、回滚日志或检测到的并发变化会拒绝预演。
  - **明确接受一格**：从候选中找到要接受的那条记录，复制其 `record_id` 和 `confirm_token`，运行 `omnicrawler delivery column-accept -c task.yaml --run-id RUN --record-id ID --field price --json-path offer.price --confirm TOKEN --reason "纠正价格取值路径"`。这是独立的人工确认步骤；不要自动把预演结果逐条回送。令牌是本地候选版本摘要，并非身份认证。运行、记录、字段、原件、规则、记录版本或候选变化时须重新预演。字段名限 128 字，单值路径限 256 字，预演与确认使用同一规则。含点号的字面键可用 `$['unit.price']`，不同于嵌套路径 `unit.price`；字段别名、备用路径与数组下标不会解除原来源的敏感标记或屏蔽规则。业务键、`extract.deduplicate_by` 及 `extract.unique_by` 的字段不能作为修订目标。原因限 160 字以内的非敏感短文本，不要填原值、新值、凭据或网址。
  - 成功返回 `accepted` 和 `revision_id`，完全相同的请求重试返回 `already_accepted`；同一运行中，一个原始记录的一个字段仅接受一个修订，其他选择会被拒绝。确认在原工作区内追加独立的修订回执，只存坐标、路径、摘要和确认时间，不备份字段值或原因原文。不覆盖主记录，不改变普通导出、既有文件或交付回执；`published: false` 表示没有发布。
  - **只读核对一格**：`omnicrawler delivery column-show -c task.yaml --run-id RUN --record-id ID --revision REV`。仅从仍可核对的原件重建此格。确认后，同来源其他行的非键列被编辑或单独过期，不妨碍本格按原件独立核验；全来源业务键仍须无歧义。若本行只有非目标列被人工编辑且主键、目标和证据均未变，仍可核对，`base_changed_unrelated: true`；目标修改、材料过期或无法重建时只给 `expired` 和摘要，不返回旧值或新值；坐标不符或无法验证回执时为 `blocked`。保留策略不变；工作区快照可包含当时的回执，显式回滚到较早快照不保留此后的修订，恢复时仍需要可核对的原件。

## processors.pdf

- `enabled`：采集后运行 PDF 流水线。
- `config`：首次创建 PDF 子项目时使用的字段模板。
- `project_config`：已有 PDF 子项目配置；留空则创建 `<workspace>/pdf/project.yaml`。
- 自动创建的子项目从 `<workspace>/<storage.objects.local_directory>/artifacts/pdf/` 读取附件；
  `source_manifest.jsonl` 与附件在同一目录。`local_directory` 默认是 `.`。
  已有子项目保留自己的 `input_dir`，不会被静默改写。旧版若指向 `<对象目录>/pdf/`，
  要处理采集到的文件，请将 `input_dir` 改为上述实际附件目录，不必重新下载。
  切换对象目录不会删除旧清单；本次交付位置以运行或导出的 `pdf_delivery.path` 为准（启用验证清单时）。
- `skip_ocr`：跳过错字层识别阶段。
- `ocr_backend`：`auto`（按本机实际可用后端在**运行期**选择：优先 Paddle，其次
  Tesseract；都没有时给出可操作的原因并记为失败，不再静默跳过）、`none`（不启用后端）、
  `paddle`、`tesseract`。`auto` 不会被固化成某台机器上的具体后端——任务搬到另一台
  机器后仍按那台机器的真实可用性解析。
- 主任务启用 OCR 时，若已有 PDF 子项目明确用本机 Tesseract（未配置租用组件），
  `ocr.device: gpu`（或 `gpu:0`）会在预检和执行时被拒绝，不会静默改用 CPU。
  此检查不表示探测或选择了可用设备，不改变未指定设备、跳过 OCR 或签名组件的处理。

PDF 子项目的 parser、OCR、retrieval、extraction、normalization、validation 和 fields 详见生成配置中的注释及用户指南。

## outputs

只重导某次运行，请用 `omnicrawler export -c task.yaml --run-id RUN`（从目标那一轮运行回执取 `run_id`，`status` 默认显示最近一次运行）。
`resume` 会启动新的一轮，默认交付是本轮结果。单独执行普通内置 `export` 时若省略 `--run-id`，
可能累计整个工作区中的历史记录，包括中断前保存的记录，不只包含这次续跑。记录批次与扩展路径另有
封存和运行选择限制。重导前请保留所需的旧文件，分享前核对记录范围。

可为普通本机 file/static_html/rest 任务显式开启 outputs.retain_verified_previous（默认关闭）。
对开启此保护的本机文件任务，显式重导原配置中已确认取消且未发布的运行会被拒绝。工作记录仍可查看，先前交付不会被这次重导覆盖。
要求单一内置默认导出器且启用 CSV 或 JSONL；不适用于手动重导、批次、流式、PDF 清单或删除通知。
上一轮是同一任务键、同一配置摘要（允许 GUI 重跑生成内容相同但路径不同的快照文件；不要求配置文件名逐字相同）且能由完整本机回执复读时，新一轮会保留本次已有的回滚副本，直到新运行成功终结且
新产物也能按同一规则核验。可用 delivery read-verified 按运行 ID 查本机交付。不会自动回滚或切换活动历史，
也不改变普通读者看到的滚动路径。终态后清理失败只记警告、保留目录；不改变已经提交的成功终态。中断、
竞争或无法核验新件时可能留下回滚材料；它不是永久版本存档，也不自动移除先前的不明目录。
当上一份已验证交付仍是当前活动文件、未启用 `page_markdown`，且新一轮属于同一任务键、完整配置摘要相同（GUI 每次重跑可能写入新的同内容快照路径也按同一任务比较）、执行计划、按实际导出顺序（`created_at, record_id`）的来源/记录类型/业务数据和附件回执都完全一致时，本轮保存采集尝试但不重发交付：结构化结果的 `delivery_outcome` 为 `not_published` / `no_business_change`，并带 `previous_run_id`；不会为本轮创建默认导出回执，也不会改写已有公开滚动文件。比较按规范化业务投影忽略随运行变化的 evidence 标注（如 `_semantic_change`），不是承诺证据文件可逐字节重建；附件回执按来源、路径、内容类型、长度与 SHA-256 核对。本轮不能由 `delivery read-verified` 当作新发布读回，仍应按上一已验证运行 ID 核验。只要配置、计划、业务值、顺序、来源、附件或后置自动交付条件有差异，或旧回执无法复验，就执行普通发布。
如果上一份确实保留在回滚目录，且仅旧版 `pipeline_summary.json` 无法更新，普通内置交付会按同一任务代次复验
新文件、输入和原提交回执再确认运行终态。结构化结果的 `pipeline_summary_status: unavailable` 表示旧摘要没有更新；
请按运行 ID 有界核验交付，不要将两个版本的固定路径文件混用。未通过回读或已请求停止时不走这一确认分支。
在有明确任务 ID、配置未改的普通本地文件任务中，如果中断时上一份仍可由回滚读出且本次成功导出回执对应的
滚动文件仍完整，恢复中心不会建议继续；恢复中心的继续操作、`resume` 和普通内置滚动重导会保留此未终结回执，
不会用新运行来认领它。请先保留并归档整个原工作区、按原运行 ID 查看上次确认的交付；需要另跑请选择新工作区。
这不自动结算旧运行，也不拦截普通新运行、其他重处理入口或已结束的运行。

```yaml
outputs:
  jsonl: true
  verify_jsonl: false
  csv: true
  verify_records_csv: false
  xlsx: true
  verify_records_xlsx: false
  verify_records_parquet: false
  verify_artifact_report: false
  retain_verified_previous: false
  parquet: false
  duckdb: false
  exporter: default
  plugin_exporters: [warehouse]
  optional_plugin_exporters: []
  exporter_options:
    warehouse: {table: records}
  ai_act_summary: false
  page_markdown: false
  privacy: null
```

如需独立回读本机主交付的 `records.parquet`，可启用以下选项（默认关闭）：

```yaml
outputs:
  parquet: true
  verify_records_parquet: true
```

只支持内置主导出器 `default`，且须有可用的 `pyarrow`。核对行序、列模式、值与类型。缺字段和显式 `null` 都写为 Parquet 空值，空字符串仍是字符串。复核采用本格式的列顺序，不要求与 CSV 或 XLSX 一致。
仅接受平面、无字段名冲突的同类型标量列：字符串、布尔、64 位有符号整数、有限双精度小数和空值。嵌套字段、混合非空类型或超限内容会拒绝本次导出，不覆盖旧交付。上限为 10,000 条、128 列、32 MiB 投影文本、64 MiB 暂存文件及压缩/解压声明总字节，文件尾最多 1 MiB。只核对受控暂存中的本次内置产物，不用于打开任意外部 Parquet。与 `verify_artifact_report` 的报告核对（`scope: report_only`）不同。

如需核对附件核验报告与本次交付摘要是否一致，可设 `outputs.verify_artifact_report: true`（默认关闭）。
本机内置主导出器 `default` 在发布前多读一遍暂存的 `artifact_integrity.json`，按内置格式对照摘要中
已经过本次隐私策略处理的 `artifact_integrity`，包括条目顺序、字段类型和内容。格式不符或读取失败时，
保留上一份交付。无需开启任何主表格式，不支持 Redis、Scrapy 或替代主导出器。

`delivery.artifact_report_readback` 中的 `status: matched`、`scope: report_only` 只表示报告一致。
例如，报告和摘要都如实记录附件损坏时，报告复核仍可通过。请另看 `artifact_integrity` 的
`ok`、`missing`、`corrupt`（如未被隐私策略移除）。这一步不重读原附件，也不验证来源或市场插件产物。

需要在覆盖旧结果前逐行复核 `records.jsonl` 时，设置 `outputs.verify_jsonl: true`（默认关闭）。
仅适用于本机内置主导出器 `default` 且须启用 `outputs.jsonl`；不能用于 Redis、Scrapy 或替代主导出器。
直接导出和受保护交付都会在发布前读回暂存文件，对照同一份脱敏后的记录，核对行数、顺序、编号、
来源、字段值、类型和证据。失败时保留上一份交付并报告文件和行号。成功时
`summary.json` 的 `delivery.jsonl_readback` 记下 `status: matched` 和行数 `records`。
这一步会多读和解析一次 JSONL，并保留每行的请求指纹。它不验证来源事实，也不复核 CSV、XLSX 或插件产物。

需要在覆盖旧结果前核对主表 `records.csv` 时，可单独开启 `outputs.verify_records_csv: true`（默认关闭）。
仅适用于本机内置主导出器 `default` 且须启用 `outputs.csv`；不适用于 Redis、Scrapy 或替代主导出器。
直接导出和受保护交付都会在发布前读回暂存文件，按同一份脱敏记录独立重建列名、顺序及每行应交付的文本。
逗号、双引号和单元格内换行按 CSV 解析，错误位置按逻辑行计数（表头为第 1 行）。复核失败保留上一份交付；
成功时 `summary.json` 的 `delivery.records_csv_readback` 记下 `status: matched` 和数据行数 `records`。
开启后会多读一次主表并逐行对照，沿用原有安全前缀、32700 字符截断及告警规则。它不恢复类型、
区分同样写成空白的值或找回截断内容，也不验证表格软件的显示、其他 CSV、XLSX 或插件产物。

需要在覆盖旧结果前核对 `extraction_results.xlsx` 的「结构化记录」主表时，可单独开启
`outputs.verify_records_xlsx: true`（默认关闭）。要求本机内置主导出器 `default`、`outputs.xlsx: true`
和已安装的 `openpyxl`；不适用于 Redis、Scrapy 或替代主导出器。直接导出和受保护交付都会在发布前
多读一遍暂存主表，按同一份脱敏记录核对列名、物理行列顺序、编号、来源、类型和写出值。不计算公式。
无论是否开启复核，新生成的主表列名和数据中的 `#N/A`、`#REF!` 等字面文本均按字符串写入。
开启复核时，即使显示文本相同，Excel 错误单元格也不能代替字符串。
未开启复核时，复用旧回执不会改写已交付的旧文件。
若当前 Excel 写入环境将单元格的回车换行变成单个换行，读回不一致也会拒绝发布。
复核失败、缺少 Excel 支持或主表超出行上限而丢行时，保留上一份交付。成功时 `summary.json` 的
`delivery.records_xlsx_readback` 记下 `status: matched` 和数据行数 `records`。
按内置写入器的长整数文本、数字有效位、安全前缀和截断规则核对；不还原被截断的内容，也不区分同样写成
空白的值。该结果不证明表格软件的显示效果、辅助工作表、附件、市场插件产物或来源事实正确。

上述四种格式的数据回读之一拒绝发布时，运行摘要
`export.delivery_outcome.exporters.default` 保留 `reason: invalid_input`，并以 `readback` 标明
本次拒绝的是 `jsonl`、`csv`、`xlsx` 或 `parquet`。这是当前运行的 `pipeline_summary.json`，不是上一份成功交付的
`summary.json`。它只指出实际失败的一项，不代表其他产物已复核。未开启、成功或其他类别的失败不加该字段。
`status --format text` 在主交付下展示该原因；`status --json` 的
`crawl.delivery.exporters.default.readback_at_run_end` 记录同一格式。它描述运行结束时的失败，
与后来可能已成功的 `latest_receipt` 分开。

正文自动交付默认关闭；显式设 `outputs.page_markdown: true` 后只从本次归档生成，可与结构化格式共存。已启用正文交付且没有明确的语义正文容器时，会尝试识别唯一可信的纯正文块；有多个候选或证据不足则按原有整页回退。不会为此默认开启归档、改变结构化采集规则，或关闭隐私过滤。[产物、独立回执与离线重试](DATA_DELIVERY.md#把网页正文读成-markdown而不是导出结果表)。

`outputs.privacy: {}` 使用应用 Profile 中的交付脱敏策略。`null` 保留既有任务的自动导出行为。
任务可以覆盖启用状态、识别类型、处理方式和字段路径规则。参见 [交付脱敏](DATA_DELIVERY.md#交付脱敏)。

主导出器始终必需。附加项默认也必需；例如给 `outputs.plugin_exporters: [feed-builder]`
配置 `outputs.optional_plugin_exporters: [feed-builder]` 后，Feed 内容校验失败不会中断其余交付。
此时显示「部分成功」，`export.delivery_outcome.exporters` 分项列出结果，`run --strict` 不返回成功。
旧的 `plugins.fail_open: true` 仍允许附加导出器失败后继续，但不会把漏交的项标成全部成功。
配置错误、主导出失败和交付前的质量门禁依旧会阻断操作。

修正该项配置后，使用 `omnicrawler export -c task.yaml --run-id RUN --retry-exporter feed-builder`；
只读取指定运行现存的记录，保留已成功的文件，不重复采集或重跑全部导出器。补导不改写历史采集终态，
补导回执只代表本次尝试。同名工件不会被覆盖；若同名已有旧件，要保留它并在配置中选新文件名。

`ai_act_summary` 额外产出 `output/ai_act_training_summary.json`——EU AI Act
Art. 53(1)(d) 要求的「训练内容公开摘要」，按委员会 2025-07-24 发布的模板三节结构
（通用信息 / 数据来源清单 / 相关数据处理 aspects）组织。内容侧取自 `artifacts` 表
并逐文件重算 sha256，来源侧取自 `source_url` 的实测域名摘要与模板元数据里人工声明的
`source_urls`/`license`/`verified_at`；**取不到的字段一律标 `GAP` 并附理由，不写
空白**（空白会被读成「无需申报」）。产物含四类**分离**的哈希，第三方可各自独立重算。
默认关闭：多数任务并不训练模型，开着只是多产出一份文件。

## storage

```yaml
storage:
  records_fts_enabled: false
  working_records_enabled: false
  objects:
    backend: local        # local 或 s3
    local_directory: .
    bucket: ""
    prefix: omnicrawler
  records:
    backends:
      - {kind: postgresql, dsn: "secret://postgres_dsn", table: omnicrawler_records}
      - {kind: opensearch, hosts: [https://search.example], index: omnicrawler}
    fail_open: true
    max_errors: 200
    include_pdf_projections: false
  retention:
    raw_days: 30
    artifacts_days: 90
    diagnostics_days: 14
```

`records_fts_enabled` 默认关闭。设为 `true` 后，运行任务或执行 `omnicrawler search` 会为已有记录建立索引。关闭后再次运行任务即停止维护索引。

`working_records_enabled` 默认关闭。仅在需要读取运行中的工作记录时启用；
从启用后的新运行开始记录实际接收、修改和移除的记录 ID，不给旧运行补造历史，
也不会把工作记录发布为交付。可使用 `omnicrawler status -c task.yaml --working-run RUN_ID`
读取有界分页，并用返回的 `cursor.stream_id` 与 `cursor.sequence` 组成
`--working-cursor STREAM:SEQ` 续读。取消任务的 working 记录仍可查看，旧交付保持不变。


SQLite 始终是本地恢复权威；外部后端是记录镜像。`max_errors` 限制摘要中保留的最近失败数（`0` 表示不保留样本），但 `storage.error_counts` 始终记录每个镜像后端的完整失败计数，避免长任务因重复故障无限占用内存。错误样本同时保留在兼容字段 `storage_warnings`。

## resources

- `minimum_free_disk_bytes`：磁盘低于此值安全停止，默认 512 MiB。
- `maximum_runtime_seconds`：0 表示不限制。
- `maximum_workspace_bytes`：0 表示不限制。
- `check_interval_seconds`：资源检查间隔。
- `adaptive_concurrency`：默认 `true`，根据实际延迟、失败/429 和资源压力调节新请求认领量，始终处于 1 与 `crawl.concurrency` 之间；关闭后使用固定上限。不会取消已在途请求，也不会改变 robots、延迟、任务范围或出口预算。
- `maximum_process_tree_bytes`：默认 `0`，不设置进程树 RSS 压力阈值；正整数提供自适应认领的内存压力参考，不能视为操作系统硬内存上限。缺少资源采样依赖时不伪报零占用。
  - CPU 和内存百分比必须为 0 到 100 的有限数，进程内存必须为非负整数字节。部分进程不可读时，界面标注“部分”，全部不可读显示“未知”，完整的 0 显示为 0 MB；未指定任务显示 --。已退出的子进程不再占用内存。
  - 即使其他读数不全，只要已有读数足以证明负载达到阈值，仍会降载。其余缺失、异常或不完整读数不能证明恢复，已有的降载不会因此提前解除。恢复仍需新的连续正常采样和健康响应，不改变站点限额。

## tuning（内部调优阈值）

这些参数影响**调度节奏**，不影响任务范围、robots、出口预算或数据契约。
一般无需修改；改错的代价是「停止按钮变慢」这类体验问题，不会导致数据错误。

```yaml
tuning:
  # 现场并发控制的样本窗口（默认 16）：窗口内样本参与延迟/错误率计算。
  live_history_window: 16
  # 现场并发控制的审计条数上限（默认 200）：记录每次降/升档及其理由。
  live_audit_limit: 200
  # 按域容量的上限（默认 1000）：超过后按插入顺序淘汰最旧的域状态。
  live_domain_capacity: 1000
  # 停止/暂停的轮询间隔区间（秒，默认 0.05 / 1.0）。
  # 下限太小会变成忙等，上限太大则停止按钮反应迟钝。
  run_control_poll_min_seconds: 0.05
  run_control_poll_max_seconds: 1.0
```

★ 这些键在 2026-11-29 之前**只有校验器在读**（`validate_config` 检查类型与区间），
而运行时用的是硬编码常量 —— 改配置不会有任何效果。现在都已接线，
由 `tools/gates/check_config_key_consumption.py` 守着「声明了就必须有读者」。

`tuning.review_weights`（复核风险评分权重）见「专业复核」相关文档；
`tuning.adaptive_*` 属仍在预览阶段的自适应限流，暂无消费点。

## browser 的内核选择

优先级：显式运行参数 / 槽位首选项 → 项目的 `browser.provider_id` → 旧项目的
`browser.engine`（驱动）和 `browser.kernel_family`（内核族）。例如
`provider_id: selenium-firefox` 使用 Selenium + Firefox，不会静默启动 Chrome。
需安装 Firefox 与 GeckoDriver（置于 PATH，或用 `OMNICRAWL_GECKODRIVER` 指定）。
Selenium Firefox 仍须经过 BiDi 逐请求拦截，不支持 Chromium 的持久 profile。

在「市场 → 组件 → 浏览器内核」确认后，选择会写入当前项目。已有且干净的项目
立即保存；新建或有未保存编辑的项目只改内存，须手动保存。选定其他内核不会沿用
上次的二进制路径或 channel。本机浏览器必须显式导入或设置 `provider_id: system-browser`、
`kernel_family` 和 `executable_path`；其他机器需要提供自己的路径。
「本机环境」只表示本机提供该运行时，不表示市场已签名，也不保证登录/录制支持 Selenium。

## egress（1.2.7统一网络出口）

```yaml
egress:
  enabled: true
  allowed_schemes: [http, https, ws, wss]
  allowed_ports: []             # 空表示按协议默认；否则只允许列出的端口
  allowed_domains: []           # 空表示沿用任务目标策略
  credential_domains: []        # 空时从入口、登录、AI与存储端点推导
  credential_purposes: [fetch, login, redirect, robots, browser, stream, ai, storage, plugin]
  maximum_requests: 0           # 0表示不限
  request_budget_scope: run      # run (default) or task
  maximum_bytes: 0
  body_budget_scope: run         # run (default) or task (requires request scope: task)
  maximum_concurrency: 0
  maximum_runtime_seconds: 0
  maximum_cost: 0
  circuit_failure_threshold: 5
  circuit_recovery_seconds: 30
  audit: true
  allow_unintercepted_selenium: false
  experimental_selenium_bidi_guard: true   # 默认开；false = 拒绝 Selenium 导航
```

采用任务级请求额度，仅支持原生 urllib REST/长轮询 GET，需要稳定的显式 project.task_id、
正整数 maximum_requests、http.auto_browser_fallback: false，以及 plugins.paths: []
和 plugins.enabled_market_plugins: []。暂不适用于登录、外部组件/存储、采样、文件下载
或其他协议。同一工作区、配置路径和任务身份下，独立进程的新一轮运行也继承此前已持久化的
broker 请求授权数。并行进程不能重复领用；已交给传输层但未确认的请求不会因取消或崩溃腾出额度。
额度耗尽后不开始采集，不会重写先前交付。只能在无历史运行、无遗留队列的独立工作区开启。
工作区与一个任务及其配置路径绑定，不能改回默认、更换任务或修改上限；确属新任务时使用新的显式
任务身份及独立工作区。旧工作区不迁入，旧配置省略此项保持默认，显式续跑仍按原来规则继承。

对同一原生 urllib REST/长轮询合同，可另外在新工作区将 body_budget_scope 设置为 task，
同时开启 request_budget_scope: task 并给出正整数 maximum_bytes。该额度只持久化应用层
响应正文读取（包括经 broker 读取的 robots 正文）；并发或进程中断导致用量未知时，
未结算的预留按已用保留。已用尽时新进程不开始采集，不会改写旧交付。开启后不得在原工作区
关闭、改变两类上限、切换任务，也不从只启用请求额度的旧工作区补推正文用量。
省略此项不会改变原有请求作用域或显式续跑语义。它不计量 HTTP 头、协议开销、内核已收
字节或线路物理流量，不适用于浏览器、其他传输或续跑外部写入。
此选项不改变应用字节、物理字节、时间、费用、并发及流事件窗口的独立口径，也不赋予重放权限。

当原生只读 Playwright 导航尚未派发且共用请求额度已满，会按额度耗尽停止，不启动或派发浏览器任务。
这不是预占额度；有余额时，导航和子请求仍须分别通过现有出口检查。
常规浏览器的 `maximum_bytes` 是应用记账：最终送入管线的页面按序列化后的 DOM 字节计入；
Playwright 启用 API 捕获时，纳入捕获的响应正文也单独计入。这不是线路字节硬上限，
不能据此推断页面、脚本、样式和其他子请求的实际收发总量。
同次导出的 `summary.json` 在记录了浏览器请求被预算拒绝时可出现
`delivery.browser_egress_budget_blocked: true`。字段缺席不等于已证明该情况没有发生，
也不替代普通页数或提交次数预算字段。

Playwright 和 Selenium 均须对浏览器子请求执行出口检查。Selenium 未能建立 BiDi 拦截时拒绝导航；
`allow_unintercepted_selenium` 已弃用，不会放行。用 `omnicrawler security-report -c <config>` 查看访问边界。

## plugins

```yaml
plugins:
  paths: [plugins/, plugins_installed/]
  allow_external_paths: false
  # 多索引（#77 Phase 1）：可同时启用多个 catalog 源。未配置时由 catalog_url 派生**唯一一条官方源**
  #（行为与升级前完全一致）。详见 docs/MARKET_ECOSYSTEM.md「多索引」。
  catalogs:
    - url: https://raw.githubusercontent.com/<owner>/<index-repo>/main
      kind: community        # curated（官方策展）| community（社区索引）| topic（主题聚合）
      priority: 10           # 同一 id 出现在多个索引时的展示优先级（小的在前，缺省 100）
      trust: ""              # 该索引的信任根（PEM 文本/路径/base64/hex:）；留空＝官方内置信任根
      enabled: true
  enabled_market_plugins: [site]
  permission_grants:
    site:
      version: 1.2.7
      artifact_sha256: "<64位SHA-256>"
      creator_fingerprint: "<有签名身份时填写>"
      permissions: [network:scoped]
  fail_open: false
  hook_fail_open: false      # 对齐 DEFAULTS；示例中曾写 true
  hook_options: {}
```

`plugins.hook_options` 按插件 ID 保存传给 `before_export` 的任务选项。
例如为 `validate-items` 设置 `required: [title]` 和 `key_field: id`。配置 `fail_on: [missing]` 后，遇到缺少必填字段的记录会阻断导出。

★ **`catalogs[].trust` 留空**不是"不校验"，而是**用官方内置信任根**；取数或验签失败的源会
**带着原因出现在报告里**（不静默丢弃）。三级信任信号（官方策展 / 社区索引 / P2P 未审核）
及其**各自不保证什么**见 `docs/MARKET_ECOSYSTEM.md`。

权限授权绑定插件 ID、版本和载荷哈希；插件代码或整包 manifest 变化后必须重新批准。旧字段
`approved_permissions` 仅在只启用一个插件时临时兼容，多插件配置必须迁移，避免权限横向复用。
`enabled_market_plugins` 是当前项目允许加载的市场插件 ID 白名单。缺失或 `null` 时保留旧项目
“已安装即启用”的兼容行为；市场 GUI 首次发生安装、启用、禁用或卸载后会写入显式列表。新下载插件只有
完成版本、载荷、作者与权限绑定后才加入白名单。

市场中的“安装”只把已验签文件放入本机，不会执行插件。需要先打开或新建一个项目，再在
“插件市场”选择插件并点击“启用到当前项目”，核对权限后确认。启用成功后，宿主会立即按当前
项目配置重新加载插件；带 `view` 的插件会出现在工作台侧边面板，带 `resource_provider` 的插件
则通过该面板选择资源目录。面板没有出现时，应查看启用弹窗中的首条加载错误；常见原因是项目
仍未授权、插件载荷变化导致旧授权失效，或当前版本不满足插件要求。安装、启用和授权都按项目
隔离，不应通过手工编辑 `plugins_installed/` 绕过。

声明式背景插件控制的是 OmniCrawler 工作台背景，不是 Windows 桌面壁纸。关闭插件面板只会
隐藏界面；要停止加载，应点击“在当前项目禁用”。禁用会立即卸载运行态并撤销当前项目授权，
但保留安装文件且不影响其他项目；卸载还会删除本机插件文件并清理相关项目状态。
背景表面始终处于操作控件底层并强制输入穿透；可选择整个应用客户区、完整工作区或当前内容画布。
背景可见度与前景面板不透明度是两个独立参数，高对比度模式会强制前景完全不透明。图片和视频由
宿主渲染，本地 HTML 使用受限渲染结果。无需插件时也可从“设置 → 工作台背景”选择本地媒体；
未启用背景时不会创建播放器或启动浏览器。
路径默认必须位于项目目录。生命周期事件包括 `before_run/before_fetch/after_fetch/after_extract/before_export/after_export/after_run/on_error/before_reprocess/after_reprocess`。

## self_update（应用自更新）

图形界面在「设置 → 检查更新」使用官方源和随包签名公钥。「设置 → 更新源」可保存 HTTPS 镜像，
留空恢复官方源。该设置属于应用，同一安装中打开任何采集任务都使用相同的更新设置。
内置 GitHub 发布源使用系统网络及 HTTP CONNECT 代理，支持 TUN 和本机加速器转发。
每次跳转都限制在官方发布渠道的 HTTPS 地址，并校验更新清单的签名与下载包的哈希。

`omnicrawler self-update` 省略 `-c` 时使用官方源和随包公钥。下列 YAML 字段用于命令行
通过 `-c` 显式指定的独立更新配置，适用于自建签名源、离线镜像等场景。

```yaml
self_update:
  feed_url: ""                 # 更新源基址（https://… 或本地目录）；留空 = 用默认更新源（见下）
  trusted_public_key: ""       # 留空 = 用随包内置信任根 configs/update_trust.pub.pem
                               # （也可写 PEM 文本 / PEM 文件路径 / base64 / "hex:"）
  edition: "Standard"          # 本机版本，用于选 (平台, 版本) 清单与资产键：Standard | Full
                                # ★ 2026-12-04 起 Full 已删除构建与 CI；此字段与客户端解析逻辑仍保留兼容
```

- **feed_url 默认值**＝
  `https://github.com/Starlife-creator/omnicrawler/releases/latest/download`
  （GitHub「最新 release 资产」固定链接：每版把更新清单当普通 Release 资产上传，
  客户端永远拿到最新那一份——免版本号、免 API、零额外托管）。
  命令行显式配置可指向镜像或本地目录。更新器会校验清单签名及其声明的文件哈希。
- **full_fallback（已删除）**：该字段曾是"小版本不重建全量包"的兜底，指向"最近一次带全量包的
  发布"。**它已随"统一发布形态"删除** —— 每版都发本平台全量包，字段的存在理由消失；而它的
  跨版本兜底会把应用**静默降级成旧版**却把版本号报成新版（`--to-versions` 还会把版本号写进
  `current.txt`），错的状态比没有自动路径更糟。缺本平台本版本键时客户端**明确报错并指路**
  （手动下载某个已发布的完整包；或 Standard + `omnicrawler components import`）。

- **平台能力声明 `auto_apply`**（清单顶层可选，缺省 true）：`false` 表示**本平台只提示、不落地**，
  请手动下载替换。判据与客户端的 `AUTO_APPLY_PLATFORMS` **取与** ⇒ 清单声明 `true` 也不能越权
  （避免发布侧一个笔误让客户端去尝试注定失败的落地）。
  **macOS 恒为 false**：主产物是 `.dmg`（`apply_archive()` 只认 zip，Release 里没有 zip/tar.gz）、
  `browsers/` 在 `.app` **之外**（以 `app_root` 为根的载荷覆盖不到它）、ad-hoc 签名会被改坏 ⇒
  自动更新在 macOS 上**做不到完整替换**。客户端会在 `options.manual_install` 为真时只给
  "下载哪个文件、多大"，不提供必然失败的动作。

- **信任根**：未显式配置时读内置 `configs/update_trust.pub.pem`（ed25519，指纹 `bf981f1d…`）。
  它**刻意与市场信任根 `d92fa9fb…` 是两把钥匙**：市场根授权“沙箱内的插件”，
  更新根授权“替换应用本体”，两者权威不同级、不可互替。内置文件缺失 ⇒ 回退空串 ⇒ 判“禁用”
  （fail-closed，**不存在跳过验签的降级路径**）。
- **更新源文档**：按**精度逐级回退**取——`<feed_url>/update-<平台>-<版本>.json` →
  `<feed_url>/update-<平台>.json` → `<feed_url>/update.json`，命中哪个报哪个
  （`feed_document` 字段）。为什么分文件名而不是在文档里分键：`payload.files` 是**扁平**的
  逐文件哈希，而三平台载荷（`.exe/.dll` vs ELF/`.so`）与不同 edition 的 `runtime/`、OCR
  载荷都不同 ⇒ 一份清单只可能描述一个 (平台, 版本)。后两层是兼容路径。
  字段：`version` / `published_at` / `notes` / `platform`（可选）/ `edition`（可选）/
  `auto_apply`（可选，缺省 true）/ `assets` / 可选的 `payload` / `signature`。
  - `platform` / `edition`：清单**自述**的平台与版本。客户端会**交叉校验**：声明了就必须与
    本机一致，否则**拒绝使用**（否则 Windows 客户端可能拿 Linux 的清单把 ELF/`.so` 覆盖进来，
    或把别的 edition 的清单套到本机安装上）。留空＝不校验（兼容只发一份粗粒度清单的老更新源）。
  - `assets.{<平台>-<版本>}`：整包资源 `{name, sha256, size}`（`name` 是**相对基址**的文件名）；全量用。
  - `payload.base_url`：载荷基址（留空＝feed 基址）。
  - `payload.files`：**逐文件清单** `{"<相对路径>": {sha256, size}}` ——
    客户端据此只下载与本机哈希不同的文件（“自动跳过一样的”全部依据）。
  - `payload.delta`：`{"<旧版本号>": {name, sha256, size}}` 变更包（相对该旧版变化的文件）。
  - `payload.deleted`：本版**已移除**的相对路径（逐文件差异必须显式声明删除，否则旧文件会残留）。
- ★ **fail-closed**：`trusted_public_key` 或 `feed_url` 任一为空 ⇒ 命令直接报“已禁用”（退出码 2），
  **不会**降级为“不校验”。签名规范化方式与升级包的 `upgrade.json` 逐字一致 ⇒ 两者共用同一信任根。
- 取回走与市场同一条**受控出站读**（认 `http.proxy`、DNS 逐地址尝试可回退 IPv4、重定向过策略与审计）。
- 命令见 `docs/INSTALLATION.md`「升级到新版本」；退出码 `0` 已最新 / `1` 有更新 / `2` 禁用 / `3` 失败。

## 依赖安装与镜像加速

运行前预检会检测两类缺失依赖：**原生依赖**（缺失即阻断，判 `error`）与**插件声明依赖**
（manifest 声明的依赖全集，本次可能用不到，判 `warning`）。两者都带 `action: install`，
GUI 会给出「下载并安装」入口——原生依赖阻断运行，插件依赖只提示、不阻断。

安装走统一的多源回退安装器（`services.dependency_installer`）：**官方源恒为首选**，
官方失败后才按健康分在镜像间顺序回退；每个源单次 `--index-url` 调用，绝不并行跨源混版。
超时按包体积自适应：先做一次 dry-run 取下载体积估算，重型包（paddle/torch/opencv 等）
用更高上限，超时归因到「大包」而非误判为「源不可用」。

镜像路由默认 **不启用**。`mirrors` 节缺失时引擎零开销直通官方源，绝不偷偷导流。
当**安装真实失败**、且失败归因里有**官方源的网络类失败**（连接超时/传输故障）、且当前
**尚未启用**镜像时，GUI 才**弹一次**提示询问是否启用国内镜像加速；用户点「启用并重试」
才写入下述预置组并**立即用镜像源重试**（官方仍在首位）。版本类失败（源可达但无该版本）
与约束冲突**不弹**此提示——换镜像救不了，提示只会误导。也可以从「设置 → 环境与依赖」
手动启用：

```yaml
mirrors:
  enabled: true
  groups:
    pypi.org:
      - host: pypi.org                          # 官方源，健康时恒定置顶
        weight: 3.0
      - host: mirrors.tuna.tsinghua.edu.cn      # 需已在 egress 白名单内
        weight: 2.0
      - host: mirrors.aliyun.com
        weight: 1.5
      - host: mirrors.cloud.tencent.com
        weight: 1.2
      - host: pypi.mirrors.ustc.edu.cn
        weight: 1.0
  probe_interval_seconds: 60
  probe_timeout_seconds: 5
  failure_threshold: 3
  success_threshold: 2
```

排障要点：**镜像上找不到指定版本不会摘流**（那是版本问题，不是源故障，摘健康源会误伤）；
官方源被连续失败摘流后仍作为**列表末尾兜底**保留，不会彻底消失。

## 环境变量与迁移

- `${NAME}` 与 `${NAME:-default}` 在加载配置时展开。
- `secret://name` 只解析完整字符串，不支持拼接。
- 2.x/3.x 配置会在内存中迁移并产生迁移说明；用 `omnicrawler migrate -c old.yaml -o migrated.yaml` 输出新文件，原配置保持不变。`--force` 只允许替换已有的独立输出文件；输出与原配置是同一文件（含指向它的链接）时会拒绝迁移。


### 本人迁移前的只读预检

先运行 `omnicrawler workspace preview --target "个人迁移.zip" --destination "新目录" --json`。只接受 `full` 或 `complete` 的完整工作区包；不需要原任务配置，不解压、不创建目标、日志目录或运行时缓存，不调用插件。预检在本机流式核对清单、成员摘要和包摘要，报告 `config_reference_issues` 中的外部或缺失引用数量，不显示旧路径、字段指针及配置值。`destination` 表示目标是否已占用，`minimum_stage_bytes` 是暂存包加展开内容的空间下限；`minimum_available` 不保证有写权限或有足够的额外空间。`unknown` 表示无法核实空间。

预检成功只表示已生成报告。完整迁移会保留原任务身份及凭据引用，**只适合本人恢复，不适合转发**。报告不验证来源签名、平台、依赖、库内引用或复跑资格，不授予权限。确认来源、可用空间和外部输入后，如需实际恢复，再单独运行 `omnicrawler workspace import --target "个人迁移.zip" --destination "新目录" --expected-sha256 <预检报告的 package_sha256>`。指定的摘要必须与暂存并实际导入的副本一致；不同则不创建目标工作区，需重新预检。如果不指定摘要，仍会重新校验当前包，但不能确认它就是先前预检的那份。

导入返回的 `purpose: personal_restore_only`、`signature: not_verified` 和 `rerun: not_verified` 仍适用。`review_required: false` 只表示没有记录到待复核的迁移项，且包记录了原工作区，不表示来源已认证或可以直接复跑。这些字段只出现在导入返回结果中，磁盘上的 `relocation.json` 格式不变。

创建 `full` 或 `complete` 包时，若发现工作区会话目录中的标准浏览器登录快照或其标准暂存残留，则拒绝生成包，不改原件或覆盖旧包。请用不含该登录状态的工作区副本打包，搬迁后在目标环境重新登录。普通输入、示例、历史导出和凭据引用仍按原有规则处理；这项检查不代表迁移包已经脱敏或可以分享。

对于显式启用 HTTP 会话持久化、且会话名在源配置中是可核对的固定值的任务，上述拒绝也适用于该任务确切的 HTTP 会话文件及其两个专用暂存文件（写入明文与替换前加密暂存）。不会凭扩展名判断普通文件或历史会话归属。

### 自动分析的下一页范围与实体去重

`source.follow_xpath` 可指定下一页链接的 XPath，如 `//li[@class='next']/a` 或 `//li[@class='next']/a/@href`。只采纳节点或链接自身的 href 属性；不把任意文本当链接。配置后网页链接发现只跟进匹配链接，附件下载沿用原有设置，页面预算、robots 与允许范围仍生效。

`extract.deduplicate_by: [链接地址]` 指定稳定实体字段。一次运行内只有实体标识和完整数据都相同的记录才合并；标识缺失时保留原请求记录，不按标题猜测实体。相同实体的不同内容仍保留。多值字段使用 `all: true`，例如全部标签可作为数组交付 Excel。

## updates：记录身份、噪声与覆盖范围

```yaml
updates:
  enabled: false           # 默认 false；启用改注释下的示例值为 true
  identity_fields: [sku]
  ignored_fields: [fetched_at, updated_at, crawl_time, timestamp, noise]
  coverage: snapshot       # snapshot（默认）或 observations
```

`identity_fields` 默认为空，沿用既有身份规则；显式字段组成稳定业务身份，任何字段缺失都报错，避免悄悄退回内容哈希。字段列表必须非空字符串且无重复。`ignored_fields` 缺省忽略 fetched_at、updated_at、crawl_time、timestamp（字段名不区分大小写）；显式 `[]` 表示所有字段参与比较。只在完整且可比运行后判断删除，分页中断或范围不完整不会据此批量删除。比较报告保存变化类型、变化字段及复核摘要；调整身份规则后应重新建立可比基线。

对更正公告、局部更新源或事件流这类不会每轮列出所有现行记录的数据源，可设 `updates.coverage: observations`。即使采集成功，本轮缺席的记录也只列为待核实，不确认为删除；从这种历史基线新看到的数据只列为首次观察，不当成已确认新增。两轮完整且可比时，双方都有证据的字段变化仍可确认；异常中断、交付失败或证据不全时保留候选变化，但比较报告不标已确认。此选项约束运行间比较和由该比较产生的删除通知，不把每轮导出的增量内容改成全量数据集。

订阅跨时区的截标、开标或其他时间变更时，可在 `updates.notifications.policy.semantic_fields` 某日期字段下设置 `{kind: deadline, require_explicit_offset: true}`。如果前后任一时间未提供明确偏移，则保留原值及 `offset_unverified`，不按提前或延后发送通知；只有两边都明确提供偏移才按同一时刻比较。默认为原有日期解释规则，不修改采集或输出的原始字段。

同一轮重复出现同一业务身份时，按跨轮相同的字段规则核对内容。例如，同一 SKU 的价格分别写成 JSON 数字 `100` 与 `100.0`，不会导致采集或历史对比失败；数字 `100` 与字符串 `"100"` 不相等，布尔值 `true` 也不等于数字 `1`。同一身份的业务字段确有差异时仍会报错。

模板诊断基线按模板和完整页面 URL 保存，列表与详情互不比较。改变 URL 查询参数会形成新基线；历史基线只有来自同一 URL 时才复用。

## 其余段（上面没展开的）

> ★ 2026-12-03：下面这些段此前**一个字都没写** —— 配置里能写、代码里也真在读，
> 但用户从文档里无从发现它存在。每条只列键与默认值，详细语义见各模块注释。

## ai

```yaml
ai:
  mode: disabled              # disabled / 显式开启后才会外发任何内容
  default_provider: ""
  providers: {}               # 每个提供商的 base_url / model / key_ref
  routing: {}
  fallback: [deterministic]
  privacy:                    # ★ fail-closed：未显式开启即拒发
    allow_page_text: false
    allow_pdf_content: false
    allow_screenshots: false
    allow_cookies: false
  budget:
    max_cost: 0.0
    max_tokens_per_request: 4096
    log_calls: true
    maximum_requests: 0       # 0 = 不限
    maximum_input_characters: 0
```

## audit

```yaml
audit:
  chain_enabled: true         # 审计事件哈希链
  strict_chain: false         # true = 链验失败时硬失败
  chain_path: logs/audit-chain.jsonl
```

## auth

```yaml
auth:
  provider: ""                # 登录提供商
  options: {}
```

## data_quality

```yaml
data_quality:
  entity_fields: []           # 实体标识字段
  entity_resolution:
    aliases: {}               # 别名→标准名
    csv: ""                   # 外部对照表
  near_duplicate_fields: []
  near_duplicate_hamming: 3   # 汉明距离阈值
  near_duplicate_max_records: 5000
```

## diagnostics

```yaml
diagnostics:
  retention_days: 30          # 诊断包保留天数
  max_files: 500
  max_bytes: 524288000        # 约 500 MB
```

## incremental

```yaml
incremental:
  skip_unchanged: true        # 内容未变则跳过
  archive_raw: true           # 保留原始响应
```

### 本地逐响应来源诊断（实验性）

默认关闭。仅在运行进程设置 `OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES=1` 才启用。适用可信本机工作区中的内置 `source.kind: file` 和显式 `source.local_files`；使用默认的本地对象目录、不得配置外部记录后端，并设 `incremental.skip_unchanged: false`、保留本次原件（`archive_raw: true`）。诊断只读验该工作区 `raw/` 中的宿主标准归档对象，不启动网络、插件、外部存储或通知，也不会把缺失、已变化或不可核对的归档当成证据。

成功解析、原件核验且主记录有稳定键时，可在现有 SQLite 留一份逐响应诊断链接。内置 JSON 的显式字段可关联解析位置（归一化后的字段值不一定与原件直接相等）；受支持的既有宿主批投影只表明宿主向生产者传递了哪份输入，不证明字段直接出自某个原件位置。链接与主结果去重独立，不代表授权、流游标、永久保管或发布完成。诊断读回会重新核验原件及主记录，已有链接不代表材料现在可用。

## quality

```yaml
quality:
  normalize:                  # 数据归一化分层
    enabled: true
    l1_enabled: true
    l2_enabled: true
    l3_enabled: false         # L3 默认关闭（会改写更多值）
    money_unit: 元
    date_format: iso
    strip_tracking: true
    types: {}
```

未显式声明清洗类型时，金额保留两种表示。例如采集到 “£51.77”：原有 price 仍为数值字符串 “51.77”，并在记录中附带 `price_raw = “£51.77”`。原样保留币种符号、书写精度和金额单位，不推断 ISO 币种、不进行换汇。若业务数据已有不同的 price_raw，不覆盖它，改用 `price_raw_2` 等名称；证据 `_normalization.price.source_display_field` 指向实际原文列。常规 JSONL、CSV、XLSX 与 SQLite 均可保留；主动限定输出列时请把原文列列入投影。已有旧记录不会被重写，新一次采集可能多报一次原文列的新增；之后符号变化本身也是有意义的记录差异。

明确需要数值而不要伴随列时，用 `quality.normalize.types: {price: money}`；只要显示值时，提取规则可声明 `type: text`。显式金额规则成功解析文本时，记录的 `evidence._money_source.<字段名>`（SQLite 和完整 JSONL）同时保留原文、数值字符串和 `currency_basis`。这是来源标记诊断，不改变既有 `_normalization` 转换证据或字段定位的判定。
裸金额为 `not_stated`；`$` 等非代码标记为 `marker_only`；原文明写一个三字母代码为 `literal_code`；多个标记为 `multiple_markers`（不判定它们一致）。
万/亿的倍数记为 `magnitude_marker`，只有倍数不表示有币种。标记只是对原文的解析，不推断币种、不做换汇；空值、未解析文本和原生数字/布尔值不添加此诊断。不增加业务字段或 CSV/XLSX 列。未声明 date 的两位年份（如 31/12/99）没有世纪依据，按原文交付；显式 date 延用既有年份转换约定。

所选字段值若是明确的 JSON null，默认交付为 null；路径缺失时不捏造字段。0、false 和空串仍为真实值。使用 `preserve_null: false` 可恢复省略空值的旧字段契约。依赖列结构稳定的旧任务升级前，应按样本核对新旧 JSONL 结构。CSV 的空单元格不能可靠区分 null、缺字段与空串。

`updates.identity_fields` 中的业务主键，以及精确命名为 `id`、`sku`、`identifier`、`uuid`、`doi`、`编号` 或 `货号` 的字段，默认保留字符串原样，不把 `1E3`、`+17` 或全角编号改写成另一个值。需要故意转换时可用本节的 `quality.normalize.types` 指定非文本类型；原始值仍在归一证据中可追查。变化只针对业务字段语义，不取消导出阶段的电子表格公式防护。

## regression

```yaml
regression:
  enabled: true               # 回归与页面结构基线
  max_fixtures: 50
```

## selection

`topic.strict_link_prefilter: true`（默认关闭）：只对 `source.kind: focused` 的普通页面链接，在入队前要求 URL 或锚文本实际命中 `crawl.focus_keywords` 中的非空字符串，忽略大小写。未提供有效关键词时不放行这类子页面。详情路径奖励、HTML 翻页标记、深度和随机排序不能代替主题命中。显式配置并实际生成的 Link 响应头续页沿用父请求原有条件；范围、robots 和记录过滤仍独立执行。

```yaml
selection:
  topic:                      # 主题相关性过滤
    enabled: false
    include_any: []
    include_all: []
    exclude: []
    match_on: [url, anchor, title, heading, text]
    keep_uncertain: true      # 不确定时保留（宁漏勿杀）
    filter_records: true
```

### 各段其余键

> 以下键**代码里在读取、配置里可写**，此前文档一个字都没有。只列键名与默认值。

**browser**

```yaml
browser:
  auto_generate_api_templates: true
  # 呈现层修正开关（2026-12-05 收敛）：
  #   off（默认）        = 不注入任何脚本
  #   low/medium/high   = 注入 stealth.min.js + navigator.webdriver 覆盖（三者等价）
  # 它只让无头浏览器呈现为正常有头浏览器，**不做指纹伪造**（无 Canvas/WebGL/Audio
  # 噪声、无 navigator.plugins 伪造、无时区/平台/语言覆盖、无行为模拟）。
  # UA 恒取 http.user_agent —— 诚实自报铁则不因这个开关放宽。
  stealth_level: off
  # 以下六个键此前**代码在读、文档一个字都没有**（2026-12-05 补）：
  # 缺它们时 validate_config 会把正式功能报成「未知字段」—— 随包示例
  # examples/configs/browser.yaml 自己就过不了 --strict。
  wait_until: networkidle        # page.goto 的等待条件；超时≠导航失败（降级用已加载 DOM）
  readiness: {}                  # 虚拟列表「数据就绪」判据（wait_for_data）
  collection: {}                 # 虚拟列表滚动采集；item_selector 必须等于 extract.item_selector
  viewport: null                 # {width,height}；缺省不设（用内核默认）
  launch_args: []                # 传给浏览器内核的启动参数
  persist_profile: false         # 是否复用 user_data_dir（按 canonical 域名+账户+环境分配）
  channel: ""                    # 指定浏览器渠道（如 chrome / msedge）
  executable_path: ""            # 指定内核可执行文件
  provider_id: ""                # 显式指定内核 provider（优先级：preferred_id > provider_id > kernel_family + engine）
```

**crawl**

```yaml
crawl:
  allow_write_patterns: []
  # max_requests: 500  # 主请求提交上限（正整数），省略时为 max(1, 本次生效的 max_pages × 5)
  wait_timeout_seconds: null（用默认等待策略）
  per_domain_concurrency: 0      # 单域并发上限；0 = 不设上限（按全局并发）
  drain_timeout_seconds: 30      # 收尾阶段等待在途任务的上限，超时退回 pending 不记失败
```

**download**

```yaml
download:
  output_dir: null（用工作区默认输出目录）
  verified_pdf_manifest: false
```

**extract**

```yaml
extract:
  embedded_json: null（自动兜底）
  enrich: null
  processor_options: null
  scene: null
  table_selector: table        # mode: table 时的表格选择器（2026-12-05 补；examples/configs/table.yaml 带它）
```

`mode: table` 的抽取结果会附带**结构保真度二值判据**（`evidence._quality.table_fidelity`），任一项不过即 `review_required`：

| 键 | 检查 | 判定规则 |
|---|---|---|
| `shape` | 行数/列数与源一致 | 本行展开列数 == 参照列数（有表头时是表头列数，无表头时是本表最宽行）；产出记录数 == 源数据行数；展开未触发列数上限截断 |
| `header` | 表头是否识别 | 存在表头行（首行含 `th` 或位于 `thead` 内）；表头只一行；表头名不为空、不重复 |
| `cells` | 单元格是否为空/跨列 | 本行无 `colspan>1` / `rowspan>1`；无空单元格；无被覆盖的列；span 属性是合法正整数 |
| `numeric` | 数值列是否可解析为数字 | 对每个「数值列」（该列非空值 ≥2 个且其中 ≥60% 可解析为数字），本行该列的非空值必须可解析 |

★ **边界（如实说明，不是能力承诺）**：复杂跨页/合并单元格表格**不保证结构正确**，会被标记为需人工复核。colspan/rowspan 只做列对齐展开、不做语义还原，被覆盖的列留空；多行表头只取第一行；`tfoot` 汇总行按数据行导出并标记；单元格内嵌套表格不拆解。`numeric` 判不出数值列时 `assessed` 为 `false` —— 那是「不适用」，不是「已验证通过」。`mode: auto` 不会路由到 TableProcessor，抽表格必须显式写 `mode: table`。

**http**

```yaml
http:
  keep_alive: false
  retry_after_cap_seconds: 60  # Retry-After 的上限（秒）；站点写 3600 时照抄会停摆一小时
  selenium_watchdog_seconds: 90  # Selenium 导航看门狗上限
  user_agent_profile: ""       # 传给 user_agent() 的档位名；空 = 默认档
```

**source**（2026-12-05 补：这些键此前代码在读、文档未列，validate 会报「未知字段」）

```yaml
source:
  input_file: null             # 单文件入口（kind: file）；files 是它的多文件形态
  execution_contract: null     # 插件型 source 的执行契约声明
  timeout_seconds: null        # 插件型 source 的单次调用超时
  max_output_bytes: null       # 插件型 source 的输出上限
  allow_empty: false           # 允许 source 返回空种子而不判失败
  open_timeout_seconds: null   # 打开型 source（websocket/sse）的建连超时
```

**updates**

```yaml
updates:
  use_conditional_requests: true  # 重访已完成 URL 时发 If-None-Match / If-Modified-Since
                                  # （examples/configs/dynamic_topic_pdf_monitor.yaml 带它）
```

**incremental**

```yaml
incremental:
  since_date: null（不设起始日期）
```

**plugins**

```yaml
plugins:
  allow_degraded_sandbox: false
  ast_allowed_patterns: []
  bundled_catalog_dir: market
  egress_policy: prompt
  in_process_allowlist: []
  network_daily_quota: {}
  revocation_check: true
  runtime_backend: auto
  sandbox_escape: false
  session_restart_on_error: false
  signature_policy: strict
  subprocess_max_concurrent: 4
  subprocess_memory_mb: 512
  subprocess_timeout_seconds: 30
  trust_public_key: ""
  trust_roots: []
  workspace_paths: []
```

`revocation_check` 控制运行预检用**本机已保存的签名目录缓存**回扫已装市场插件（吊销/墓碑）；不联网刷新目录，只报告已知撤销并把未知标注为未同步。`subprocess_timeout_seconds` 控制插件子进程的后续响应等待。经能力代理调用时，首次响应等待会取配置值和启动握手时限中的较大值（源码默认 30 秒），因此把配置调低不等于首调也会更快超时。另有独立的单条 stdout 消息大小上限（8 MiB）；「输出超过上限」不是「插件响应超时」。

**运行前的组件检查**

桌面「运行」使用与 `preflight` 相同的组件检查。显式选择的 OCR 组件未通过预检时，不能启动。插件通过 `requires_components` 声明的能力如未确认可用，预检列出缺口和本机核对依据；只有确认这次不依赖这些能力时，才选择「继续运行」。这不会跳过运行时的权限、签名或依赖校验。

「打开组件市场（可能联网）」只进入组件页，结束这次启动；不会自动安装、启用、授予权限或在安装后自行运行。处理后请重新点击「运行」做一次新检查。组件能力不是 Python 包名，不交给 pip 安装。

**resources**

```yaml
resources:
  profile: balanced
```

**session**

```yaml
session:
  bridge_to_http: true
```

**source**

```yaml
source:
  arguments: null
  categorizer: null
  seed_template_overrides: null
  spider_file: null
```

**tuning**

```yaml
tuning:
  adaptive_audit_limit: 200
  adaptive_cooldown_seconds: 10
  adaptive_window: 30
```

**updates**

```yaml
updates:
  detect_same_url_changes: true
  keep_versions: true
  notifications: {enabled: false, include_removed: false, webhook_url: "", webhook_token_ref: ""}
  revisit_completed: false
```



### HTTP 引擎与登录前置
配置了非空 `source.login` 时，选择 `http.engine: urllib`。`httpx_async` 不会执行此登录步骤，
所以配置校验和创建异步抓取器都会在发出请求前拒绝此组合。响应的 `source.auth_check`
判定属于另一阶段，不代替登录，也不依靠猜测登录 URL。

### PDF 工作台结果并入主记录（默认关闭）

`processors.pdf.main_records` 只对已开启的原生 PDF 工作台有效：

| 值 | 主记录 |
|---|---|
| `none`（默认） | 维持原先的工作台文件输出，不往主记录追加页面或字段。 |
| `pages` | 每个有文字且未报告 OCR 失败的原始页为 `pdf_page`，包含 1 起算的真实页码、文本、解析方法、OCR 状态。 |
| `documents` | 每个有值且未经人工拒绝的工作台记录为 `pdf_document`：保留字段、每个值的来源页（未知为 null）、工作台记录 ID、复核/校验状态；启用显式分组时附带组号和原始闭区间，不猜测分单。 |
| `pages_and_documents` | 两种记录并存，以 `record_type` 区分，不代表抽取了两倍单据。 |

例如在已有 PDF 任务中将 `processors.pdf.main_records` 设为 `pages_and_documents`。无需重新实现插件，也不让插件直接修改主数据库。宿主只读已验签工作台在本工作区内的数据库，只纳入当前运行已下载且 SHA-256 核验一致的 PDF。独立工作台输入目录、历史文档、旧 CSV 不会被当作当前数据。不可读/无文字页与 OCR 错误计入报告；缺少归属的字段不伪造页号，分组范围与字段页码矛盾的文档不写入。未配置分组的合订件仍可能只有一条单据，请对照页记录或人工复核。

配置并入主记录时，支持批次协议的工作台只处理本轮核验的附件及其来源，`pdf.result.input_selection` 为 `current_verified_batch`。旧版工作台仍扫描目录（`legacy_directory_scan`），但宿主不会把历史附件并入主记录。没有本轮核验的附件时不调用工作台处理历史文件。独立文档项目和未启用主记录的目录扫描不变。

`pdf.documents` 统计输入文件数，不是解析成功数。协商为 `current_verified_batch` 时只数本轮选入的不同文件路径；目录扫描仍按目录内的 PDF 文件计。来源清单（`pdf.source_manifest` 或 `pdf_delivery`）的 `documents`、`missing_files` 保留含历史的回执口径；`run_evidence` 只看指定轮次的来源回执总数、已核验数、缺失数和按 SHA-256 去重的已核验内容数，未指定轮次为 null。不同来源可指向同一内容。文件核验只证明字节一致，不代表已解析、已交付或站点覆盖完整；主记录的实际交付和缺口看 `pdf.main_records`。

`pdf.main_records` 出现在运行摘要及 PDF 检查点中，列出实际写入数与未完整交付原因。部分有效为 partial_success；完全没有可交付的 PDF 或其他记录而该步失败时，不覆盖上次交付。无本轮 PDF 时显示 `no_current_pdf`，不重新导入历史附件。单页/单字段文本超过 100 万字符、单文档超过 800 万累计字符或 1 万行时明确拒绝，不静默截断。

主记录经过显式配置的记录转换器，再由普通导出/校验和共享脱敏策略交付。主 SQLite 与工作台数据库、工作台 CSV/TXT 等旁路文件仍是原始材料，不是已脱敏的交付物。普通导出的本地来源用内容 URN 代替绝对路径；网络来源去除凭据、查询串与片段，可凭 SHA 与请求指纹在原始项目核验。重新导出主记录不回写工作台文件。

旧版目录扫描若在本轮未发现 PDF、未选中抽取项，却从旧库导出既有行，宿主会把该 PDF 阶段明确标成
`pdf.delivery_outcome.status: historical_only`（原因 `no_current_pdf_input`），不会将旧行计作本轮新 PDF 交付。
本轮已重新看到原件、仅因字节未变化而跳过抽取，不属于这种情况。工作台原物理输出和独立 PDF 专用命令不因此改变。

启用的 PDF 主记录与普通提取共用宿主的入库入口，并随主记录导出。即使已配置 PostgreSQL 或 OpenSearch，也默认不把 PDF 记录送往这些镜像。只有显式设置 `storage.records.include_pdf_projections: true` 时才会镜像；镜像可包含文档全文，不应当作共享导出的脱敏副本。PDF 使用自己的来源身份，不使用网页的业务主键，也不把结果算作网页模板命中。`compare-runs` 可比较宿主验收的页或单据；本轮缺页、OCR 失败或关闭投影均不能证明原记录已删除，最多标为 `possibly_removed`。PDF 解析、OCR 和字段抽取仍由工作台负责。
