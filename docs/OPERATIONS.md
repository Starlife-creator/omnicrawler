# 生产运行、恢复与质量验收

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行（历史状态见归档；功能验证以验收账本为准）

## 上线顺序

1. `omnicrawler validate -c <config>`：配置契约。
2. `omnicrawler doctor -c <config>`：依赖、磁盘、浏览器和安全设置。
3. `omnicrawler run -c <config> --max-pages 20`：小样本试跑。
4. 核对 robots/条款、范围、字段证据、附件和质量统计。
5. 逐步提高页数和并发，不在首次运行直接放大。

首次运行前可用 `omnicrawler preflight -c <config>` 检查 `project.workspace`。即使任务配置放在另一块盘上，磁盘余量也以工作区为准：已有工作区就查该目录，尚未创建就查最近的现有上级目录。路径中有普通文件占位或目录权限检查失败时，`doctor` 与 `preflight` 都返回非零；请修改配置指向可写目录，不要删除原文件。这项路径检查不创建工作区或测试文件，也不能保证稍后实际写入一定成功。无法取得剩余空间时，`doctor` 的 `disk_free_gb` 为 `null`，`preflight` 给出提醒，不把未知当作空间充足。

建议生产配置：

```yaml
incremental: {archive_raw: true, skip_unchanged: true}
resources:
  minimum_free_disk_bytes: 2147483648
  maximum_runtime_seconds: 21600
  maximum_workspace_bytes: 53687091200
storage:
  records: {backends: [], fail_open: true}
```

## 恢复与重处理

```powershell
# 中断、断电或 worker 异常后恢复 frontier
omnicrawler resume -c configs/project.yaml

# 把失败且可重试的 URL 重新投入任务
omnicrawler run -c configs/project.yaml --retry-failed

# 字段规则或 transformer 改变后，不访问网络重做派生阶段
omnicrawler reprocess -c configs/project.yaml --run-id <run_id>

# 从单个 YAML 备份恢复当前任务的配置（不回滚数据库）
omnicrawler recovery rollback-config -c configs/project.yaml --backup backups/project.yaml --apply
```

`rollback-config` 按目标配置的位置和备份中声明的项目根校验相对引用，不要求把 PDF 子项目等依赖复制到备份目录。校验失败会保留当前配置；成功时，返回的 `previous_config` 指向覆盖前的原件，可作为下一次恢复的 `--backup`。

`reprocess` 在删除派生结果前验证每个既有记录都有位于工作区内的原始归档；缺失、软链接或越界路径会拒绝执行。开始和结束均写入 `audit_events`。

PDF 子项目支持阶段重置：

> 需要先安装插件 `pdf-workbench`（插件市场）；`pdfx` 独立命令已随迁移移除。

```powershell
omnicrawler pdf --config work/project/pdf/project.yaml reset parse
omnicrawler pdf --config work/project/pdf/project.yaml reset ocr
omnicrawler pdf --config work/project/pdf/project.yaml reset extract
```

## 状态和诊断

```powershell
omnicrawler status -c configs/project.yaml
omnicrawler serve -c configs/project.yaml --host 127.0.0.1 --port 8765
```

- `state.sqlite3`：runs、frontier、responses、records、quality、errors、audit。
- `diagnostics/<run_id>/`：脱敏失败上下文。
- `output/pipeline_summary.json`：任务状态、计数、插件、导出与存储警告。
- `output/metrics.json`、`metrics.prom`：指标快照与 Prometheus 文本。

### 终态语义：异常不得伪装成功

一轮任务的终态只有四种，由 `omnicrawler/core/run_state.py` 统一定义：

| 终态 | 含义 | 产生条件 |
|---|---|---|
| `succeeded` | 正常完成 | 没有错误记录 |
| `partial_success` | 完成但有错误记录（别名 `completed_with_errors`） | 有页面交付，同时 `errors` 非空 |
| `failed` | 什么都没交付 | 有请求被尝试，但一页都没成功 |
| `cancelled` | 被取消 | 暂停/停止或收到中断 |

判定发生在爬取阶段结束、导出阶段之前，依据是流水线**自己写入的 `errors` 记录**
（与 GUI 文案「任务部分成功(存在错误记录)」同源）。三条容易踩错的边界：

- **逐请求失败是隔离处理的**——一个坏 URL 不该毁掉整轮；但隔离之后必须聚合到终态，
  否则「全部抓取失败」也会报成 `succeeded`，即**异常伪装成功**。
- **空 frontier 不是失败**：增量重跑时无事可做（没有任何请求被尝试），终态仍是 `succeeded`。
  判据区分「没做事」与「做事全失败」，两者不可混为一谈。
- **`failed` 且 `errors` 为空时会补写一条阶段级错误**（例如失败发生在请求发出之前），
  避免出现「任务失败但查不到为什么」。

终态直接决定 CLI 退出码：`failed` / `cancelled` 一律为 1；严格模式（`--strict`）下
只有 `succeeded` 且有效记录 > 0 才是 0，因此 `partial_success` 在严格模式下也计为 1。

