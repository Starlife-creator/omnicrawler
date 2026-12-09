# 两轮审计逐项对账与二期后续

> 适用版本：1.3.1 + 当前源码 · 配置协议：v5 · 维护状态：现行

原始审计基线：主仓 `6a7b897c`、市场 `fd2e96d`。本次从主仓 `108df264`、市场 `1d1484e` 复核。每行对应原报告的一项；同型问题不重复计数。

“回归核实”指相关场景有本次实证或回归，不代表所有平台、外部服务均可用。“已更新”“已有回归”指找到当前实现、签名目录、样本或测试，还不能替代目标环境验收。常规工作只优化源码、验证功能；本表不是发布清单。

## 第一轮

| 编号 | 审计发现 | 当前状态 | 可追查证据 |
| --- | --- | --- | --- |
| R1-01 | DuckDB 混合数字会静默舍入大整数 | 回归核实 | `tests/unit/pipeline/test_audited_delivery_batch.py`：DuckDB 精度预检拒绝危险混型批次，旧交付保留。 |
| R1-02 | 零结果重跑覆盖上一批非空二进制交付 | 回归核实 | 同交付测试：连续零结果也保留上一批有效二进制文件。 |
| R1-03 | 一个格式失败会留下新旧混批 | 回归核实 | 同交付测试：后续格式发布失败时回滚其他格式并保留报告。 |
| R1-04 | 单条复核 Markdown 导出无法识别正式 JSONL 的业务字段 | 回归核实 | 同交付测试：用正式记录的 `data` 而非空顶层字段输出单条 Markdown。 本轮用真实 SQLite→JSONL 回读卡片、列表、表格三种样式。 |
| R1-05 | 附证据的批量 Markdown 切断后续表格行 | 回归核实 | 同交付测试：附证据的表格各行仍连续。 MarkdownIt 按 GFM 规则解析核对正文行和证据归属。 |
| R1-06 | 更新失败后清理可能删掉唯一旧副本 | 回归核实 | `tests/unit/services/test_workspace_updater_recovery_samples.py`：失败恢复时保护唯一旧副本，也不覆盖外部编辑。 本轮用真实 Windows 打开句柄复验：有锁时保住旧件，关闭句柄后恢复并核对字节。 |
| R1-07 | 并发暂停可能撤销已确认的停止 | 回归核实 | `tests/unit/pipeline/test_run_lifecycle_samples.py` 与 `tests/gui/test_run_control_feedback.py`：停止不被迟到的暂停改写。 |
| R1-08 | 停止等待超时不是实际退出上限 | 回归核实 | 同运行测试：阻塞读取超过等待预算时，不丢锁也不提交迟到记录。 |
| R1-09 | 续跑成功后旧运行仍被恢复中心推荐 | 回归核实 | 同运行测试：已成功的恢复不再推荐已被接续的旧运行。 |
| R1-10 | 无效页数预算先写出假的运行及待办 | 回归核实 | 同运行测试：非法预算不创建运行或待办。 |
| R1-11 | 桌面导出配置 ZIP 会打包旧内容并提示成功 | 回归核实 | `tests/gui/test_audited_document_and_sample_rows.py`：正确同步当前 YAML，无效内容拒绝导出。 |
| R1-12 | 选中行导出会裁掉原始业务字段空白 | 回归核实 | 同桌面测试：选中导出往返保留原始空白；`8fbb8d30` 又补了行详情和复制 JSON。 |
| R1-13 | 不同任务的外部编辑复用一个临时文件 | 回归核实 | 同桌面测试：外部编辑只跟踪当前文档和本次草稿。 |
| R1-14 | YAML 差异审查漏掉同数量字段的变动 | 回归核实 | 同桌面测试：字段数量相同也能显示选择器及变动前值。 |
| R1-15 | 并发初始化同名任务可双报成功并覆盖 | 回归核实 | `test_concurrent_init_winner_is_not_overwritten`：并行初始化不覆盖已初始化项目。 本轮补验 Windows 两独立 Python 进程竞争，恰好一胜一拒，YAML 回读为胜者。 |
| R1-16 | 16 个正式插件的说明仍自称未签候选 | 核对正式文案 | 市场 `fac7f01`；当前正式 38 款说明均未发现原审计所列四种未签候选措辞。 |
| R1-17 | 日期归一把 UTC 静默写成 +08:00 | 回归核实 | `date-normalizer` 1.0.2 与已测候选入口字节一致；`validation/plugins/test_round3_market_plugins.py` 核对 UTC、偏移及无效配置。 |
| R1-18 | JSON 校验插件把 true 当数字 1，并放过拼错类型 | 回归核实 | `json-schema-lite` 1.0.2 与已测入口一致；同回归覆盖布尔与数字、未知类型。 |
| R1-19 | 微数据把不可见模板里的示例商品也交付 | 回归核实 | `microdata-to-records` 1.0.2 与已测入口一致；同回归覆盖惰性模板不提取。 |
| R1-20 | 文本切片重叠再度切进代码围栏 | 回归核实 | `text-chunk` 1.0.2 与已测入口一致；同回归覆盖重叠不能拆开 fenced code。 |
| R1-21 | 多源同名组件在缺作者指纹时被当成同一镜像 | 回归核实 | 主仓 `tests/unit/tools/test_component_market_selection.py`；未知作者或配方不同时保留独立来源。 |
| R1-22 | 安装确认把所有平台的下载总量当成本机体积 | 本轮补齐 | 组件详情、悬停与确认中分别显示本机声明量（未扣缓存）和全平台声明量，未知不伪装为零；`tests/unit/tools/test_component_market_selection.py`。 |
| R1-23 | RapidOCR 的 Windows ARM64 宣称与配方不符 | 修正声明 | 市场 `ocr-rapidocr` 1.0.4；按签名配方区分平台及架构，不计为 Windows ARM64 OCR 实机通过。 |
| R1-24 | 组件运行性批检遇一次超时会丢掉后续证据 | 回归核实 | 市场 `tools/tests/test_component_audit_contracts.py`：安装或运行超时按阶段落报告，之后的组件继续验收，最终不误报全绿。 |
| R1-25 | 同一个安装来源重复告警数十次 | 本轮补齐 | 安装来源按域合并并显示每个来源的构件数，仍逐构件核验；同组件回归覆盖两个坏 SHA 各报其文件。 |
| R1-26 | GitLab Projects 和 Europe PMC 默认少交后续分页的数据 | 回归核实／版本边界 | GitLab 与 Europe PMC 本机回环分别复验 1/4/6/10 页、预算 10 提前结束于第 3 页；请求数及 SQLite/JSONL/CSV 的 ID 一致。GitLab 用已核对分页配置等同的兼容 1.1.1；Europe PMC 1.1.1 为当前版。 |
| R1-27 | DataCite 说能交付创作者，但实际未输出 | 回归核实 | DataCite 1.1.1 真实回环 101 条，交付有序 `creators` 数组与 `affiliation`。 |
| R1-28 | 市场固定样本无法验收模板承诺的合法空结果 | 回归核实 | Shopify 2.0.1 签名声明含已确认空集；宿主只认可签名声明和成功处理的确证空集，错误响应不算通过。 Shopify 2.0.1 正式包要求 ≥1.3.2；当前结果是源码与临时签名夹具验证，不是 1.3.1 安装该版本。 |
| R1-29 | 模板详情不告知必要插件，签上也不等于开箱能运行 | 回归核实 | 市场用已签模板依赖投影网页：Open-Meteo 依赖 hourly-weather-rows ≥1.0.1，GTFS Stops 依赖 csv-to-records ≥1.0.2；不自动启用。 |
| R1-30 | 试用入口没有区分有官方固定样本和无法离线试用 | 回归核实 | 当前市场 40 个模板有样本：36 项内置类型、4 项专项；旧报告 18/22 是补齐前口径。不能把专项当标准预览。 源码宿主 1.3.1 复验中，当前签名版本 31 个通用预览通过、4 个走专项、5 个按版本门槛拒绝。 |

