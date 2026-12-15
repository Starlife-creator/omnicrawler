# 性能基准：可复现与公平对比

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行（历史状态见归档；功能验证以验收账本为准）

## 跨站更正字段对照

在已安装开发依赖的主程序仓库根目录运行下面的命令。对照工具 [tools/benchmarks/benchmark_reference_transfer.py](../tools/benchmarks/benchmark_reference_transfer.py) 读取[自动配对示例](DATA_DELIVERY.md)中的本地 JSON，运行时无需联网。

```bash
python -m tools.benchmarks.benchmark_reference_transfer --examples docs/examples/paper-reference.json --calibration docs/examples/transfer-calibration.json --holdout docs/examples/transfer-unpaired.json --manual docs/examples/transfer-manual.json --truth docs/examples/transfer-truth.json --rounds 51
```

每组使用相同的目标事件、精确配对和核对逻辑。工具先预热，再轮换执行顺序，最后才打开答案。输入摘要及每条预测均保留在输出中。

| 组别 | 如何确定目标字段 | 计时范围 |
| --- | --- | --- |
| manual | 预先填写目标站的[字段和类别映射](examples/transfer-manual.json) | 读取内存中的映射、配对和核对 |
| copied | 直接沿用论文样例学到的前件列名和原有的 section、published、kind | 检查列是否存在，可用时配对和核对 |
| inferred | 用目标标注集推断字段和类别 | 内存中推断、配对和核对 |

[答案](examples/transfer-truth.json)中 holdout_sha256 是待核文件的字节摘要。original_slots 按 updates 顺序给出原件行号，从 1 开始，0 表示本批中没有可采纳的直接更正关系。示例只有第一条后件应指向第三行原件。如果换行或文件内容变化导致摘要不匹配，应复核材料和行序后再准备答案。不要从程序预测生成答案。

预测中的 null 表示无法判断。选错原件同时计入误配和漏配。precision 和 recall 分别按实际提出和应提出的链接计算，分母为零时返回 null。coverage 是给出明确判断的比例，correct_fraction 以全部后件为分母，拒答不得分。示例中手工映射和自动推断都应输出 `[3, 0, null, null]`，缺失原件或范围的两行保持未知。复制组因缺少源站列而全部拒答。

median_ns 是整批内存处理的中位纳秒数。不要把缺列时提前退出的短耗时解释成更高的有效吞吐。计时不含采集、文件读取、清洗、人工配置或标注。人工耗时未测时 human_setup_seconds 为 null。对照结果只适用于本次输入，无法据此推算陌生站首次交付时间。

## 这份文档解决什么

`优化方案.md` §一 要求「用公开、可复现、可比较的任务结果证明各项优势」，§1.2 对「采集能力」
进一步升级为「**具备可复现的任务基准与公平对比能力**」。

这不是形容词，而是三条可被检验的约束：

| 约束 | 含义 | 落地方式 |
|---|---|---|
| 档位真正生效 | 不同档位必须跑**不同的负载** | `apply_profile()` 把档位写入派生配置 |
| 结果自带复现信息 | 他人能重建这次运行 | 源/生效配置指纹 + 档位参数 + 环境 + **输入快照** |
| 只有可用运行才成为基线 | 退化检测不能被零吞吐基线废掉 | `BenchmarkResult.usable` |
| **只有可比的两条记录才下退化结论** | 跨档位/跨环境/输入已变时，吞吐差异不说明我们的代码变慢 | `comparability()` 四维判定（W6.6） |

## 基线记录里有什么（W6.6）

每条记录都带下列四维；**缺任一维、或任一维不同 ⇒ 判为不可比**，此时 `compare_benchmark`
**不下退化结论**（`regression` 恒为 `False`），只给出 `incomparable_reasons` 供人判断：

| 维度 | 字段 | 为什么 |
|---|---|---|
| **场景** | `profile` + `profile_settings` | 档位定义负载；同一档位的参数被改过也不再同场景 |
| **输入快照** | `input_sha256` | 取该次运行**实际落库**的 `url` + `content_sha256` 逐行哈希。同一份配置两次运行可能面对**不同的页面内容**（站点更新、A/B、登录态），字节数相同并不代表输入相同 |
| **有效配置** | `effective_config_sha256` | 施加档位后真正执行的那份配置 |
| **依赖环境** | `environment` | 包版本 / Python / 平台 / 解释器；键值集合，**与元组顺序无关** |