### 取消与中断：两条容易只做一半的性质

- **取消真实有效**：请求停止后运行**真的会停**，而不是「标记一下继续跑完」。
  判定依据是停止时仍有未完成记录、且已完成的少于总量；同时在途请求会被收尾
  （不留下 `in_progress` 孤儿），未轮到的请求保持 `pending`——**工作不会被丢掉**。
  关闭时执行器按 `cancel_futures` 处理：**已提交但尚未开始**的请求不再执行，
  避免「关闭之后进程还在抓取、甚至在终态落库之后又写状态」。
- **中断可恢复**：Ctrl-C 属于取消，运行会被记为 `cancelled` 并写下停止请求；
  `resume` 之后每一条记录都会到达 `done`。收尾阶段若再次收到中断，终态仍会落库
  （否则运行会永远停在 `running`——一个会误导运维的状态）；此时未能收尾的在途请求
  会留在 `in_progress`，由下次运行的 `prepare_cycle` 退回 `pending`，同样不会丢。

取消本身是**正常终态**，不表示任务白做：恢复中心会把仍待处理的任务识别为「可继续」
（`recovery` 的 `continue` 动作），而不是把用户引向别的操作。

`recovery continue` 只准备已空闲工作区的断点，不解除暂停、撤销停止或启动采集。
若任务或登录窗口仍占用工作区，命令会拒绝且不改队列。要继续**尚未退出的暂停任务**，
使用 `omnicrawler control resume -c <配置>`；要从中断或取消后继续，等待原任务退出，
再运行 `omnicrawler resume -c <配置>`。

### 定位一次失败

1. `runs.status` 与 `output/pipeline_summary.json`：本轮终态与错误计数；
2. `frontier.status`：哪些 URL 落到 `failed`（重试次数耗尽）或 `blocked`（策略拦截），
   各自带 `last_error`；
3. `errors` 表：每次失败的 `run_id` / `url` / `stage` / `error_type` / `message`；
4. `diagnostics/<run_id>/`：脱敏后的失败上下文。

恢复：`omnicrawler run -c <配置> --retry-failed` 会把 `frontier` 中 `failed` 的记录
重新投入 `pending`，且**不重置已完成的工作**。
核心指标包括请求数/错误数/时延、浏览器升级、frontier pending、记录数、字段完整率/校验通过率、磁盘余量、PDF 文档和 OCR/处理计数。标签限制为主机、阶段、引擎和错误类别，避免 URL 级高基数。

## 资源保护

ResourceGuard 在普通本机任务开始前检查资源。抓取中每次检查先核运行时长，再按 `resources.check_interval_seconds` 采样剩余磁盘和工作区大小。
`maximum_workspace_bytes` 为 0 时不统计目录；启用时按普通文件逻辑字节求和，不跟随符号链接或目录联接，达到上限即停。
在正常抓取结束、开始 PDF 或导出前，启用工作区上限的任务会再检查一次三项限制。它不是磁盘预留，不能保证两次采样间或后续处理、写文件时绝不超出。
普通本机文件任务仅用内置 CSV/JSONL 交付时，启用上限会在自有交付锁内、首次替换前再检查一次。
计算包含此时工作区内的逻辑字节和已写的暂存产物；未通过时不发布、保留原交付，从 status 查看本轮状态。
这是发布准入检查，不是磁盘预留，也不保证序列化暂存或其他写入时不超上限。

普通本机抓取阶段触及上述限制会以 `failed` 收尾、保留已提交数据和原交付文件；本轮摘要显示 `not_published` 和 `resource_limit`。
释放资源后，可续跑剩余请求。续跑只交付该轮的记录，直接重跑也可能因跨轮去重得到空结果。
要取回已存记录，请先备份原文件，再明确按失败轮的 `run_id` 导出。这可能替换现有文件，不会自动补齐未采集内容，也不会把失败轮改成成功。
试跑、流式和强制插件批次不适用该收尾约定。
响应、解压、网络捕获、robots 和 PDF 均另有局部大小边界。

## 调度

```powershell
omnicrawler schedule add -c configs/project.yaml --name hourly --every-seconds 3600
omnicrawler schedule list
omnicrawler schedule run-due --limit 10
```

GUI 专业模式可添加、启用和停用相同任务。SQLite 调度库用租约防止多个触发进程重复领取；Windows 任务计划程序或 cron 只需周期执行 `run-due`。

`run-due --limit N` 最多领取 N 个到期任务，默认 10 个。`--limit 0` 返回空结果，不领取任务，也不改变任务状态和到期时间。负数不是“不限量”，会在领取前作为参数错误拒绝（退出码 2）。

`schedule list` 中的 `claimed` 表示已领取、尚未准许运行；`running` 表示已经准许运行。
在启动前的最后一次检查中，若任务已停用，`run-due` 返回 `skipped_disabled`：不启动、不推迟到期时间，重新启用后可由下次触发领取。停用已准许运行的任务不会中断当前这一轮。

