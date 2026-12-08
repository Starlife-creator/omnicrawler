# 能力成熟度矩阵

> 适用版本：1.3.1 · 配置协议：v5 · 维护状态：现行

> 能力等级描述各扩展点的兼容承诺。具体版本和平台的复验依据见 [测试报告](TEST_REPORT.md)与 [支持矩阵](SUPPORT_MATRIX.md)。

成熟度含义：

- **Stable**：持续集成和离线场景验证完整，承诺兼容；公共 API 语义化版本维护。
- **Preview**：主要实现和测试存在，可在小版本中演进，但必须给出迁移说明；人工批准、权限和边界不可跳过。
- **Reserved**：预留接口，不作为已交付能力，当前版本不提供服务端控制面。

| 能力 | 等级 | 边界 |
|---|---|---|
| TaskSpec/IR/Plan、统一 Egress、七态恢复 | Stable | 安全策略默认开启且不可关闭；Egress Broker 统一网络安全策略 |
| 持久事件循环、批量 DB 操作、连接池化 | Stable | 当前版本优化：异步组件复用持久事件循环，DB 批量（executemany/preload/pipeline），S3/HTTP 连接池化 |
| BrowserAction + BrowserEngine Protocol | Stable | 统一浏览器操作协议（PlaywrightAdapter/SeleniumAdapter） |
| 共享重试配置 | Stable | 统一 parse_retry_config()，不在 http_client 和 async_fetcher 分别内联 |
| 任务工作台、首页、模板、PDF/OCR、监测、导出 | Stable | OCR 质量取决于版式/组件 |
| 专业复核、证据账本、Schema 契约 | Stable | 业务契约需项目维护者定义 |
| 配置 v1-v5 迁移、未知字段保留 | Stable | 有往返和迁移测试；旧配置可升级，不做破坏性丢弃 |
| 静态 HTML、REST、Sitemap、Feed | Stable | 仍需按目标站点条款试跑 |
| 原始归档、SQLite WAL 状态、重处理 | Stable | 单机本地权威状态；SQLiteRunRepository 已标记 DeprecationWarning |
| 安全压缩包解压、凭据作用域、诊断脱敏 | Stable | 默认安全策略开启；凭据作用域和熔断 |
| SDK run/query 与扩展协议 | Preview | 按弃用期演进；stable 接口按语义化版本维护，删除前至少一个小版本弃用期 |
| 隔离插件、影子修复、自适应执行 | Preview | 人工批准、权限和边界不可跳过；Linux 在导入前安装 Landlock 文件/网络规则，macOS 经 Seatbelt 启动，已通过真实平台穿透与插件契约 CI。**Windows 没有任何 OS 级隔离**：AppContainer 只做导出探测、未接线（无 profile/ACL/回收），受限令牌/Low IL 零实现，故 `resolve_sandbox_mode` 在 Windows 上一律不再返回 `os` 档。当前 Windows 实际边界 = 子进程 + `-I -S` 导入隔离 + Job Object 内存上限（`plugins.subprocess_memory_mb`），且该降级档须显式开启 `plugins.allow_degraded_sandbox: true`，否则 fail-closed 抛 `E_UNSUPPORTED_ENV`；`sandbox_escape` 仅保留子进程/导入隔离并显式告警 |
| 远程 Worker/团队编排 | Reserved | 当前版本不提供服务端控制面 |
| HTML 表格抽取（`extract.mode: table`）的结构保真度 | Preview | **复杂跨页/合并单元格表格不保证结构正确，会被标记为需人工复核**。已做：按最近祖先 `table` 归属行与单元格（嵌套表的行不再算外层表的行）；`thead`/`tbody`/`tfoot` 分组识别；colspan/rowspan 的**列对齐**展开。边界：展开**不做语义还原** —— 被跨列/跨行覆盖的列在数据里留空并标记复核；多行表头只取第一行做列名；`tfoot` 汇总行按数据行导出（不静默丢弃）并标记；单元格内嵌套表格的文本并入该单元格，不拆解。四项链式判据（行数/列数与源一致、表头是否识别、单元格是否为空/跨列、数值列是否可解析为数字）逐项给出判定规则与可读问题文案，任一项不过即 `review_required`；判据只读抽取侧记进 `evidence._table_structure` 的源结构事实，与抽取侧不各写一套「什么算表头」。`extract.mode: auto` 仍不路由到 TableProcessor —— 要抽表格须显式写 `mode: table` |
| 无头浏览器呈现修正（`browser.stealth_level`） | Preview | **默认 `off`**（不注入任何脚本）。显式设为 `low`/`medium`/`high`（三者等价）时注入 vendored `stealth.min.js` + `navigator.webdriver` 覆盖，让无头浏览器呈现为正常有头浏览器；UA 恒取 `http.user_agent`。边界：**不做指纹伪造**（Canvas/WebGL/Audio 噪声、`navigator.plugins` 伪造、时区/平台/语言/硬件覆盖、行为模拟）、不做代理池轮换、不做 TLS 指纹伪装、不做验证码识别 —— 这些已于 2026-12-05 删除并归档到 `旧代码留档/_removed-2026-12-05-identity-spoofing/`，由 `tools/gates/check_no_identity_spoofing.py` 静态拦截回流 |

