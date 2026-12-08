# 公开论文附件下载与市场插件审查

> 适用版本：1.3.1 · 配置协议：v5 · 维护状态：现行

本轮选择宿主已有 Pipeline 公开 PDF 附件流程作为可验证交付路径。市场 academic-paper-downloader 固定快照仍保留，但未获得宿主场景验收。

## 可执行的宿主流程

从明确允许的论文列表或所选 PDF URL 建立普通配置，用 plan 预览范围；seeds 仅保留所选资源，范围与 CDN 域名必须显式审阅。复用现有下载、数据库、取消恢复与导出，不新增下载器或 ffmpeg。

```yaml
project: {name: papers, workspace: work/papers}
source: {kind: static_html, seeds: [https://example.org/papers]}
crawl: {max_pages: 10, max_depth: 1, concurrency: 1, same_host: true}
http: {respect_robots: true, delay_seconds: 1.5}
egress: {allowed_domains: [example.org], maximum_requests: 30}
download: {enabled: true, extensions: [.pdf], verified_pdf_manifest: true}
extract: {mode: auto, fields: {}, review_low_confidence: true}
outputs: {jsonl: true, csv: true, xlsx: false}
```

```bash
omnicrawler validate -c papers.yaml
omnicrawler plan -c papers.yaml
omnicrawler run -c papers.yaml
omnicrawler recovery failures -c papers.yaml --limit 100
omnicrawler recovery retry-failed -c papers.yaml --fingerprint REQUEST_SHA256
omnicrawler resume -c papers.yaml
omnicrawler export -c papers.yaml
```

failures 返回请求指纹、去除查询凭据的 URL、尝试次数和原因码，不输出原始异常中的凭据；若 `truncated` 为 true，将返回的 `next_offset` 作为下次 `--offset`，直至它为 null。分页基于工作区当前的失败清单，先选完再重试；若期间队列有变，请从第一页重新查看。选定重试支持重复 --fingerprint，去重且只复位这些 failed 请求；done/blocked/无关失败保留。认证过期不能通过此入口跳过登录代次验证，须使用已验证登录恢复。工作区仍有任务资源时拒绝修改。未传 fingerprint 的历史全失败重试行为保持兼容。

verified_pdf_manifest 在任务实际导出阶段启用，与 PDF 解析/OCR 分开。source_manifest.jsonl 保存累计 PDF 的来源 URL、父页、请求指纹、运行 ID、文件大小、哈希与 verified_file 状态；磁盘文件必须与完成记录一致，越界/链接/损坏时拒绝生成新清单。缺失文件明确计入 missing_files，不算完整交付。校验累计 PDF 有磁盘读取成本，通用任务默认关闭；学术模板显式开启。

中断后从数据库恢复，重新下载所选失败资源；没有 Range/对象版本证据时不承诺字节续传。测试使用本地受限 HTTP 站点、robots、故障与恢复，验证累计成果、重复执行和原文件完整性；不代表公网上所有出版社、授权订阅或真实 PDF 内容解析已验收。

## 市场插件路线停止证据

快照 `f33fcac397e050d02e7fb2ae80cd93504fd19697`（2026-10-30 推进）的
`academic-paper-downloader` 为 **0.8.0**：`market.yaml` 指向的载荷是
`plugins/academic-paper-downloader/versions/0.8.0/plugin.py`，SHA-256
`a6b87214e25e7066dbecd8b34228a3f2d1affdc087c46d22fa0985083ee1927c`，
包清单声明与源文件一致（`manifest_source_matches: true`）。只读审查仍发现
httpx 直接网络、自建 Playwright 上下文（`sync_playwright()` 两处），
Cookie 经插件 state 命名空间保存（`_state_get`），不能视为已映射到宿主会话中心。

> 更正（2026-10-30）：本条此前引的是快照 `8744302` 的 0.6.4 与 SHA `5e8628b3…`，
> 并称包清单（0.3.0）与源不一致。那次 `tools/qa/audit_paper_scenario.py` 实际读的是市场仓
> **根目录的遗留扁平载荷**，而不是 `market.yaml` 指向的当前版本 —— 工具已改为按指针解析，
> 并在边界用例里加了布局守卫（`source_file` 必须落在 `versions/<manifest_version>/`）。
> 修好后 0.8.0 的清单与源是一致的；「停止路线」的结论不变，依据改为
> httpx 直连 + 内建 Playwright 上下文 + state 命名空间 Cookie。

```bash
python tools/qa/audit_paper_scenario.py ../OmniCrawler-market/plugins/academic-paper-downloader --json audit.json
```

实际宿主加载在执行代码前以“插件不得直接导入网络客户端”拒绝。此审查未执行插件、未重新验签，不以维护者签名代替运行边界。保留市场受签名字节与固定快照，不添加 AST 豁免、不直连网络、不读取私钥。

依专项方案退出条件停止融合该版本。再次进入须迁移到 SDK 网络/受控文件/作用域会话、发布清单一致的新签名版本，再验证整场景、失败分类和累计成果；当前没有已授权私钥路径或此新产物，不能声明插件完整交付通过。