## 外部存储

- 对象后端 `s3`/`mirror` 同步保留本地副本，确保桌面预览和 PDF 能继续工作。
- PostgreSQL/OpenSearch 是结果镜像；默认 `fail_open: true` 时失败进入 `storage_warnings`，不会破坏本地恢复。
- 严格交付任务可设置 `fail_open: false`，但必须预先演练外部服务中断。

## 人工复核

1. 打开 `review_queue.csv` 或 `extraction_results.xlsx`。
2. 核对原始值、清洗值、来源 URL、选择器/路径、页码和置信度。
3. 修改复核决定与修正值。
4. PDF 流程使用 `pdf-extract ... apply-review` 回写，然后重新导出。

人工修改写审计信息，Excel/CSV 输出会防止公式注入。

## 日志与事件流

**当前版本（1.2.5）实际行为**：

- 日志目录：便携/源码布局可移植数据根下 `logs/`；文件日志为单文件 `logs/omnicrawler.log`，5 MB × 3 份轮转；默认级别 INFO，格式由 `--log-level` 与 `--log-format text|json` 控制。
- 文本与 JSON 两路输出都会对 URL 内嵌凭据做脱敏；`json` 格式记录 `run_id / request_id / task_id / stage / url / site` 等上下文字段（存在时）。
- 长时间运行后旧运行记录会被轮转覆盖；多任务并发写同一文件时事件顺序以时间戳为准。

**规划口径（C-#25，配置草案 `configs/logging.example.yaml`，初始化接线待对接）**：

- 按运行分文件：`logs/omnicrawler-<run-id>-<timestamp>.log`，配合 `retention_days` 自动清理旧运行日志，事故复盘证据链不再被轮转覆盖。
- 结构化事件流：`logs/events-<run-id>.jsonl` 每行一条 JSON，覆盖启动、任务开始、任务结束、投递、错误五类关键事件，供事后检索与指标回放。
- 配置键与默认值以 `configs/logging.example.yaml` 为准；日志初始化代码位于归属外模块（`core/logging_utils.py`），本轮仅落地配置草案与本文档口径，接线需求由集成步骤协调。

## 保留与清理

先预览，再显式执行：

```powershell
omnicrawler cleanup -c configs/project.yaml
omnicrawler cleanup -c configs/project.yaml --apply
```

在确认重处理窗口结束前不要删除 raw；交付文件、审计库和 SBOM 应按组织保留政策独立备份。

## 记录全文检索

已采集内容不必导出就能检索 —— `omnicrawler search` 走 SQLite 内置 FTS5
（倒排索引 + BM25 排序 + `snippet()` 高亮），**零新依赖**；GUI「结果与复核」页
右上角有同样的检索框（回车执行，后台线程，不阻塞界面）。默认关闭。在任务配置中设置
`storage.records_fts_enabled: true`，运行采集任务或执行一次 `search` 建好索引后，
即可使用 GUI 检索。关闭配置后再次运行任务会停止更新索引；重新启用时会从现有记录重建。

```powershell
omnicrawler search -c configs/project.yaml --text "价格表"
omnicrawler search -c configs/project.yaml --text "关键词" --run-id <run_id> --limit 20
```

运维需要知道的三件事：

- **索引是自动维护的**：`records` 表上挂三条触发器（插入 / 删除 / 更新），
  写入记录时同步倒排索引。索引**不复制正文**（外部内容表），只存 trigram，
  所以体积增长来自索引本身（实测 1 万条记录 +9.4 MB）。
- **写入变慢是已知代价**：触发器同步有开销。实测插入 1 万条记录，
  开启 FTS 后 1.22 s、关闭 0.12 s（约 10 倍，绝对增量 0.11 ms/条）；
  10 万条时 25.8 s / 1.3 s（约 20 倍）。相对网络抓取耗时可忽略，
  但**批量导入历史数据**时要把它算进去。
- **检索词至少 3 个字符**：trigram 分词器对更短的查询命中不到任何东西，
  检索层会**显式拒绝并说明原因**（退出码 2），不会静默返回空结果。

索引与主表的一致性由 `tests/unit/state/test_record_fts_consistency.py` 守卫
（插入 / 更新 / 删除 / `INSERT OR REPLACE` 后检索结果必须同步）。
若怀疑索引漂移，可在状态库上执行 `INSERT INTO records_fts(records_fts)
VALUES('rebuild')` 整体重建。

## 发布验收

- 全量测试、coverage、ruff、mypy、compileall 全绿。
- `templates validate --include-legacy` 通过。
- GUI offscreen 与 Chromium 动态页面测试通过。
- wheel 可安装，模板资源在 wheel 内。
- SBOM 生成且 JSON 可解析。
- Docker 构建在可用环境通过。
- 小样本真实站点运行需由数据所有者确认条款和字段结果。