## 第二轮

| 编号 | 审计发现 | 当前状态 | 可追查证据 |
| --- | --- | --- | --- |
| R2-01 | 大小写不同的链接被错误合并 | 回归核实 | 主仓 `2daf8a0b`；`tests/integration/test_source_and_quality_contracts.py::test_discovery_and_extraction_resolve_same_case_sensitive_base`：路径及查询值的大小写分别保留，只去完全重复。 |
| R2-02 | HTML 文档基址在链接发现和字段提取中都被忽略 | 回归核实 | 同一回归以固定 HTML 核对发现接口和字段提取均使用文档基址；证据 URL 仍指原始页面。 |
| R2-03 | 合法分页 Link 响应头被误判为没有下一页 | 回归核实 | 同文件 `test_quoted_http_link_labels_do_not_split_or_create_relations` 核对带引号、逗号及多关系头；另跑 `tests/unit/sources/test_link_header_pagination.py`。 |
| R2-04 | 基础环境的 HTML 后备解析器会打乱混排文字 | 回归核实 | 同基址回归分别启用现有解析库和后备解析器，核对混排文字与实体顺序。 |
| R2-05 | 等值数字主键会被确认成一删一增 | 本轮补修／历史回归 | 默认 `id` 的 42/42.0 等值合并，数字与文本保持不同；`tests/integration/test_inferred_numeric_identity.py` 核对升级前后比较、通知回执与源/任务/类型隔离。旧证据不充分时不凭 ID 字面值继承确认。 对外继续显示旧数字 ID（例如 `item\|id:2`）；同字面文本 ID 单独标记。 |
| R2-06 | 显式主键匹配的复核结果丢来源 | 回归核实 | `tests/integration/test_source_and_quality_contracts.py::test_partial_baseline_marks_first_seen_not_added_but_preserves_positive_evidence` 核对 `before/after/source_url`。 |
| R2-07 | 工作区备份不保留 POSIX 普通执行位 | Windows 归档与 Linux 落盘均复验通过 | `tests/unit/services/test_workspace_updater_recovery_samples.py`：仅保留普通 POSIX 执行位，不写特殊权限位。 Windows 复验 ZIP 权限位，Linux x86_64 实跑配置包以外的 full/complete 工作区导出和导入：0750 权限位保留，恢复的脚本可直接启动。 |
| R2-08 | 合法且明列的 `.lock` 输入被从备份移除 | 回归核实 | 同工作区测试：声明为输入的 `.lock` 往返保留；真正的运行锁仍排除。 |
| R2-09 | 通知阈值会不一致地抑制同样的一角钱变动 | 回归核实 | `test_exact_decimal_thresholds` 核对等值十进制变化和阈值。 |
| R2-10 | 近重复报告没说明只在单页内比对 | 回归核实 | `test_two_singleton_batches_never_mean_global_dedup`：不把单页近似重复解释为全局去重。 |
| R2-11 | 不完整基线会把首次看到的记录误报为确认新增 | 回归核实 | `test_partial_baseline_marks_first_seen_not_added_but_preserves_positive_evidence`：不完整旧基线不得把首次观察确认成真新增。 |
| R2-12 | DataCite、OpenAlex 和 OpenAQ 只交第一页但报成功 | 回归核实／有范围限制 | `validation/templates/test_round2_acceptance.py`：DataCite 两页 101 条；OpenAlex 核对 1.1.3 分页配置后以与 1.3.1 兼容的 1.1.2 回环跑两页 101 条；均回读 SQLite、JSONL、CSV。OpenAQ 1.1.1 是显式 1–100 页窗口，默认首 1 页、显式 2–4 页实测三页，三产物逐行核对，不宣称自动抓尽。 |
| R2-13 | Wikipedia/MediaWiki 会把 API 错误当空结果，后者还确认删除旧记录 | 本轮补齐 | 仅显式 `site_mediawiki` 且有 API `error` 对象或 `errors` 数组时，先拒绝后解析集合；合法空集照常确证。`tests/integration/test_mediawiki_error_collection.py` 验证两款模板所在路径的回环增量，不把错误确认成删除；通用 JSON 和 warnings 不受影响。 |
| R2-14 | World Bank 的显式 null 和缺失字段被合并 | 回归核实 | 市场 `fac7f01` 补 World Bank 显式 null 反例；主仓 `eb4eeda8` 默认区分，并在 SQLite、JSONL 上回读。 1.1.1 正式 World Bank 包要求 ≥1.3.2；在 1.3.1 的处理器验证不等同于安装最新市场包。 |
| R2-15 | Wikidata 模板接收 ASK 但悄悄交零条 | 回归核实 | 市场 Wikidata 1.1.1 文案限定 SELECT；ASK 布尔响应明确拒绝，不是零行成功，也不是发请求前识别 ASK。 |
| R2-16 | Twitter 搜索可能把记录链接错归给引用帖 | 回归核实 | `validation/templates/test_round2_acceptance.py`：Twitter 搜索及个人页在引用帖存在时仍归属原卡片。 |
| R2-17 | 知乎计数仅出现在属性时被漏掉 | 回归核实 | 同模板回归核对知乎属性计数及真实零值。 |
| R2-18 | 五个社交模板标作支持分页，实际只取当前页 | 调整说明已核对 | 五款社交模板只取当前页，`max_pages: 1`，不再宣称自动翻页。 |

