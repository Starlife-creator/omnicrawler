# OmniCrawler 生产部署指南

> 适用版本：1.3.1 · 配置协议：v5 · 维护状态：现行

## 推荐拓扑

单机优先使用 Python 3.13、独立虚拟环境、SQLite WAL 和本地 raw 副本。数据量或吞吐超出单机能力时，可启用 Redis frontier、Scrapy worker、S3、PostgreSQL 或 OpenSearch。仍需保留本地恢复状态。

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip
.\.venv\Scripts\python.exe -m pip install -e ".[html,pdf,async-http,browser,gui,security,storage]"
$env:PLAYWRIGHT_BROWSERS_PATH=(Join-Path (Get-Location) '.playwright-browsers')
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe -m omnicrawler doctor -c configs/project.yaml
.\.venv\Scripts\python.exe -m omnicrawler --log-format json run -c configs/project.yaml --max-pages 20
```

## 凭据

```yaml
source:
  headers:
    Authorization: secret://api_authorization
```

用 `OMNICRAW_SECRET_API_AUTHORIZATION` 或系统 keyring 提供值。CI、日志、诊断包、模板和交付压缩包不得含生产凭据。Cookie 默认不持久化；确需续跑时设置具名 session 并限制工作目录权限。

## 数据层

- `state.sqlite3` 和本地 raw 需要可靠磁盘与备份。
- S3 镜像启用后仍保留本地副本。
- PostgreSQL/OpenSearch 设置 `fail_open: true` 可避免镜像故障破坏采集；严格一致性交付才使用 false。
- 用 retention 策略和 `cleanup` 控制空间，执行前始终预览。

## 容量与故障

- 为磁盘保留至少 2 GiB 或任务估算量的 10%。
- 先用并发 1–4；遵从目标 API 的速率头和 Retry-After。
- 浏览器池通常小于 HTTP 并发；每个上下文保持会话隔离。
- 定期演练网络中断、磁盘不足、外部存储不可用、进程终止、规则变更后 reprocess。

## 可观测性

采集 JSON 日志、`metrics.prom`、`pipeline_summary.json` 与 diagnostics。告警至少覆盖：任务失败、资源限制、连续 fetch 错误、质量完整率下降、frontier 长时间不收敛、存储 warning 和 PDF/OCR 失败。

**指标采集两种模式（C-#26）**：

- **单机模式（当前版本默认）**：指标为进程内计数与有界延迟样本，运行结束落盘 `output/metrics.json` 与 `output/metrics.prom`；外部监控经文件采集，不监听网络端口。
- **可选 HTTP 端点（配置草案 `configs/metrics.example.yaml`，服务实现待对接）**：`/metrics` 只读 GET 端点，默认关闭；开启后仅绑定回环地址 `127.0.0.1`，跨主机采集必须启用 `bearer-token` 鉴权并配置 600 权限令牌文件；端点纳入 EgressBroker 网络边界审计，禁止注册任何变更类路由。服务进程实现位于 `services/`（归属外），由集成步骤统一接线，当前版本不得把该端点视为已可用。

## 发布

发布物应包含源码包、wheel、SBOM、验证报告和变更记录。生产升级先复制工作目录，在副本执行 `omnicrawler migrate` 和小样本回归；不要直接覆盖唯一状态库。