**旧记录**（没有这些字段）一律判为不可比 —— 方案明确要求如此：拿无法描述的记录当基线，
得出的"退化"结论没有意义。CLI 会打印：

```
⚠ 与历史基线不可比，不下退化结论：输入快照缺失（旧记录或采集失败）
```

## 怎么跑

```bash
omnicrawler benchmark -c configs/full_pipeline.yaml --profile all
```

| 参数 | 说明 |
|---|---|
| `--profile` | `low` / `standard` / `high` / `all`（默认 `all`） |
| `--output` | 基准历史 JSON 路径（默认 `bench_history.json`） |
| `--history` | 从已有历史读取基线（默认同 `--output`） |
| `--regression-threshold` | 吞吐量退化告警阈值（默认 `0.1` 即 10%） |

## 三个档位

| 档位 | 并发 | 请求间隔 | 超时 | 页数上限 |
|---|---|---|---|---|
| `low` | 1 | 2.0s | 30s | 10 |
| `standard` | 3 | 1.0s | 25s | 50 |
| `high` | 8 | 0.3s | 20s | 200 |

**档位定义负载，因此它覆盖被跑分配置自身的** `crawl.concurrency`、`crawl.max_pages`、
`http.delay_seconds`、`http.timeout_seconds`。

为什么是「覆盖」而不是「取较小值」：若让配置获胜，同一配置在不同档位下会跑出不可比的负载，
「档位」就只是一个标签。反过来，只要档位固定、源配置相同，任何人都能重建同一次运行。

派生配置写入 `<配置所在目录>/.benchmark/profile-<档位>.yaml`。**刻意使用固定路径**——
复现一次基准时，实际执行的是哪份配置应当可以被直接打开查看，而不是藏在随机临时目录里。

### 复现一次运行

持有结果中的 `config_sha256`、`profile_settings` 与 `environment`，即可：
用同版本的包、同一份源配置、同名档位重跑。`apply_profile()` 是确定性的，
所以派生配置的 `effective_config_sha256` 应当一致。

## 结果里有什么

| 字段 | 含义 |
|---|---|
| `profile` | 档位名 |
| `pages` | 本次落库的响应数（吞吐量的分子） |
| `duration_seconds` | 墙钟耗时 |
| `pages_per_second` / `seconds_per_thousand_pages` | 派生吞吐指标 |
| `peak_memory_bytes` | 峰值内存（见「已知限制」） |
| `bytes_transferred` | **落库响应字节数**（非网络传输量） |
| `errors` | 该次运行的错误计数（口径见「已知限制」） |
| `ok` | 流水线是否以 `succeeded` 结束 |
| `status` | 流水线终态（`succeeded` / `failed` / `cancelled`） |
| `config_sha256` | 源配置指纹 |
| `effective_config_sha256` | 施加档位后实际执行的那份配置的指纹 |
| `profile_settings` | 本次所用档位参数（用于确定性重建） |
| `environment` | 包版本 / Python / 实现 / 平台 / 解释器路径 |

## 判据：`ok` 与 `usable` 是两件事

| 判据 | 含义 |
|---|---|
| `ok` | 流水线是否以成功状态结束——**只陈述运行结局** |
| `usable` | `ok ∧ pages > 0`——**能否作为一次基准测量** |

只有 `usable` 为真的运行才会被 `BenchmarkHistory.baseline()` 选为基线。

原因：吞吐量是「页 / 秒」。一页都没取到时这个比值无从谈起；若这种运行入库并成为基线，
之后任何真实运行都会显得「比基线更好」，**该档位的退化检测就此静默失效**。

## 如何比较两次结果

```bash
# 首次运行建立基线
omnicrawler benchmark -c config.yaml --profile standard

# 改动后再次运行，自动与该档位基线比较
omnicrawler benchmark -c config.yaml --profile standard
```

比较使用 `compare_benchmark()`：以档位最早的一次**可用**运行作为基线，吞吐量下降超过阈值
（默认 10%）即标记退化。跨档位比较无意义——档位不同，负载就不同。

## 已知限制

如实列出，避免把「看起来有值」当作「测到了」：

1. **峰值内存是采样值**：当前独立线程采样主进程与递归子进程 RSS（默认 250ms），记录采样完整性；不是逐次分配的精确峰值。早期事件回调/主进程口径只作为历史数据，不与当前口径计算降幅。
2. **`ok` 只接受两种终态**：`succeeded` 与 `partial_success`（有交付但存在错误记录——
   吞吐量仍是一次有效测量）。`failed` / `cancelled` 不予采信。
   > 2026-09-11 之前，流水线在「全部抓取失败」时也报告 `succeeded`，属**异常伪装成功**；
   > 该缺陷已在同日的可靠性批中修正，流水线现在按「是否交付」给出 `failed` / `partial_success`。
   > 详见 `docs/OPERATIONS.md` 的「终态语义」。