## CI 建议

| 编号 | 审计发现 | 当前状态 | 可追查证据 |
| --- | --- | --- | --- |
| CI-1 | Pages 重跑与上一次尝试共用默认产物名 | 配置与回归核实 | `tools/tests/test_component_audit_contracts.py`：上传与部署按同一尝试编号；未人为重放生产失败。 |
| CI-2 | 浏览器测试的启动探针偶发超时会终止市场整条校验 | 本轮修复／本机回归核实 | 市场 `tools/tests/test_discovery_reflow.py` 发现 Windows 的系统 Edge；Qt 后备改为独立进程，原生崩溃不会中止套件。真实 Edge 布局回归通过；没有浏览器不能冒充已实跑。 市场修复 `f28b2e4`。 |

## 二期对照与后续数据保真

| 项目 | 当前结论 | 证据 |
| --- | --- | --- |
| 编号误转数值 | 显式业务主键及常见精确命名的标识字段默认保留原值；对自定义列不猜语义 | 主仓 `eb4eeda8`，`tests/integration/test_identifier_normalization.py`；这是字段保真，与上表 R2-05 的身份相等规则是两层。 |
| XLSX 无公式缓存 | 报告单元格位置和不完整状态；严格模式不覆盖旧交付，不计算公式 | 主仓 `eb4eeda8`，`tests/unit/services/test_xlsx_formula_cache.py`。 |
| JSON null / 缺字段 | JSON 抽取所选字段默认区分；CSV 不保证区分 | 主仓 `eb4eeda8`，`tests/unit/extraction/test_json_null_defaults.py`。 |
| 金额、日期、登录和等待 | 原显示金额与数值列并存、两位年份不猜世纪；不支持的登录配置提前拒绝；浏览器等待任一可见，交互仍要求唯一 | [二期跟进与使用示例](BENCHMARK_PHASE2_FOLLOWUP.md)；不把金额符号猜成 ISO 币种。 |
| 自动正文与 Markdown | 页面 Markdown 已有保守选区；业务记录正文组件仍可选，和选择器冲突时预检拒绝；本轮又修复 Markdown 表格将分行数字拼接的问题 | `87b929e4`、`108df264`；`tests/integration/test_automatic_page_markdown.py` 确认分行数字不拼接，内联编号仍连续；全局自动正文不是本次结论。 |
| PDF 文档级记录 | `pages` 可交付逐页文字；`documents` 用工作台字段规则。零匹配有诊断且不覆盖上次成功文件 | `8fbb8d30`，`tests/integration/pdf/test_native_pdf_main_records.py`。 |
| 详情页排序 | 可选路径提示在同样 60 页合成样本从 6 个不同 SKU 增到 58 个；不改变权限、总预算或默认行为 | `87b929e4`，`tests/integration/test_priority_detail_paths.py`；未设置硬配额。 |
| 浏览器耗时 | 100 页回环 Chromium，两组各三次，产物相同；13.40 秒和 12.96 秒仅是本机样本中位数 | [基准口径及原用法](BENCHMARK_PHASE2_FOLLOWUP.md#chromium-复验口径)；不声称实际业务提速。 |
| 可选 Feed | 独立失败与补导可看回执，历史不改；Windows 严格 worker 的真实签名 Feed 曾受当前环境阻塞 | `108df264`，`tests/integration/test_delivery_partial_export.py` 实走 CLI 和合成导出器；不当作正式 Feed 真机通过。 |


## 分批收尾证据

收尾台账以原审计 48 项与两条 CI 建议为审计编号，以目录项目和对标场景为独立验收维度。市场 114 个条目不是 114 个缺陷；安装、严格注册、独立运行、业务组合、产物回读各有不同的结果。证据优先引用对应提交或签名包，不以旧包通过代替新包。

| 批次 | 验收范围 | 进入与退出条件 |
| --- | --- | --- |
| 0 | 原件映射、当前市场基线、执行环境 | 沿用 R1/R2/CI 旧编号。锁定主/市场提交、目录序列和包摘要；记录官方、测试签名、替身三种证据。运行环境未满足时明确记录，不误判为项目故障或通过。 |
| 1 | 保真、交付与恢复 | 编号、金额、公式缓存、显式空值、真实观察、恢复/停止、预算与档案分别对照；检查失败前后的真实输出字节。 |
| 2 | 插件合同、零结果及模板入口 | 元数据、Hook、导出操作、PDF 路径都经当前包验收；空结果、可选交付失败、版本不兼容必须能分别识别。 |
| 3 | 统一记录汇流 | 验证插件明确选择、来源证据、原子提交、重试或取消、导出一致；旧直写与 PDF 默认不改，重依赖仍在插件侧。 |
| 4 | 市场签名目录和关键组合 | 每条记录版本和平台；补关键浏览器、OCR、模板及实际消费者。 |
| 5 | 对标与性能 | 同输入、预算和冷热口径；产物一致才比性能。建议、观察和已证实修复分别记。 |
| 6 | 最终双仓复验 | 关键原失败样本在最终基线重跑，独立复核；所有应支持路径都需要足够证据，环境阻断不能计入结案。 |

本轮起点主仓为 [ada59dc6](https://github.com/Starlife-creator/omnicrawler/commit/ada59dc69251b2931f64d4d0d718609a4459b919)，市场为 [c86f4cd](https://github.com/Starlife-creator/OmniCrawler-market/commit/c86f4cded1cfe46f90567bb19116d03bd548c299)／序列 1791080433。市场基线有 38 插件、36 组件、40 模板，按已签目录中各自 ID 对账；其中 7 项对当前宿主最低版本尚不满足，拒绝安装不代表它们的兼容宿主功能已经验收。源文件与公开包仍分别核对。

正式签名入口的可运行性可用 `python -m tools.qa.strict_market_probe --market-dir <local-market>` 先证实。输入应为本地签名目录与公钥；必须证明实际选择子进程及业务产物回读，退出码 0 是通过，2 是当前系统拦住严格 worker，1 是其他失败。输出应记录目录序列、条目摘要、Python 和实际系统。Windows x86_64 在此基线可验签并注册 date-normalizer 1.0.2，但系统探针可用并未兑现严格启动；此平台分支仍记环境阻塞。禁网 Debian x86_64、Landlock ABI 6 已有正式签名 CSV 从实际任务入口到主库和导出的证据。两种结果各自适用，不互相转记。

每个验收条目保留原问题、指定入口和平台、运行/产物、修复提交、复核状态。源码与功能闭环独立于发行物；这不是打包、签名或发布的检查清单。

### 旧实跑附录补登记

历史两仓优化交接包的 69 条内含校验和、114 项实跑原始证据包的 109 条内含校验和均核对一致。这只确认历史证据未损坏，不确认当前签名版本也通过。组件目录行不代替以下业务断言：

- 表格组件：合并行列使用明确的空位及覆盖列，核对字段说明与真实表格产物。
- 时间和本地化：humanize 的中文输出，isodate 对无锚点年周期的明确处理与有锚点闰年对照。
- 算法与文本：DeepDiff 最大深度的真实能力，SimHash 和 MinHash 的声明区分；无法恢复的乱码不能被静默解释成确定文本。
- Feed 解析：收件 RSS、Atom、JSON Feed 和时间区输入独立于 feed-builder 导出，分别回读。
- 完整性成本：分开计量命令入口与组件执行重复的哈希读取；在保持每条必要完整性检查的前提下决定是否优化，不用旧读取次数推断真实提速。

原先已确认的证据边界仍有效：R2-07 的历史 Windows 结果仅证明归档元数据，Linux 原生落盘结果另见该行；R2-12 的 OpenAlex 使用兼容旧版，R2-14 当前 World Bank 包受宿主版本门槛限制，CI-1 没有人为重放线上失败。


### 数据保真与恢复补验

- 金额：带币种标识且采用正确空格千分位的价格可输出展示文本和数值，不再受调用方 Decimal 默认精度影响。有效的大数、前导零编号和空值走本地文件入口回读；表格容器的数值精度仍以各自格式的承诺为准。
- 归档：配置快照先写入临时位置，归档关档完成才替换成品。模拟写成员或关档失败，原配置快照的字节保持不变。Linux 原生复验同时补了 SQLite 的权限：源 0600、归档及恢复均为 0600；只读回已提交行，不能将未提交事务或更宽权限带入交付。
- 真实市场验证不借用 Windows 结果。禁网 Debian、Landlock ABI 6 中，正式签名 date-normalizer 1.0.2 严格执行并回读；feed-builder 1.0.2 在附加输出首次失败时保护主交付，删掉原输入后单项重导成功，主 CSV、JSONL 和原运行摘要字节不变。Windows 的严格 worker 分支仍须单独验收。


### 签名市场、插件合同与模板入口

- 当前 40 个签名模板含 npm 与 PyPI 都走整包验签。源码 1.3.1 下，35 个经过 CLI 安装、发现、渲染和结果回读；5 个要求 1.3.2 的现版模板验证正确拒绝且无安装目录。涉及 OpenAQ 的配置使用本地合成凭据验证，只写引用而不写明文；这不是外部 API 联通证据。
- CLI JSON 单独展示模板已声明的必要插件与最低版本，缺少声明不等同于无依赖，既不检查本机是否启用该插件，也不自动启用。天气和公交站点模板各有当前签名样本。
- 原五个 Hook 的旧目录确有不声明事件的问题。当前 json-schema-lite、retry-budget 已是处理器；tideprint-gate 和 validate-items 已明确订阅所需事件。academic-paper-downloader 的当前包在源码 1.3.1 被版本门槛正确拒绝，不把它当作实际任务通过。
- PDF 工作台从另一启动目录读取任务项目下显式相对插件路径，使用正式签名而非旧的环境变量路径。变更允许域名时，不再以未覆盖页面确认删除；旧版未保存范围合同的观察记录只可作为保守参考。
- CSV 未闭合引号、同键布尔与数字冲突、XML 直接文字与尾文三类业务缺陷已补未签源码候选与离线正反回归。市场签名目录未替换；现行包、测试签名和候选源码的结果不能混用。

- 两个现行签名导出器 csv-io 1.1.2、export-jsonl 1.2.0 在禁网 Linux 严格 worker 下均经正式导出操作读取 105 条（跨分页），回读记录与摘要一致。field-alias 1.1.2 同一隔离环境实际执行，保留规范值及原证据，并独立附记冲突。


### 主记录汇流 v1 试点

保持默认接收和旧插件能力，新增本地文件任务显式选择的 v1 批次。验收分两层：样本由临时测试身份签名，在禁网、非特权、Landlock ABI 6 的实际子进程中交付；不是有正式市场插件已经启用新协议。相同批次原样重放不重复、不同来源的相同字节不合并、改值和缩短的重放不覆写，并实测部分失败不覆盖旧导出、修复后完整重跑成功。

试点拒绝只续跑或只重试失败输入；提交时同时核对完整输入选择和已验收来源。历史普通任务可以按 ID 重导；未封存批次不能通过删配置改写旧交付。另增加显式文章预设，选中后同一次真实本地任务交付正文记录和可阅读的 Markdown，已有任务不改变。
