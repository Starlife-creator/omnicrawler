# 公开公告变更跟踪（离线示例）

用同一个公开公告订阅源追踪新增和修订，保留公告的新旧内容、发布时间和生效日期。增量结果默认只写本地，不发送通知；公告暂时从订阅源消失不等于撤回。

## 五轮离线验收

在 OmniCrawler 仓库根目录运行。使用项目已有环境，无须下载依赖、启动服务器或提供凭据：

```powershell
$env:PYTHONPATH = (Resolve-Path .\src).Path
$env:PYTHONDONTWRITEBYTECODE = '1'
$result = Join-Path $env:TEMP ('omni-announcements-' + [guid]::NewGuid())
& .\.venv\Scripts\python.exe .\examples\announcement_changes\offline_acceptance.py $result
```

Linux/macOS 可运行：

```bash
result="$(mktemp -d)/announcement-evidence"
PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 .venv/bin/python examples/announcement_changes/offline_acceptance.py "$result"
```

| 轮次 | 观察 / 保留 | 应有结果 |
| --- | --- | --- |
| 01 基线 | 3 / 3 | 建立初始状态，不将三条基线记录当作新增提醒 |
| 02 新增和修订 | 4 / 4 | 新增回收日公告；办公时间公告收工时间 17:00 → 18:00、生效日期 1 月 12 日 → 1 月 13 日 |
| 03 仅时间戳改变 | 4 / 4 | 保留新的 Atom 时间戳，不产生内容变更 |
| 04 覆盖暂不完整 | 3 / 4 | 订阅源暂缺图书馆公告；保留最后一条已知记录，不推定删除 |
| 05 恢复 | 4 / 4 | 图书馆公告恢复可见，不重复报新增 |

每轮目录包含原始 `feed.atom`、公告详情 HTML 以及 `observed.json`。报告包含本轮记录、保留记录、原生变更的 `before` / `after`（含公告 URL 和日期），以及发送队列计数。共用的 `state.sqlite3` 按轮次关闭并重开，验证结果不是内存中的临时状态。

## 配方：先发现链接，再比对公告详情

1. `task.yaml` 用原生 `source.kind: feed` 发现公告详情链接。当前 RSS/Atom 入口输出链接和可用日期（`CrawlRequest.meta["sitemap_lastmod"]`），不是完整公告记录；不能配置成直接比对 Atom ID 或摘要。
2. 用原生 HTML 字段规则提取详情页的永久链接、标题、正文、发布时间和生效日期，以永久链接作为稳定键。示例把订阅源日期复制到 `feed_timestamp` 供查证，并在 `updates.ignored_fields` 里排除它。原生 `StateStore.track_semantic_changes` 在相同任务和比对范围内记录新增、修订和新旧证据；缺席记录不提交为删除。

示例只从本地生成的文件构造响应，保留真实源发现、字段提取和变化检测；`.invalid` 地址只作标识，不会发送请求。适配真实来源时需先确认站点采集权限、robots、稳定永久链接和详情页字段。若生效日期只存在于正文，应按实际格式调整提取规则，不要用更新时间冒充生效日期。不要将分页缺项、失败请求或部分覆盖作为撤回证据。`task.yaml` 是配方，不是已经配置好的线上监控；定时、真实数据源和通知送达不在本示例的验收范围内。