3. **`bytes_transferred` 的口径是落库字节**：从状态库聚合 `responses.size_bytes`，
   不含被丢弃的响应、压缩前体积与响应头。
4. **本模块测的是流水线吞吐，不是抽取质量**：数据完整性 / 准确性的测量在
   **任务质量基准**里（见「任务质量基准」一节），两者口径不同、互不替代。

## 任务质量基准：完整、准确、有来源证据

吞吐回答「跑得多快」，质量回答「采到的数据对不对」。两者都是 §1.2 采集能力的要求
（「稳定获得完整、准确、有来源证据的数据；并具备可复现的任务基准与公平对比能力」）。

```bash
python tools/benchmarks/benchmark_quality.py                  # 跑全部内置任务（离线）
python tools/benchmarks/benchmark_quality.py --json report.json
```

| 口径 | 含义 |
|---|---|
| **完整性** | 期望的记录有多少条真被采到 |
| **准确性** | 期望字段值有多少个与真值逐字相符 |
| **来源证据** | 采到的记录里有多少条指向任务真值声明的页面；未声明路径的任务才退化为非空检查 |
| **字段自报完整度** | 流水线自己在 `evidence._quality.completeness` 里报的完整度均值，并检查是否与实际字段存在性矛盾 |
| **额外/重复交付** | 真值之外的记录数，以及其中身份已存在的重复记录数；精确结构化任务必须均为 0 |

后两项共同防止“看起来有数据”被误判为正确：来源字符串非空但指错页面、完整记录之外
夹带错采、同一记录重复交付、自报完整却实际缺字段，都会使任务失败。

**为什么结果可比**：任务页面、抽取规则与期望结果都是
`omnicrawler.services.quality_benchmark` 里的常量，配置由代码确定性生成，
全程走本地 HTTP 服务——同一版本必然跑出同一任务。结果随带配置指纹与环境信息。

**怎么扩展**：在 `TASKS` 里加一个 `BenchmarkTask` 即可（页面结构、字段数、页数都可不同）。
注意**种子页必须含匹配块**：否则模板会在第一次抓取时被判「关键字段成功率下降」而失效，
整轮抽取退化为通用抽取——实测会得到 0 条记录。

## PDF 质量基准：要么对，要么进复核

上面测的是**结构化抽取**（数据对不对）。PDF 侧的**模糊抽取与 OCR** 是另一种现实：
版面、页码、置信度都会影响结果，判据因此不同，且**与上面不混分**（数据集、口径、
门槛各自独立）。

```bash
python tools/benchmarks/benchmark_pdf_quality.py                 # 跑全部内置用例（离线）
python tools/benchmarks/benchmark_pdf_quality.py --case digital-text-layer --json report.json
python tools/benchmarks/benchmark_pdf_quality.py --tesseract /usr/bin/tesseract
```

门槛（`PdfQualityScore.ok`）＝**要么对，要么进复核**：归一后字段逐字相符、每个字段
都带页码与原文证据、置信度低于阈值的必须 `needs_review`、不得有“错值被自动放行”。
页码是证据的一部分，所以多页形态还会检查字段**取自真值页**。

样本由程序自造（`reportlab` 渲染数字版、`PIL` 渲染图片版），**零第三方内容、不依赖外部网络**，
因此「同一版本 → 同一用例 → 可比结果」。内置 5 个形态：数字版 / 图片版 / 多页 / 表格 / 低质扫描。

**环境不可达时跳过并如实登记**：图片版需要中文字体与 tesseract。缺任一项时该用例
被**跳过**（不计入通过、原因写进表格与 JSON），而不是假装通过。退出码区分四种结局：

| 退出码 | 含义 |
|---|---|
| 0 | 全部选中用例跑完且达门槛 |
| 1 | 有用例跑完但未达门槛 |
| 2 | `--case` 没匹配到任何用例（选中 0 个判红） |
| 3 | 选中用例一个都没跑起来（环境全缺，空集合同样判红） |

**怎么扩展**：在 `omnicrawler.services.pdf_quality_benchmark` 的 `PDF_CASES` 里加一个
`PdfBenchmarkCase` 即可；门槛按**形态**单独设定（低质扫描的置信天花板天然低，
拿它去和别的形态平均等于把两种现实混成一个指标）。