> "支持多种网站"表示具有多协议、浏览器回退和模板扩展能力，不表示任何网站都无需配置或授权即可采集。

## 2026-10-04 本机 Full 补证

> ★ 2026-12-04：历史记录。Full Edition 构建路径已于该日删除。

| 能力 | 等级 | 已验证与限制 |
|---|---|---|
| 生产自适应请求认领 | Preview | 实际 HTTP 反馈、资源压力和有界审计；固定样本未证明吞吐提升 |
| 分页/API/浏览器/附件工作流捕获与阶段诊断 | Preview | 保留受支持语义、秘密参数重填；阶段显示配置，不等同于试跑通过 |
| 显式业务身份与噪声过滤 | Preview | 同一业务记录修改与无变化周期；原有不完整运行删除保护继续生效 |
| PDF 段落区域、表格与事实定位 | Preview | 原生文字逐段核对及表格行引用；扫描文档分析不自动启动 OCR |
| 市场场景说明卡 | Preview | 有界显示与证据哈希校验；不替代签名、权限审批或真实站点验证 |
| 公告、商品变化、论文资料模板 | Preview | 本地固定样本实际交付与分析；目标站点仍需配置、授权和试跑 |
| 原生 Tesseract 独立 OCR 组件 | Preview | Windows 本机实际冻结入口、测试信任安装、OCR 真值及篡改拒绝；正式签名、干净机器、跨平台和完整 DLL 许可归属未验收 |

证据与分组回归见 [本轮实施记录](COMPREHENSIVE_OPTIMIZATION_2026-10-04.md)。其中 Selenium 回退结论属于 2026-10-04 的历史结果；当前状态见下节。

## 2026-10-07 当前浏览器验收

原生 Selenium 的导航与传统命令相互等待已在提交 `353fed3` 修复。本机已有 Chromium 149 和系统 Chrome 152 配匹配驱动，实际完成强制逐请求拦截的渲染、跳转、表单动作、禁止子请求与审计、持久配置 Cookie 保留、超时退出及进程清理，均未回退到 Playwright。可见窗口验收也已通过。[根因、反向回归与证据范围](TEST_REPORT.md#2026-10-07-selenium-bidi-阻塞修复) 保留修复前的失败记录。

点击后服务端延迟返回的回归单独验证：没有显式等待动作也须交付新页面，不得返回旧文档；它不是对任意站点异步业务就绪的保证。第三方登录、验证码及双因素条件仍需相应目标站点和账户；这些条件不再与已修复的本机 BiDi 阻塞混为一项。
