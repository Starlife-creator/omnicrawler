# OmniCrawler 1.2.6 发布报告

 > 发布日期：2026-12-03；配置协议：v5；公共 API：兼容（无变化）；
 > 任务模型 / 工作区 / 导出格式：不变。

## 发布结论

1.2.6 是**一致性**的版本：修的全是「同一件事在多个地方各写一遍、
而只修了眼前那一处」。这一类缺陷**不会让任何测试失败，也不阻断启动**，
没有人被报警打断，于是能躺很久。

本版本**不新增 CLI 参数、不新增配置键、不改任务执行 / 工作区 /
证据 / 导出格式**。两处行为变化都是修正：`run` 与 `status` 现会报配置告警，
GUI 默认值现与 CLI 一致。

## 已交付改进

### 一、凭据脱敏：同一形态十三处各漏一次

`redact_url` 只挡 `user:pass@host`，`redact_log_text` 才挡查询参数 —— 两个名字很像。
逐个实测并修复的出口：

| 出口 | 实测泄漏形态 |
|---|---|
| 日志正文 / 异常文本 | `?api_key=sk-…` 明文 |
| 错误对话框 / 导出日志 | 无 scheme 的 `alice:token@host` |
| `errors.csv` 的 `url` 与 `message` 两列 | 上面两种都漏 |
| 市场源报告 / plan 输出 / JSON 日志字段 | `?token=` 明文 |
| 研究包 / 登录快照 / 诊断报告 | `?sig=` / `?session_id=` 明文 |

### 二、导出交付物的 URL 列从来没脱敏过

`records.csv` / `records.jsonl` / `records.parquet` / `analytics.duckdb` 的 `source_url`、
`responses.csv` 的 `final_url`、`error_center.json` 与 `.html` —— **同一个凭据在七个文件里
各复制一份**，而它们都是要发出去的。

### 三、「哪些参数名算凭据」曾有四份实现

日志 / 审计链 / 发布前扫描 / 诊断各写一份，实测对比 **10 处不一致、
且方向相反**：脱敏器把 `sort_key` / `keyboard` 也遮了（丢诊断信息），
而扫描器反而漏了 `apikey` 与 `authorization`（**真凭据**）。
现合成一份：分段精确匹配 + 显式反向清单。

### 四、两个脱敏工具只看键名不看值

`utils.redact_headers()` 对 `Referer`、`api_discovery.redact_payload()` 对 `url` / `body` 均原样保留。
两者都用在**要落盘、要分享**的路径上（队列、回归库、模板生成）。

### 五、GUI 与 CLI 对同一个配置项有两个默认值

| 字段 | GUI | CLI | 后果 |
|---|---|---|---|
| `download.extensions` | `[.pdf, .jpg]` | 七项 | 勾上「下载附件」却**一个都不下** |
| `crawl.max_pages` | 10 | 100 | 什么都不改保存，任务从 100 页变 10 页 |
| `crawl.concurrency` | 2 | 4 | 同上，并发减半 |

现全部改用 `DEFAULTS` 单点真源；扫剩余硬编码默认值，**0 处不一致**。

### 六、`run` 与 `status` 完全不提配置问题

`load_config()` 把校验告警存进 `config.warnings`，但只有 `validate` / `plan` /
`doctor` / `preflight` 会读它。实测：把 `crawl` 拼成 `cralw` 并写 `cralw.max_pages: 50`，
`run` 与 `status` **一字不提**地跑了默认的 100 页。现两者都与其他命令同一可见度。

### 七、其他

- **`doctor` 把可兜底的模板报成「将落 generic_html」**。实测那 9 个市场 ID
  恰好都在 `fallback_mapping` 里有条目，目标都是具体行业模板。
- **子进程缺 `SystemDrive` 会在仓库根造出 `%SystemDrive%` 目录**；已在所有子进程共用入口补齐。
- `PRIVACY.md` 与 `SECURITY_AND_COMPLIANCE.md` 的脱敏声明已与代码对齐。

## 验证与交付

- 发布前基线：`python tools/self_verify.py --set static` **56/56 通过**；
- 全量单元测试：**7982 passed / 102 skipped**（本机 Windows，Python 3.13）；
- CLI `--json` 覆盖度：实跑 56 个命令，54 个可解析，2 个按实测 30s 超时跳过；
- `check_docs_consistency` / `check_release_integrity` / `check_lockfile_consistency` 均通过；
- 本轮每条新守卫都做了**反向断言**（装回缺口 ⇒ 必须红 ⇒ 字节级还原 ⇒ 绿）。

## 合规与诚实条款（固定字段，B14-💭-3）

- **不绕过**：本版本遵守 robots.txt、只采已获授权站点，不绕过验证码、付费墙、
  访问控制或站点安全策略；隐身/undetected 能力仅用于已授权站点并经 EgressBroker
  统一出口。
- **门禁不伪称**：外部门禁/审核状态如实标注 `pending`/`通过`，不伪称通过；
  无法本地验证的检查明确说明验证条件。本报告所有验证数据均为**本机实测**，
  三平台 CI 结论以 Actions 为准。
- **Windows 未做 Authenticode 签名、macOS 仅 ad-hoc 签名**：这是当前未采用付费
  证书的客观结果，如实登记在 `SIGNING-STATUS.json` 与 `docs/SIGNING.md`，
  不伪称已签。

## 升级与回滚

- **升级**：直接替换即可。无配置迁移、无状态库结构变更、无资产格式变化。
- **回滚**：与 1.2.5 可直接互换；便携版请整包替换，
  不要混用不同版本的 EXE、`_internal`、浏览器或运行时资产。