## 三臂对照：自适应引擎到底有没有用

前节测的是「跑起来对不对」。这一节测另一个问题：**那几百行自适应引擎有没有用。**
`CAPABILITY_MATURITY.md` 里「隔离插件、影子修复、自适应执行」标为 `Preview`，
而 Preview 至今没被升级为证据 —— 缺的不是测试，是一个对照实验。

```bash
python tools/benchmarks/benchmark_adaptive_arms.py                  # 跑全部语料（真实站点，需外网）
python tools/benchmarks/benchmark_adaptive_arms.py --rounds 5 --json arms.json
python tools/benchmarks/benchmark_adaptive_arms.py --refresh        # 强制重抓页面（默认复用缓存）
```

| 臂 | 能力 | 实现方式 |
|---|---|---|
| **A** | L0 检测 + L1 幂等规范化 | 管线默认路径，不启用任何基因补提 |
| **B** | A + 基因池 fitness 择优 | 启用 `extract.scene`，基因池在**已有基因里**择优 |
| **C** | B + LLM 提新选择器 | 基因枯竭时由 LLM 开拓，经本地验证后作为**新基因**灌进同一路径 |

**三臂只差在 scene 库内容**（A 空库 / B 播种语料基因 / C 再加 LLM 提议），其余完全
相同：同一份页面字节、同一份抽取配置、同一个真实 `Pipeline`、同一套打分。所以
A→B 的差就是「基因池择优」的边际贡献，B→C 的差就是「LLM 开拓」的边际贡献。
C 臂的 LLM 提议**不改活跃配置**而是变成新基因 —— 这正是基因池模块自述的分工：
「基因池在候选集内导航，LLM 在候选集枯竭时开拓」。

每个 (臂, 任务) 用**独立 workspace**（独立 `scene.sqlite3`）：若共用，B 臂累积的
hits/misses 会污染 C 臂的适应度起点，三臂就不再是同一起点的对照。

| 退出码 | 含义 |
|---|---|
| 0 | 跑完且**观察到臂间差异**（实验有结论） |
| 1 | 跑完但三臂完全一致（**无结论** —— 语料缺区分力 / 基因没生效，判红） |
| 2 | `--task` 没匹配到任何任务（选中 0 个判红） |
| 3 | 一个任务都没跑起来（抓取或环境全败，空集合同样判红） |

「三臂一致 ⇒ 判红」是刻意设计：按"没报错"判绿会让空实验被当成正结果，这是基准工具
最危险的失败模式。同理，**未配 LLM 时 C 臂必然等于 B 臂**（`AdaptiveExtractor`
fail-closed），工具会显式写明，不把「没差别」包装成「LLM 无用」。

### 语料（`benchmarks/adaptive_arms.yaml`）

这里的**页面来自真实站点**，所以语料是**数据**而不是代码常量。三条设计约束都是实测
踩出来的：

1. **必须是页面级单值槽位，不能是列表项。** 基因补提是页面级的：它把整页命中值写进
   **第一条**缺该槽位的记录，多节点命中按模块承诺返回 list。实测 20 条商品列表配
   `p.price_color` 基因 ⇒ 20 个价格被塞进第一条记录，其余 19 条仍为空 —— 列表任务
   测不到基因池。
2. **每槽必须给多个候选基因，且必须跑多轮。** 单候选测的是"有没有基因"，测不到
   "择优"；fitness 存在 `scene.sqlite3` 里**跨轮累积**、按 `fitness DESC` 排序，
   单轮运行时所有基因 fitness 都是 0、排序退化为任意 ⇒ 默认 `--rounds 3`。
   （轮次之间只保留基因库：管线的抓取状态是增量的，留着会让第 2 轮起产出 0 条记录。）
3. **选择器必须限定容器。** 裸 `p.price_color` 在相关推荐少的页面命中 1 个（看着正常），
   在相关推荐多的页面命中 5 个 ⇒ 补提返回 list、值不再是标量、与真值比不上。

真值由**独立于被测代码**的 stdlib `html.parser` 最小解析器从页面快照生成，因此真值不
依赖 omnicrawler 的抽取实现 —— 否则"抽对了"这件事会被自己的实现定义。**人的判断**
落在"选哪些字段、选哪些页面、真值是否可信"上。价格真值写的是**归一之后**的形态
（实测 `£51.77` → `51.77`）。

### 一次实测（2026-09-27，5 个商品详情页，`--rounds 3`）

| 任务类型 | A | B | C | 基因 hit/miss |
|---|---|---|---|---|
| 含可用候选（3 个） | 0.333 | **1.000** | 1.000 | 2 hit / 0 miss |
| 候选全失效（2 个） | 0.333 | 0.333 | 0.333 | 0 hit / 2 miss |

读法：基因池在**候选存活**时把准确率从 0.333 抬到 1.000（+0.667）；在**候选全死**时
贡献恰好为 0，并把 2 次落空如实记进适应度。C 臂与 B 臂相同是因为本机未配
`OMNICRAWL_AI_*`，**不是"LLM 无用"**。复现：`--refresh` 重抓后需复核语料真值
（`availability` 文本含库存数，会随站点改库存而失效）。

## 相关

- 微基准（模板发现、HTML 抽取耗时）：`tools/benchmarks/benchmark_core.py`
- 转换专项基准：`tools/benchmarks/benchmark_convertx.py`
- 任务质量基准：`tools/benchmarks/benchmark_quality.py`（离线，跑内置任务并打分）
- PDF 质量基准：`tools/benchmarks/benchmark_pdf_quality.py`（离线，跑内置 PDF 形态并打分）
- 三臂对照实验：`tools/benchmarks/benchmark_adaptive_arms.py`（真实站点，量化自适应引擎的边际贡献）
- 端到端公平性回归：`tests/integration/test_benchmark_fairness.py`
- 单元测试：`tests/unit/utils/test_benchmarking.py`

## 进程树与启动测量（2026-10-04）

新基准每 250ms 独立采样主进程与递归子进程的 RSS 总和，记录 memory_scope=process_tree_rss_v1、memory_samples 和 memory_complete。RSS 包含共享页重复计数，不等同于独占物理内存；短于采样间隔的峰值可能遗漏。缺 psutil 或访问被拒明确标为不完整，不能当作零内存；旧主进程口径与新口径不能计算内存变化。任务成功、失败均停止并回收采样线程。

fresh_process_start_seconds 为新 CLI 进程执行 --version 的时间，超时/失败为 null，没有清空操作系统缓存，不宣称磁盘冷启动。time_to_first_record_seconds 为首个非空落库提取事件的时间，不等同于人工复核合格记录，未产出为 null。fetches/browser_fetches/browser_escalations 绑定实际抓取事件，升级原因仍以现有原因码为准。没有新测量前不宣称性能提升。

汇总结果同样保留内存口径和完整性；含不完整样本或混合口径时峰值为 null，不能用零值代替未知。

## 2026-10-04 本机实测

固定本地 HTTP 真值、相同配置档位、固定与自适应各三次新 Python 进程交错运行，每次交付相同 32 条正确记录。吞吐中位数分别约 30.33 / 30.30 页每秒，采样进程树 RSS 中位数约 51.87 / 51.81 MiB；无证据证明吞吐或内存改善。CLI `--version` 新进程启动约 1.41 秒，不是清空 OS 缓存后的冷启动。

相同输入 PNG 的直接 Tesseract 与独立组件各一次实测约 3.70 / 4.87 秒、202.82 / 205.95 MiB 进程树 RSS；均识别正确，没有总体 OCR 减重/提速结论。依赖目录的字节归因不等于压缩应用包体积。输入、配置摘要、逐次值、复现脚本与完整性字段保存在工作区 `user-test-runs/comprehensive-optimization-20261004`，详见 [本轮记录](COMPREHENSIVE_OPTIMIZATION_2026-10-04.md)。


### 有效记录指标

新增 `output_metrics` 从当前运行最终落库的 `_quality` 证据汇总记录、已评估、无需复核、需复核、未评估、字段错误、重复和异常记录数。
“valid”仅表示满足本次声明的字段契约且无需复核，不表示已与公网来源真值逐条核对。重复、异常和字段错误计数可以重叠，不能相加当总数。
`valid_records_per_second` 仅在全部产出都有质量评估且耗时可用时给数值；旧记录、缺失证据或未评估输出显示未知。
`time_to_first_valid_record_seconds` 从实际完成提取和质量评估的生命周期回调测量；原 `time_to_first_record_seconds` 继续表示首个原始产出。
页吞吐与有效记录吞吐分别比较。有效记录退化结论要求同输入、配置、档位和环境以及已测量的正数基线，不能用抓到空页面证明交付提速。
