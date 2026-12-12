# Changelog

## Unreleased

### 新增

- fix(jsonpath): **在线验证的求值器也支持切片，与提取引擎逐字一致** —— `core/jsonpath.py` 的 `json_path()` 此前按**扁平 token**（字符串）二次判断，切片 token（`1:3`）落进了普通键分支 ⇒ 校验器对 `$.rows[1:3]` 静默返回空，而引擎返回数据。这正是本主题一直在修的「验证通过、提取为空」。现改为直接复用 `split_path()` 的段序列求值，与引擎共用同一份分词与同一套 kind 分支，从构造上不会再分叉。验证：`tests/unit/core/test_jsonpath.py` 新增 2 条一致性用例（**18 passed**），逐路径比对两个求值器的返回值；反向断言为「抽掉 slice 分支 ⇒ 2 条用例转红 ⇒ 字节级还原复绿」；全量 `self_verify --set tests` 通过；静态门禁 59/59。
- feat(jsonpath): **支持引号键与数组切片** —— 上一批把这两种写法从「静默返回空」改成「显式拒绝」，本批补上实现。`$['a.b']` 取**字面量键名**（键含点、方括号、空格时点号写法会误解成多层）；`$.rows[1:3]` 按 Python 语义切片（`[:2]` `[0:]` `[::2]` `[-2:]` 均可）。**分词落在 `core/json_path_syntax.py` 的 `split_path()`，引擎与校验器共用一份** —— 此前两边各写一套正则，新语法只在一边支持就会回到「校验说行、运行说不行」。顺带解决 `item_path` 的「键名含点无法表达」：`unrepresentable_path_keys()` 现在只剩空键名一条，含点键改走 `$['a.b']` 且**实测能取到值**。★ 边界：点号后的纯数字仍是**数组索引**（`title.0` 取列表首元素，模板契约依赖此语义），要取字面量数字键须写 `$['0']` —— 该协同用例在实现时曾被我改错，由 `test_builtin_json_field_contract.py` 抓出，已补守卫。验证：`tests/unit/extraction/test_jsonpath_unsupported.py` **21 passed**、`tests/unit/core/test_jsonpath.py` **16 passed**、`tests/unit/extraction/test_json_item_path_r42.py` **29 passed**；全量 `self_verify --set tests` **通过**（9923 passed / 246 skipped）；静态门禁 **59/59**；反向断言为「把点号数字 token 改回键名 ⇒ 两条用例转红 ⇒ 字节级还原复绿」。
- fix(runtime): **CLI 白名单改比「真实落点」，相对路径与并行环境都能通过** —— 白名单用 `project_root`（绝对路径）与传入的 `path` 原样比较 ⇒ 配置里写**相对路径**（`.venv/bin/omnicrawler`）**永远**判不可信，哪怕它就在项目根内。现两侧都 `resolve()` 后比较：相对路径可用，且比的是**真实落点**，穿越、项目根外路径、指向外部的符号链接仍被拒。同批订正一处与实现不符的注释（原文写「用 `resolve()` 之后比对」，而当时代码并未 resolve）。验证：`tests/unit/core/test_runtime_paths_guard.py` 新增 2 条（相对路径可信 / 软链逃逸拒绝），全套 **29 passed**；反向断言为「去掉 resolve ⇒ 相对路径用例转红 ⇒ 字节级还原复绿」。
- fix(runtime): **并行虚拟环境的 CLI 不再被白名单误拒、也进得了自动探测** —— B05-017 的 CLI 白名单与源码模式下的入口自动探测**都只认字面量 `.venv`**。于是 `.venv313` / `.venv314` 这类并行环境（本仓开发时的常见形态）：① 里面装的 CLI 被白名单判为不可信、静默回退；② 自动探测完全不检查它们，只装了并行环境时探测直接落空、回退裸命令名。现两处统一按「项目根下一层的任意 `.venv*` 目录」处理，`_candidate_venv_roots()` 保证 `.venv` 优先、其余按名字排序（确定性）；**位置判据与安全语义不变**：嵌套 `sub/.venv/`、非 venv 目录、名字不在白名单、穿越 `../evil`、项目根外 `/tmp` 全部照旧拒绝。验证：`tests/unit/core/test_runtime_paths_guard.py` + `tests/unit/utils/test_build_runtime_fixes.py` **26 passed**（新增 9 条，含一条把「探测所得必被白名单认可」钉死的口径一致性用例）；全量 `self_verify --set tests` 通过；静态门禁 59/59；反向断言为「还原成只认 `.venv` ⇒ 相应用例转红 ⇒ 字节级还原复绿」。
- fix(gui+jsonpath): **GUI 不再要求 JSONPath 以 `$` 开头，与引擎统一口径** —— `gui/core/validator.py` 单方面要求 `$` 前缀，而引擎 `json_path()` 与配置校验**都接受**裸 key（`sources/site_adapters.py` 内部就写 `links.next.href`）⇒ 一条能正常跑通的路径会被 GUI 判为非法，属「校验说不行、运行说行」。现将判据统一交给 `compile_path`：它能接受什么，GUI 就接受什么。同批订正两条把旧契约固化的用例（`test_jsonpath_requires_dollar_prefix` / `test_jsonpath_must_start_with_dollar`），并补引号键/切片在 GUI 侧同样报错的用例。验证：`tests/unit/gui/test_jsonpath_selector_validation.py` **6 passed**，`tests/unit/{gui,core,extraction}` **2261 passed / 5 skipped**；反向断言为「把 `$` 前缀要求加回 ⇒ 裸 key 用例转红 ⇒ 字节级还原复绿」。
- test(gui): **补齐第二批遗漏的 `tests/gui` 用例** —— 第二批只跑了 `tests/unit/gui`，漏掉 `tests/gui/`（46 个文件）。`test_desktop_interactions.py` 里 `FieldDef("json", "item.title", "jsonpath")` 断言的正是「裸 key 必须报错」，即被订正的那条旧契约；现已改用引号键 `$['item']`（仍非法、覆盖面不缩水），并显式补一条裸 key 放行的断言。教训：CI 跑的是**全仓 pytest**，局部目录不足以代替。
- fix(jsonpath): **引号键与数组切片不再静默返回空** —— 引擎分词器只认数字索引与 `*`，于是 `$['data'].items` 里 `['data']` 被当成字面键名去查（永远查不到）、`$.rows[1:3]` 里整个 `[1:3]` 被丢弃，两者都**返回空且不报错**。空结果在 JSON 采集里本就是「字段确实缺失」的合法语义，因此用户无从区分「站点没这个字段」与「路径写错了」。现由 `core/json_path_syntax.py` 的共享登记表统一拦截（引擎与配置校验读同一份），报错带可照抄的改法；`:` 只在**方括号内**判为切片，裸 key（`a:b`）与 URL 不受影响。校验器 `compile_path` 此前已拒绝这两种写法，修复后两边口径一致。验证：`tests/unit/extraction/test_jsonpath_unsupported.py` **15 passed**（新增 5 条），`tests/unit/{core,extraction,sources,services}` **2528 passed**，静态门禁 **59/59**；反向断言为「移除三条登记 ⇒ 3 条新用例转红 ⇒ 字节级还原复绿」。
- fix(jsonpath): **非法路径在引擎、配置校验与在线验证三处统一报错，且不再卡死** —— 贡献者实现引号键与切片后，一批边界仍停在旧行为：`$.a]` 这类**多余右括号**会让共享分词器原地打转（引擎与配置校验都走这条路，用户看到的是程序卡住而不是报错）；`[::0]` 抛的是裸 `ValueError`，绕过了 `validate()`，在线验证拿不到带改法的提示；路径**首尾带空白**时按原样求值，`.a` 被当成键 ` a ` 而静默返回空；`$.$date` 被整串判据误当成语法；引号键里的 `..` / `]` / `[` / `[?(` 仍会被整串扫描误拒（实现引号键的意义正是让键名可以含这些字符）；自动分析为含点、含方括号的键生成引号键路径后，**没有任何一处用引擎验过它真的取得到值**；空键名的提醒文案仍停留在「无法表达」时代。GUI 放宽 `$` 前缀后**丢了唯一的类型错配信号**，现已补回 CSS / XPath 形态的交叉检查（引号键里的 `//`、`#`、` > ` 不受影响）。同时同步了帮助页与配置参考的语法表。验证：新增用例逐条钉住上述边界，并带反向断言；全量单元测试与静态门禁结果见 PR #209 的维护者说明。

## 1.3.2 - 2026-12-10

### 新增

- 显式主记录批次 v1（试点，默认关闭）：任务明确选择的本地非二进制文件，可由严格验签、零权限的处理器成批写入主记录（宿主能力 `processor.record_batch`；XML 处理器另有 `processor.record_batch.xml`）。单批最多 500 行、1 MiB；相同键与相同内容只接收一条。
- `omnicrawler run -c task.yaml --retry-batch-from RUN_ID`：修好失败的本地输入后，只补跑最近一次记录批次里失败的来源。它不是断点续跑，也不接管共享队列。
- `outputs.page_markdown: true`：任务以成功或部分成功结束后，自动从本次归档交付网页正文 Markdown（`output/pages-<run-id>.md`）。默认关闭。
- `outputs.optional_plugin_exporters`：可选附加导出器失败不再中断其余交付，运行如实标为部分成功；可用 `omnicrawler export -c task.yaml --run-id RUN --retry-exporter <名>` 只补导这一项。
- `priority_detail_paths`（默认 `[]`）：优先采集下，按区分大小写的站内 URL 路径段优先安排已发现且获准入队的详情链接。
- 提取诊断 `extraction_diagnostic_version: 1`：插件在零记录时可返回原因（`empty_response` / `no_candidate_blocks` / `all_candidates_noise` / `below_density_threshold` / `unspecified_empty`）与候选块计数，记入提取步骤和运行摘要，不写入业务记录。
- `crawl.coverage_at_run_end`：运行结束时的覆盖快照，不随之后的队列操作更新。

### 修复

- 官方应用更新使用系统网络和系统代理，兼容 TUN Fake-IP 及受系统信任的 GitHub 加速器；不支持的代理传输在连接前拒绝。每次跳转仍限制在官方 HTTPS 地址，并校验更新清单签名与文件哈希。
- 存在未封存的记录批次时，不再允许 continue / retry-failed 拼出「看起来完整」的批次：恢复中心标明原因，要求按原配置完整重跑；共享队列与旧导出保持原样。
- 浏览器主文档返回 4xx/5xx 时不再按 `http.retry` 重试，保留这一次导航，状态码记在 `http_status`；已取到的部分交付不会丢弃。
- 范围限定的「无匹配」不再声明删除了记录。
- 已投影的 PDF 不会被会清空它的重提取入口处理（新增真实归档守卫用例）。
- Windows 上交付临时目录的清理不再报收尾错误。
- 保留来源标识符与显式 JSON null，检测 XLSX 缺失的公式值，CSV 行标题不再丢失，金额保留数值与原样两种表示。

### 变更

- 离线市场快照与钉值跟升到市场提交 `8e4f747`（catalog 序列 1791080437；插件 38 / 模板 40 / 组件 36，其中 2 个插件与 5 个模板要求宿主 >= 1.3.2）。
- 模板说明区分「从已签市场目录安装」与旧宿主兼容路径。

### English

- Opt-in record batches: a task-selected local file can be written to the main records by a strictly verified, zero-permission processor; failed inputs can be retried on their own with `--retry-batch-from`.
- Deliver page Markdown automatically after a run with `outputs.page_markdown`, and report optional exporter failures as partial success with `outputs.optional_plugin_exporters`.
- Official application updates now use system networking and the system proxy (TUN and trusted local accelerators); unsupported proxy transports are rejected before connecting.
- Unsealed record batches require a full rerun; browser main-document 4xx/5xx responses are kept instead of retried.
- The bundled marketplace index follows market commit `8e4f747`; two plugins and five templates require host 1.3.2 or newer.

## 1.3.1 - 2026-12-08

### 新增

- 文档工作台支持人工确认多页 PDF 的单据分组。任务可显式选择将核验过的页或单据写入主记录，保留来源页和分组。
- 新增 `omnicrawler delivery page-markdown`，从已归档并通过完整性核验的 HTML 输出正文 Markdown。
- 优先采集可为已发现、范围允许的下一页安排轮换机会，兼顾详情页和翻页。

### 修复

- 管理型脱敏规则覆盖导出、交付包、字段冲突证据和受控插件记录接口。代理凭据从诊断报告中移除。
- 收紧桌面工作区、任务恢复、备份校验和结果导出的归属检查。应用更新可从空白工作台发起。
- 尊重更具体的 robots 禁止规则；浏览器等待、OCR 失败与异常列表形态给出更明确的结果。
- 减少离线任务冷启动时加载的模块。离线市场目录更新至已签名的正式更新批次。
- 构建工具锁更新至 coverage.py 7.18.0 和 uv 0.13.12。

### English

- Group multi-page PDFs in the document workbench and export verified pages or documents as records with source-page references.
- Export clean Markdown from verified HTML archives. Managed redaction now covers previews, delivery bundles and the host's plugin records interface.
- Give eligible pagination links a turn during priority crawls. Report OCR failures and unexpected list responses explicitly.
- Check for application updates from an empty workspace. The bundled marketplace index includes the latest signed package updates.

## 1.3.0 - 2026-12-06

### 破坏性变更（升级前必读）

- **`browser.stealth_level` 默认值 `low` → `off`**：无头浏览器**默认不再注入**
  呈现层修正脚本（`stealth.min.js` + `navigator.webdriver` 覆盖）。
  **为什么改**：默认注入让「我们是什么」这件事对用户不透明；显式开启才是知情同意。
  **影响**：升级后无头抓取不再自动呈现为有头浏览器，某些站点可能返回不同内容，
  而配置里什么都没变。需要旧行为的用户显式设 `browser.stealth_level: low`
  （`low` / `medium` / `high` 现在三者等价，都只做呈现层修正）。

- **Windows 上契约 2 插件默认 fail-closed 拒载**：必须显式加
  `plugins: {allow_degraded_sandbox: true}` 才会加载。
  **为什么改**：`resolve_sandbox_mode` 此前在 Windows 返回 `("os", …)` —— mode 字段
  声称「OS 沙箱已启用」，而 reason 文字自己写着「未接线」。AppContainer 只探测导出、
  未接线；受限令牌 / Low IL **零实现**。这是把「没有」报成「有」。
  **这不是新增风险**：本版本在 Windows 上**从未**启用过 OS 沙箱，改动只是不再声称有。
  该键只放宽「OS 沙箱层」这一项要求，仍保留子进程边界 + `-I -S` 导入隔离 +
  Job Object 内存上限（`plugins.subprocess_memory_mb`，与 mode 无关）。
  另一条出路是 `plugins.sandbox_escape: true`（仅保留子进程/导入隔离并显式告警）。

### 移除

- **「身份伪造 / 对抗检测」层整体移除**（按维护者裁定：保留「无头呈现为有头」这类
  兼容性修正，删除「伪造一个不存在的设备/身份」与「对抗服务器端检测」）：
  `fetching/stealth_enhanced.py`（指纹随机化 / 代理轮换 / 行为模拟）、
  `fetching/tls_impersonator.py`（TLS 指纹伪装）、`fetching/captcha_ocr.py`（验证码识别）、
  `gui/views/stealth_settings.py`（隐身对话框）、CLI `stealth-fingerprint` 命令，
  以及 `patchright` / `curl_cffi` / `ddddocr` 依赖与 `tls` / `ocr-captcha` extras。
  **保留** `stealth.min.js`（MIT，呈现层修正）与 `browser.stealth_level` 分级开关。
  原文已逐字节归档到工作区 `旧代码留档/_removed-2026-12-05-identity-spoofing/`
  （50 文件 + `MANIFEST.tsv` + `README.md`，实测字节一致 0 异常）。
  新增门禁 `check_no_identity_spoofing` 防回潮（已进 static 与 CI）。

### 新增

- **契约 2 插件真正拿到它声明的能力**：`network.fetch` / `secrets.get` /
  `artifacts.read` / 审计钩子此前**从未被绑定**（`plugin_loader` 构造宿主时没传，
  缺能力时抛 `E_PERMISSION` / `E_INTERNAL`），而文档把它们列为正式承诺。
  现在按 manifest **声明**绑定：未声明 `network:scoped` 或 `domains` 为空就绝不建客户端；
  `secrets` 白名单新增为 manifest 字段（此前契约里根本不存在该字段）。
- **插件声明依赖的受控通道**：`python -I -S` 切断 site 注入，插件 `import` 第三方包
  必然 `ModuleNotFoundError`，而宿主此前没有任何通道。
  新增 `plugin_dep_roots`：`find_spec` 定位 → `Path.resolve()` + `is_relative_to`
  校验不逃逸 → 只读导入根（**永不**进可写根）。缺依赖**加载期 fail-closed 拒载**，
  不再静默降级。
- **审计不可静默**：`audit_hook` 为 None 时不再静默跳过，改为每会话一次 WARNING。


- 记录全文检索新增 CLI `search` 和 GUI 入口。按任务显式启用 FTS5，旧库可重建索引。
- 表格显式抽取新增网格保真度复核。AI 响应不合契约时保留原文并转人工复核，质量报告会标出可比较交付批次中的语义漂移。
- GUI 支持在设置菜单选择界面语言，CLI JSON 提供稳定的错误原因和重试建议。
- 便携包组件安装从验签市场条目定位配方，并在装配前核验配方摘要。市场修正三个 OCR 引擎的名称和三个组件的展示标题。

### 修复

- **审计报告曾把探测当成启用**：`sandbox_detail` 现在折入**实际裁决**
  （`探测: …；实际裁决: {mode} — {reason}`），不再让人从 `appcontainer` 字样
  误以为有 OS 沙箱。
- **门禁 `check_extras_exist` 漏掉 gitignored 审计快照**：`.audit-tmp/` 里的历史
  workflow 副本会被当成「引用了不存在的 extra」—— 门禁在拿过去的自己判现在的仓库。
  已补进 `_SKIP_DIRS`（同形态的 `check_doc_numbers` / `check_subprocess_encoding`
  早已跳过它）。

### English

**Breaking changes (read before upgrading)**

- **`browser.stealth_level` default `low` → `off`.** Headless browsers no longer inject
  the presentation-layer script (`stealth.min.js` + `navigator.webdriver` override) by
  default. *Why*: a default injection makes "what we are" opaque to the user; opting in
  explicitly is informed consent. *Impact*: after upgrading, headless fetches no longer
  present as headed browsers automatically — some sites may return different content while
  the config is unchanged. Set `browser.stealth_level: low` to restore the old behaviour
  (`low` / `medium` / `high` are now equivalent and all do presentation-layer fixes only).
- **Contract 2 plugins fail closed on Windows by default.** They now require
  `plugins: {allow_degraded_sandbox: true}` to load. *Why*: `resolve_sandbox_mode` used to
  return `("os", …)` on Windows — the mode field claimed "OS sandbox enabled" while its own
  reason string said "not wired". AppContainer is probe-only; restricted token / Low IL have
  **zero implementation**. That reported "absent" as "present". *This is not a new risk*: no
  OS sandbox was ever active on Windows in this version; the change only stops claiming one.
  The flag relaxes the OS-sandbox requirement only — subprocess boundary, `-I -S` import
  isolation and the Job Object memory cap (`plugins.subprocess_memory_mb`, mode-independent)
  all remain. `plugins.sandbox_escape: true` is the other route.

**Removed**

- The **identity-spoofing / anti-detection layer** is gone. Per maintainer ruling: keep
  compatibility fixes that make headless browsers *present* as headed ones; drop anything
  that fabricates a device/identity or exists to defeat server-side detection.
  Removed: `fetching/stealth_enhanced.py` (fingerprint randomisation / proxy rotation /
  human-behaviour simulation), `fetching/tls_impersonator.py` (TLS fingerprint
  impersonation), `fetching/captcha_ocr.py` (captcha OCR), `gui/views/stealth_settings.py`,
  the `stealth-fingerprint` CLI command, and the `patchright` / `curl_cffi` / `ddddocr`
  dependencies with the `tls` / `ocr-captcha` extras. **Kept**: `stealth.min.js` (MIT,
  presentation-layer fixes) and the `browser.stealth_level` switch. Originals are archived
  byte-for-byte under `旧代码留档/_removed-2026-12-05-identity-spoofing/` (50 files +
  `MANIFEST.tsv` + `README.md`, verified 0 mismatches). A new `check_no_identity_spoofing`
  gate guards against regressions.

**Added**

- **Contract 2 plugins now actually receive the capabilities they declare.**
  `network.fetch` / `secrets.get` / `artifacts.read` / the audit hook were **never bound**
  (the loader did not pass them when constructing the host; missing capability raised
  `E_PERMISSION` / `E_INTERNAL`) while the docs listed them as commitments. Binding is now
  **declaration-driven**: no client is built unless `network:scoped` is declared *and*
  `domains` is non-empty. `secrets` allowlisting is a new manifest field — it did not exist
  in the contract before.
- **A controlled channel for declared plugin dependencies.** `python -I -S` disables site
  injection, so a plugin importing a third-party package always hit `ModuleNotFoundError`,
  and the host had no channel to hand it over. New `plugin_dep_roots`: locate via
  `find_spec` → verify no escape with `Path.resolve()` + `is_relative_to` → read-only import
  roots (**never** added to the writable set). Missing dependencies now **fail closed at
  load time** instead of silently degrading.
- **Auditing is no longer silent.** A `None` audit hook used to skip every event; it now
  warns once per session.


- CLI and GUI offer opt-in FTS5 search, with index backfill for existing workspaces.
- Explicit table extraction adds structural review. AI extraction preserves the raw response for review when a contract fails. Quality reports show drift between comparable delivery batches.
- GUI settings expose language selection, and CLI JSON provides stable exit reasons and retry guidance.
- Portable component installation locates recipes through the verified catalog and checks their digest before assembly. The market corrects three OCR engine names and three display titles.

**Fixed**

- **The audit report used to present a probe as an enabled sandbox.** `sandbox_detail` now
  folds in the **actual ruling** (`probe: …; ruling: {mode} — {reason}`) so an `appcontainer`
  string no longer reads as "OS sandbox active".
- **`check_extras_exist` missed gitignored audit snapshots.** Historical workflow copies
  under `.audit-tmp/` were judged as "references a non-existent extra" — the gate was
  holding the repository's past against its present. Added to `_SKIP_DIRS` (the equivalent
  `check_doc_numbers` / `check_subprocess_encoding` gates already skipped it).

## 1.2.7 - 2026-12-04

### 修复

- **Linux 全量升级必然失败**：`apply_archive()` 无条件走 `zipfile`，而 Linux
  主产物是 `.tar.xz` ⇒ `BadZipFile: File is not a zip file`。已新增 tar 适配器，
  判据与 zip 侧逐条同源（路径安全 / 体积上限 / 符号链接拒绝 / 原子改名）。
- **信任根在便携展开后找不到**：只查 `self.root`，而便携包无 `pyproject.toml`
  ⇒ 回退到配置文件所在目录 ⇒ 信任根为空 ⇒ 自更新永远「已禁用」。
  已改为 `self.root` → `application_dir()` 多路径探测（安全语义不变，仍 fail-closed）。
- **一条假绿测试掩盖了上面第一条**：用例用 zip 内容冒充 `.tar.xz` 文件名，
  测的是 zip、生产跑的是 tar。已按扩展名分派。

### 改善

- **「检查更新」加进设置菜单**（紧邻「重新检测环境」）；帮助菜单与托盘保留。
  不再要求先加载任务配置才能检查更新。
- **发布流程报出未签名清单**：查 Release 已有签名资产，缺失则黄灯 +
  job summary 写清补签命令。不自己伪造签名（CI 不持有密钥）。
- **文档与代码对齐**：README / CONTRIBUTING / SECURITY 三份顶层文档逐条核对。

### 本版仍不做

- macOS 自动落地（`AUTO_APPLY_PLATFORMS = {windows, linux}`）。
- 密钥进 CI（签名始终在维护者本机完成）。

### English

Fixed the **self-update chain**. Every defect on it shared one shape: the release side,
the client and CI each looked fine on their own — they simply did not agree.
None of them fail a test or block startup, yet clicking “check for updates” always fails.

- **Linux full upgrade could never succeed.** `apply_archive()` unconditionally opened the
  archive with `zipfile`, but the Linux artifact is `.tar.xz` — `BadZipFile: File is not a
  zip file`. Added a tar adapter whose checks mirror the zip side one for one: path safety,
  size caps, symlink/hardlink/device rejection, atomic rename, permission-bit round trip.
- **A false-green test hid it.** The fixture built a *file named* `.tar.xz` whose *content was*
  a zip: the test exercised zip while production ran tar. Now dispatch is by extension.
- **The bundled trust root was unreachable in the portable layout.** Only `self.root` was
  probed, but a portable bundle has no `pyproject.toml`, so the project root falls back to the
  config file's directory (`work/`) and the trust root resolves to empty — self-update stayed
  “disabled” forever. Now probed as `self.root` then `application_dir()`; still fail-closed.
- **The release pipeline never checked for signed manifests.** CI only produces
  `update-*.unsigned.json`, and the client rejects any document without a `signature` field.
  Added a step that inspects the Release’s actual assets and warns with the exact signing
  command. It never fabricates a signature — CI holds no key.
- **“Check for updates” was hard to find and blocked by an unrelated dependency.** It lived
  only in the tray menu and the Help menu, and required a loaded task config. Moved into the
  **Settings** menu next to “re-detect environment”, with a minimal runtime config fallback.

Behavior changes are corrections only: the trust root resolves in portable layouts, and
Linux full upgrades land. No new CLI flags, no new config keys, no changes to task execution,
workspace layout, evidence or export formats.

Not in this release: macOS auto-apply (`.dmg` is not a zip, `browsers/` lives outside `.app`,
and ad-hoc signing breaks on in-bundle edits), and keys in CI.


## 1.2.6 - 2026-12-03

### 修复（同一件事在多处各写一遍，只修了一处）

这一批的共同点：**每个缺陷都不会让测试变红，也不阻断启动**。
它们都是「同一件事在多个地方各写一遍，而只修了眼前那一处」。

- **凭据脱敏：同一形态十三处各漏一次**。`redact_url` 只挡 `user:pass@host`，
  `redact_log_text` 才挡查询参数 —— 两个名字很像。实测逐个修复的出口：
  日志正文 / 异常文本 / 错误对话框 / 导出日志 / `errors.csv` 的 `url` 与 `message` /
  市场源报告 / plan 输出 / JSON 日志字段 / 研究包 / 登录快照 / 诊断报告。

- **导出交付物的 URL 列从来没脱敏过**。`records.csv` / `records.jsonl` / `records.parquet` /
  `analytics.duckdb` 的 `source_url`、`responses.csv` 的 `final_url`、`error_center.json` 与 `.html` ——
  **同一个凭据在七个文件里各复制一份**，而它们都是要发出去的。

- **「哪些参数名算凭据」曾有四份实现**（日志 / 审计链 / 发布前扫描 / 诊断），
  实测比对有 **10 处不一致**，且不同方向：脱敏器把 `sort_key` / `keyboard` 也遮了（丢诊断信息），
  扫描器反而漏了 `apikey` 与 `authorization`（**真凭据**）。现合成一份：分段精确匹配 + 反向清单。

- **扫描器与脱敏器两个方向都对不上**：一度不认自己的占位符（多报 ⇒ `plan --output` 写不出去），
  又一度不认查询参数里的凭据（漏报 ⇒ 密钥流出）。两个方向都需要守。

- **两个脱敏工具只看键名不看值**。`utils.redact_headers()` 对 `Referer`、
  `api_discovery.redact_payload()` 对 `url` / `body` 均原样保留 —— 而它们都用在要落盘、要分享的路径上。

- **GUI 与 CLI 对同一个配置项有两个默认值**。`download.extensions` 不一致 ⇒
  勾上「下载附件」却**一个都不下**；`crawl.max_pages` 不一致 ⇒ 不改任何设置保存，
  任务从 100 页变 10 页。现全部改用 `DEFAULTS` 单点真源。

- **`run` 与 `status` 完全不提配置问题**。`load_config()` 把校验告警存进 `config.warnings`，
  但只有 `validate` / `plan` / `doctor` / `preflight` 会读它。实测：把 `crawl` 拼成 `cralw` 并写
  `cralw.max_pages: 50`，`run` 与 `status` 一字不提地跑了默认的 100 页。

- **1.2.5 的一条测试在暗中钉住了一个 bug**。修正 `crawl` 默认值一致性后，
  CI 三平台全红 —— 那条用例依赖默认值**不一致**才能产生 diff。已改成与默认值相对。

- **`doctor` 把可兜底的模板报成「将落 generic_html」**。实测那 9 个市场 ID
  **恰好都在 `fallback_mapping` 里有条目**，目标都是具体行业模板。告诉用户一个错的落点比不告诉更糟。

- **`errors.csv` 的 `message` 列一直是明文**。前两次只修了同一张表的 `url` 列。

### 文档

- `PRIVACY.md` 声称「隐私脱敏开关控制日志**与错误对话框**」，而实际消费者仅一处（日志）。
  错误对话框那份文本用途就是「拷贝发给别人」，**不应存在能被关掉的切换** —— 因此修的是文档。
- `SECURITY_AND_COMPLIANCE.md` 的脱敏声明漏了「导出交付物」这个出口，已补；
  同时写清边界：只遮**系统生成的 URL 元数据列**，用户抓到的数据字段**不动**。

### 工具

- **子进程缺 `SystemDrive` 时会在仓库根造出一个 `%SystemDrive%` 目录**。
  Windows shell 把 `%SystemDrive%\ProgramData\...` 当**相对路径**展开 ⇒ 落在子进程 cwd。
  已在所有子进程的共用入口 `tools/child_env.utf8_env()` 里补齐。

### 校验

每条新守卫都做了**反向断言**（装回缺口 ⇒ 必须红 ⇒ 字节级还原 ⇒ 绿）。
过程中两次发现**验证工具自己失真**：一次是 `execFileSync` 未捕获 stdout，
一次是我拿错了判据字段 —— 都先排除工具问题再怀疑守卫。

### English

Fixes for one class of problems: **the same thing written separately in several places,
with only the one in front of us repaired.** None of these ever fail a test or block startup.

- **Credential redaction leaked once per surface — thirteen of them.** `redact_url` only masks
  `user:pass@host`; `redact_log_text` also masks query parameters — the two names look alike.
  Repaired exits: log body / exception text / error dialog / exported log / both
  `errors.csv` columns (`url` and `message`) / market source report / plan output /
  JSON log fields / research package / login snapshot / diagnostic report.

- **Export deliverables never redacted their URL columns.** `source_url` in `records.csv`,
  `records.jsonl`, `records.parquet` and `analytics.duckdb`; `final_url` in `responses.csv`;
  `error_center.json` and `.html`. **The same credential was copied into seven files**, and
  all of them are meant to leave the machine.

- **“Which query parameter names count as credentials” had four separate implementations**
  (log, audit chain, pre-release scan, diagnostics). A comparison over the same names found
  **10 disagreements, in different directions**: the redactor masked `sort_key` / `keyboard`
  (destroying diagnostic value) while the scanner missed `apikey` and `authorization`
  (**real credentials**). Now a single source: segment-exact match plus an explicit
  reverse list.

- **Scanner and redactor disagreed in both directions.** At one point the scanner did not
  recognise its own placeholder (over-reporting ⇒ `plan --output` could not be written);
  at another it did not recognise query-parameter credentials (under-reporting ⇒ secrets
  escaped). Both directions need a guard.

- **Two redaction helpers looked only at key names, never at values.**
  `utils.redact_headers()` left `Referer` untouched; `api_discovery.redact_payload()` left
  `url` / `body` untouched — and both are used on paths that persist or share data.

- **GUI and CLI had two defaults for the same setting.** `download.extensions` diverged ⇒
  ticking “download attachments” downloaded **nothing**; `crawl.max_pages` diverged ⇒
  saving the form without changing anything silently dropped the task from 100 pages to 10.
  Both now read `DEFAULTS` as the single source.

- **`run` and `status` never mentioned configuration problems.** `load_config()` stores
  validation warnings in `config.warnings`, but only `validate` / `plan` / `doctor` /
  `preflight` read it. Writing `crawl` as `cralw` with `cralw.max_pages: 50` made `run` and
  `status` silently use the default 100 pages.

- **One 1.2.5 test was silently pinning a bug.** After aligning the `crawl` defaults, CI went
  red on all three platforms — that test only produced a diff *because* the defaults
  disagreed. Rewritten to be relative to the default.

- **`doctor` reported resolvable templates as “will fall back to generic_html”.** Those nine
  market IDs **all have `fallback_mapping` entries** pointing at concrete industry templates.
  Telling a user the wrong destination is worse than saying nothing.

- **The `message` column of `errors.csv` was always plaintext.** The previous two fixes only
  covered the `url` column of the same file.

### Documentation

- `PRIVACY.md` claimed the privacy-redaction switch controls the log **and the error dialog**;
  the only consumer is the log. The error-dialog text exists to be **copied and shared** — it
  must not have a switch that can turn redaction off, so the **documentation** was corrected.
- `SECURITY_AND_COMPLIANCE.md` omitted export deliverables from its redaction scope; added,
  together with the boundary: only **system-generated URL metadata columns** are masked,
  user-extracted data fields are **left untouched**.

### Tooling

- **A subprocess missing `SystemDrive` created a literal `%SystemDrive%` directory in the
  repository root.** The Windows shell expands `%SystemDrive%\ProgramData\...` as a
  **relative** path ⇒ it lands in the subprocess cwd. Filled in at the shared entry point
  `tools/child_env.utf8_env()`.

### Verification

Every new guard has a **reverse assertion** (restore the gap ⇒ must go red ⇒ restore bytes
⇒ green). Twice the **verification tooling itself lied**: once `execFileSync` failed to
capture stdout, once I read the wrong field — rule out the tool before doubting the guard.

## 1.2.5 - 2026-12-01

### 修复（“不报错、不判红”的那一类）

这一版集中处理**不会让任何测试失败、也不影响启动**的陈旧逻辑。它们比真 bug 更难找：
没有人被报警打断，于是能躺很久。

- **一个自称“市场发版门禁”的函数，生产代码零调用方**。
  ``component_capability.check_market()`` 的 docstring 写着“市场发版门禁用”，
  有实现、有 3 条单测；但 AST 扫全仓 ``src/ + tools/`` 实得 **0 次调用**。
  后果：「插件声明的组件能力在市场里无人提供」这个**注定跑不起来**的组合，
  市场照样能发出去，用户装完只在运行期撞 ``ModuleNotFoundError``。
  现已接进市场门禁；对真实目录（36 插件 / 36 组件）返回 0 问题，接线生效且不误伤。

- **4 个组件能力域从未登记**（``sanitize.`` / ``diff.`` / ``detect.`` / ``validate.``）。
  市场里 bleach / deepdiff / filetype / validators 一直在提供这些能力，但前缀不在
  登记表里 ⇒ 被当成“宿主核心能力”、不参与组件匹配 ⇒ 门禁静默放过。
  这是上一轮把 11 个组件从 ``ocr.`` 迁走时**只改了显眼那一侧**留下的。

- **“哪条下载通道不校验”从没显示给用户**。``asset_trust.unverified_assets()`` 的
  docstring 承诺“在下载/装配界面上明确告知用户”，但该函数零调用方、GUI 对
  ``asset_trust`` 的引用数为 0。现在“管理源…”会给不校验的通道标``〔不校验〕``。

- **两个对话框一打开就被内容撑大**：IdentityDialog 声明 480 实际 626；
  MarketSourcesDialog 声明 720 实际 1000（下拉框按最长条目 978px 撑开自身）。
  小屏上底部按钮直接看不到。

- **两套并行帮助系统收敛**。``field_spec``（9 项，零 GUI 调用方）与
  ``help_registry``（31 项，GUI 实际在用）各写一份文案，实测漂了三处：
  并发数默认值 2↔4、超时 30↔25、扩展名 4↔7。现按真实代码收敛到 ``help_registry``，
  ``field_spec`` 只做投影。

- **文档在教用户运行已迁出宿主的模块**：``docs/AGENT_GUIDE.md`` 列了 **6 条**
  ``python -m omnicrawler.convertx ...``，而该模块已整体迁为可选插件，
  实测 ``No module named omnicrawler.convertx`` —— 一条都跑不通，
  而它们正在“给 agent 看”的章节里。另两处文档同错。

- **重复常量**：``ROWS_PER_PAGE`` 在 2 个模块各定义一次（靠一句注释约束），
  分页宽度与索引步长一旦不同步就随机越界或空页，且不会报错。

- **``PBKDF2_ITERATIONS`` 调大会悄悄锁死用户凭据**（文件存盐、不存迭代次数），
  已在常量处写明“升级必须先做格式迭代”。

- 若干过期注释：``3/55 个命令``（实际 58）、``市场 16 个组件``（实际 36，
  ``ocr.*`` 只剩 5 个真引擎）、``pdfx/ocr_engines.py 保留为转发壳``（宿主里没有 pdfx）、
  ``sync_snapshot`` 同步清单漏列 ``catalog.json.sig`` 与 ``components/``。

### 校验

每条新守卫都做了**反向断言**（装回缺口 ⇒ 必须红 ⇒ 字节级还原 ⇒ 绿）。
过程中三次发现新守卫是**假守卫**：断言的字面串同时出现在自己写的注释里，
于是把实现改坏它仍然绿。现已统一先剥注释再断言。
### English

Fixes for a class of problems that never fail a test and never block startup:

- A "market release gate" function had **zero production callers**. ``check_market()``
  documented itself as the gate, had an implementation and three unit tests, but an AST
  scan over ``src/ + tools/`` found **0 calls**. Plugins declaring component capabilities
  that no market package provides could ship anyway, and users only hit
  ``ModuleNotFoundError`` at runtime. It is now wired into the market gate.
- **Four component capability domains were never registered**
  (``sanitize.`` / ``diff.`` / ``detect.`` / ``validate.``), so packages providing them
  were silently treated as host built-ins and skipped the matching gate.
- **Which download channels skip verification was never shown to users.**
  ``asset_trust.unverified_assets()`` promised this in its docstring but had no callers;
  the market-source dialog now labels those channels.
- **Two dialogs were oversized by their own content** on open (626px vs 480 declared,
  1000px vs 720 declared), pushing the buttons off small screens.
- **Two parallel help systems were merged.** ``field_spec`` and ``help_registry`` each
  carried their own copy of the text and had drifted in three places (concurrency 2 vs 4,
  timeout 30 vs 25, extensions 4 vs 7). Both now project from ``help_registry``.
- **Docs told users to run modules that no longer exist** — six
  ``python -m omnicrawler.convertx ...`` commands in the agent-facing section, all failing.
- Assorted stale comments (command counts, component counts) corrected.

## 1.2.4 - 2026-12-01

### 修复（应用内更新这条链走通了）

- **签名更新清单从未发布，自更新因此完全不可用**。CI 只产**无签名**清单
  （``update-<平台>-<standard>.unsigned.json``，红线：CI 不持密钥），
  签名后的 ``update-<平台>-<standard>.json`` 只存在于维护者本机 —— 此前**从没上传过**。
  而客户端 ``verify_feed_document`` 是 fail-closed 的：

  .. code-block:: text

     更新源文档缺少 signature 字段（不接受未签名文档）

  也就是说：**1.2.2 / 1.2.3 的用户点「检查更新」必然失败**，既看不到新版本，
  更不可能一键更新。本版起把签名清单作为 Release 资产一并发布。

- **「检查更新」只有托盘右键菜单一个入口**。托盘不可用（精简桌面 / 被策略禁用）
  时**完全找不到**；普通用户也不会去右键托盘图标找更新。现补进「帮助」菜单，
  与托盘共用同一个处理逻辑（不重复实现）。

- **增量更新从未生效**（``payload.delta`` 永远为空）。构建日志三平台一致：

  .. code-block:: text

     [基线] 1.2.2: 该版本没有可用的更新清单 ⇒ 跳过
     [错误] 没有任何可用的基线清单
     WARNING: 变更包产出失败 ⇒ 本版只发布全量

  而 Release 上明明有 ``update-windows-standard.unsigned.json``（逐文件 3042 项）。
  差别只在**文件名**：基线查找只找签名后的名字，而签名版在维护者上传前不存在。
  现对每个候选名再试 ``.unsigned.json`` 变体 —— 基线只用来算「哪些文件变了」，
  不承担信任；最终清单签名与资产 sha256 仍由维护者签名保证，且每个成员落盘前
  要与目标版本哈希逐字节比对。

### 变更

- **插件专属测试归位**：4 个测插件内部的用例（插件源码里的函数内导入、插件
  selfcheck 依赖清单、插件不得引用已迁出的宿主模块）已从主仓 ``tests/unit/tools/``
  挪进插件包 ``tests/unit/plugin/``，随插件自己的测试一起跑（471 → 482）。
  它们此前靠"同级市场仓"猜插件位置，插件默认不装 ⇒ 整批 skip，等于从未执行。

- **发布说明重写**：新增「我该下载哪个文件」对照表、「怎么装（会发生什么）」
  （逐平台写清写注册表/系统目录的边界与卸载方式）、「从旧版本升级」
  （增量机制、3 版基线窗口、跨版本自动降级、用户数据不覆盖）。

### 测试

- ``test_update_delta_tool`` 新增基线清单文件名回退守卫；反向断言：删掉
  ``.unsigned.json`` 回退 ⇒ 红。
- ``test_plugin_optional_degradation`` 修一个顺序敏感缺陷：只清 ``table_io`` 包本体，
  子模块仍缓存在 ``sys.modules`` 里 ⇒ 重导入拿到已注册 ``.parquet`` 的旧模块。
  单独跑 3 passed、与其它文件一起跑 1 failed。现连子模块一起清。

## 1.2.3 - 2026-12-01

### 修复（均来自 1.2.2 便携包的实测反馈）

- **市场页空白、找不到市场**（两个叠加缺陷）
  1. 随包离线快照 ``market/`` 只有 ``catalog.json``、**没有 ``catalog.json.sig``**。
     ``fetch_catalog_verified()`` 取不到签名就 fail-closed 抛 ``PermissionError``，
     于是 ``bundled_catalog_dir: "market"`` 这条兜底**从设计上就不可能成功**。
     根因在 ``tools/market/sync_snapshot.py`` 的 ``SYNC_ITEMS`` 漏了这一项；
     而 ``check_release_integrity`` 当时也只查 ``catalog.json``、不查签名，
     两次机会都没拦住。
  2. 聚合路径的兜底源只有 ``../OmniCrawler-market``（开发态同级目录）。
     便携包用户机器上没有它 ⇒ 断网时「全部索引都不可用」。
     现把随包内置快照也作为兜底源（优先级最低，绝不抢占用户显式配置）。

- **登录会话页内容被压扁**
  该页 ``sizeHint`` 高 932px，而主窗口默认 760px、最小 520px：三块 GroupBox
  纵向堆叠后必然被压缩 —— 用户看到的就是「这个页面里非常挤」。整页包进
  ``QScrollArea``，矮窗口里按自然高度呈现并可滚动。不靠缩间距/缩字号迁就，
  那会把可读性往下压，与本仓无障碍方向相反。

- **多个页面的标题和正文一样大（文字挤作一团）**
  ``pageTitle`` / ``sectionSubtitle`` 这两个 objectName 被十余处页面使用，
  但样式只定义在 ``task_canvas.py`` 的**页面局部**样式表里。局部样式不外溢，
  于是除任务画布外每一页标题都退化成正文 14px。现提升到全局样式表，成为唯一真源 ——
  同名 objectName 必须对应同一层级，否则下次新增页面还会再漏一次。

- **点「管理源…」不弹窗，只提示「先保存配置」**
  市场源此前只能写进**项目配置**，没保存过项目就直接拒开。但市场源决定
  「去哪些仓库找插件」，与「某个任务抓什么站点」无关，属**应用级**配置。
  新增 ``services/app_market_sources``（落到 ``portable_data_root()`` 下的
  ``.omnicrawler/market-sources.yaml``），与项目级源合并：
  同 URL 以应用级为准，项目独有的源保留（老用户升级后不会突然少源）。
  没有项目配置时对话框照常打开、照常改源。

### 测试

- 新增 ``tests/unit/services/test_app_market_sources.py``：数据层（存/读/坏文件容错/
  合并语义）+ **装配层**（没有项目配置时对话框必须能开、能加源）。
  第一版只测叶子函数，把入口的「先保存项目」判断装回去仍然全绿 —— 已改成穿过真实对话框。
- 新增 ``tests/unit/tools/test_market_snapshot_signature.py``：
  ``SYNC_ITEMS`` 必须含签名，且仓库现存快照必须**真的验签通过**
  （文件存在 ≠ 能验过）。反向断言：去掉签名 ⇒ 红。
- ``test_plugin_market_sources`` 两条用例随行为反转（从「只提示」改为「必须开窗」）。
- ``test_release_integrity`` 夹具补 ``market/catalog.json.sig``（新增的必需数据件）。

### 维护者须知

- ``portable_data_root()`` 带 ``lru_cache``，且本仓根有 ``PORTABLE.flag`` ⇒
  真实运行态数据根**就是仓库根**。测试里只改环境变量会让用例写进仓库内真实数据根并
  互相串味（实测前一条写入的源被后一条读到）。隔离必须**替换函数本身**。

## 1.2.2 - 2026-11-30

### 修复

- **变更监控的数据目录跟着进程 cwd 走**（`ChangeDetector()` 的默认值）。
  相对路径按 cwd 解析 ⇒ 从仓库里跑测试时会在**仓库根**攒出 `baselines.json`
  （1.4 MB）+ `monitor.sqlite3`（2.9 MB），被 `.gitignore` 遮着没人发现；
  从不同目录启动应用则各存一份 ⇒ **换个位置启动，用户的监控规则/基线就"没了"**。
  默认值改为 `portable_data_root() / ".omnicrawler_monitor"`（与其它用户可写数据同一
  判断：跟着安装根走，不跟着 cwd 走）；GUI 侧确认回执用的 `MonitorStore` 同步修正。
  显式传 `data_dir=` 的调用方语义不变。
- **`mypy` 门禁包装器的兜底目录从不验证可写**。缓存目录不可写时它 `mkdtemp` 一个
  临时目录就当兜底，但**从不检查兜底本身可写**；在只读工作区 / 受限沙箱里兜底
  同样写不进去，mypy 仍抛 `sqlite3.OperationalError: unable to open database file`
  的 INTERNAL ERROR。读报告的人会同时看到「已改用临时目录」和一段崩溃栈，
  把环境限制误判成代码缺陷 —— 比不包装更误导。现两处都探，都不可写时按本仓
  「门禁自述跳过」约定（退出码 77 + 末行原因）如实记为跳过。
- **测试洁净度守卫看不见 `.omnicrawler_monitor/` 这类残留**。它只认「landlock 编译
  目录」与「根目录 `tmp*`」两种被忽略形态；新增第三种形态，并把上面那个真实的
  4 MB 残留纳入判据。
- **发布收尾漏了 `schemas/sdk-public-api.json` 的 `application_version`**，
  于是**每次发布都会留下一条红门禁**：`check_sdk_api`（static 集合内）报
  `SDK contract drift for application_version: expected '1.2.1', got '1.2.2'`。
  它让「发布后 static 全绿」这个交付前提不成立，而红的原因只是上一次发布少走一步。
  `tools/releasing/post_bump_steps.py` 补上这一步（只改 `application_version`，
  不碰与发布版本无关的 `sdk_version`），并把它加进 `--check-current` 的判据 ——
  以后漂移会在门禁里直接可见，而不是等下一次发布才暴露。


### 测试

- 新增 `tests/unit/tools/test_mypy_runner_fallback.py`：把「兜底不可写必须自述跳过」
  「兜底可写不得跳过、且必须把 `--cache-dir` 真的传给 mypy」做成行为级断言。
- `tests/unit/test_change_detector.py` 新增装配层守卫：不 monkeypatch 任何东西，
  直接构造 `ChangeDetector()` 并断言 `_data_dir` 是绝对路径（第一版只测叶子函数，
  反向断言装回缺陷后仍然全绿 —— 已改成会真的红）。
- 三条新守卫均做过反向断言（装回缺口 ⇒ 红 ⇒ 字节级还原 ⇒ 绿）。

### 测试基础设施（环境问题不再伪装成代码缺陷）

- `tests/unit/tools/test_component_market.py` 的验签失败用例把临时目录写在 `tests/` 下：
  只读工作区里 `mkdir` 直接 PermissionError，这条判据在最需要它的环境里跑不起来，
  且异常路径会在仓库里留残留。改落 `tmp_path`。
- `tests/unit/tools/test_release_asset_pruning.py` 的 `_find_bash()` 只判断**路径存在**。
  受限沙箱里 `bash.exe` 在、但一跑就崩（`couldn't create signal pipe, Win32 error 5`），
  于是「零产出分支必须 exit 1」看起来像脚本坏了。改为**真跑一次** `exit 0` 才算可用。
- `tests/unit/plugin/test_unix_os_sandbox.py` 与
  `tests/unit/runtime/test_worker_orphan_watchdog.py` 补上环境能力前置判断
  （可写临时根 / 能真的 `accept` 命名管道）；缺能力时 **skip 并写明原因**，
  不再把宿主限制记成代码缺陷。

## 1.2.1 - 2026-11-29

### 新增

- **Linux GPG 发布签名已启用**：`SHA256SUMS.txt` 现在附带 detached 签名
  `SHA256SUMS.txt.sig`，公钥随仓库提供（`keys/release-signing.pub.asc`），
  指纹与验证步骤见 `docs/SIGNING.md`。

### 变更

- **发布资产从 20 个收敛到 14 个**：三份分平台 `SHA256SUMS-<platform>.txt`
  合并为一份 `SHA256SUMS.txt`（覆盖全部发布资产）；`artifact-size-report-*.json`
  与 `portable-smoke-*.json` 属 CI 证据，移出发布集（仍保留在 Actions artifacts）。
- 发布说明重写：逐项说明每个资产是干什么的，不再让用户面对九个看不懂的 json。

### 修复

- 签名 glob 写成 `SHA256SUMS-*.txt`（带横杠），与合并后的 `SHA256SUMS.txt`
  **一个都匹配不到** —— 配了 secret 也不会产出任何签名。
- 发布说明脚本在 `set -euo pipefail` 下引用了尚未赋值的 `SIG_SIGNED`，
  会以 `unbound variable` 中止，整个发布流程卡在最后一步。
- `generate_checksums` 的覆盖率检查命中第一个平台就 `break`，聚合目录下
  Windows 的存在会掩盖 Linux/macOS 的缺失。
- `SKIPPED-<platform>.txt` 曾被写入校验清单，用户会照着哈希一个下不到的文件。
- `SHA256SUMS-linux.txt` 的核对示例写死了 Windows 包名，照抄必然「文件不存在」。
- 工作流行尾守卫判据错误：比较工作区行数与 `HEAD` blob 行数，任何合法编辑都会
  让它变红。改为直接检测孤立 `\r` 与 `\r\r\n` 字节指纹，并补正面验证。

## 1.2.0 - 2026-11-28

### 变更

### 新增

- **插件界面扩展**：声明式视图新增 `preferred_zone: main`（贡献中央整页）与
  `surface.foreground.*` 前景层能力；插件页现在也会出现在 Ctrl+K 命令面板里。
- **插件生态闭环**：新增 `requires_components` 字段与 `theme.apply` 能力，
  `plugins audit` 补上沙箱子进程**实跑**探测，组件能力需求接进运行前预检。
- **上手引导**：新增 `omnicrawler tutorial`（10 步教程 + 可生成离线练习工作区）。
- **本地文件源**：`source.kind: file` 现在能直接按 `local_files` 工作，
  并新增首个对应模板 `generic/local-files`。
- **站点识别**：内嵌 SSR 数据、JSON-LD ItemList、站点声明 sitemap 三类信号
  现在都能被识别并给出免渲染建议；新增 `generic/ssr-embedded-data` 模板。

### 性能

- 抓取：HTTP 连接复用（keep-alive）使 10 页任务从 14.0s 降到 3.7s；
  同一页 HTML 只解析一次，单页 CPU 降 3.6 倍。
- 导出：xlsx 改用流式写出（8.19x）、CSV 去掉中间层（1.4x）、
  质量报告与证据查找不再重复解析同一行 JSON。
- 启动：CLI `--help`、`status`、`capabilities` 与 GUI 冷启动大幅缩短；
  校验器、抽取引擎、benchmark 等重模块改为按调用点惰性导入。
- 状态库：为 responses / stage_checkpoints / 复核计数补索引，
  抓 5 万页时每页省 13ms，复核统计快 300 倍。
- 界面：结果表翻页改字节偏移 seek（第 100 页 106.7ms → 3.9ms）、
  可执行文件探测与选择器编译加缓存。

### 修复

- **配置校验前置**：JSONPath、CSS 选择器、正则、XPath 的语法错误现在都在
  `validate` 阶段报出并点名具体字段，而不是等到采集/链接发现时才失败；
  正则语法错此前全程静默、字段恒为空。
- **静默失败清理**：运行诊断此前恒返回空、契约 1 审批绕过完全静默、
  keep-alive 路径不跟随重定向且不携带 cookie、记录 ID 撞车导致数据丢失。
- **站点识别**：修正「散文里提到某框架」「导航搜索框」「文档提到 application/json」
  等多处误判，网页类型与模板推荐不再把用户引向错误路径。
- **自然语言需求**：字段别名、后缀回退、裸域名与动作词处理的多处缺口，
  错误信息现在列出页面上真实存在的字段。
- **界面**：插件面板尺寸上限收紧（此前两个面板可把主窗口撑到 2332px）、
  导航页补齐无障碍名、草稿恢复失败与多处静默降级现在留痕。
- **跨平台**：修正随宿主平台漂移的判据与测试假设，三平台 CI 恢复稳定。

### 工程质量

- 新增多道门禁：权限/能力白名单跨仓同集合、能力表 ⇄ 文档双向一致、
  声明式界面副作用通道与文档一致、组件 provides 域前缀归属、
  本地工具链版本同步。
- `tools/qa/` 补上内存快照与 CLI JSON 覆盖度体检；反向断言与测试洁净度检查
  成为常规流程。
- 文档同步：插件契约补充「声明式界面不是安全边界」的完整说明。

## 1.1.1 - 2026-11-23

### 变更

市场扩充（33 条目）+ CLI help 全覆盖 + 覆盖与门禁

## 1.1.0 - 2026-11-23

### 变更

工程化收尾：发布管线打通、内循环提速、8 个模块补测、10 个市场条目就绪

## 1.0.29 - 2026-11-20

### 变更

### 修复

- fix(components): **组件子进程不得继承宿主的 LD_LIBRARY_PATH**。
  v1.0.28 的 run 阶段 `exit 1`，真正的错误是
  `cat: .../_internal/libsystemd.so.0: version LIBSYSTEMD_254 not found`。
  冻结包里该变量指向包内 `_internal/`（PyInstaller 收集的系统库），
  组件子进程是**真正的 python 解释器**，继承后它启动的任何子命令都会
  先命中包内旧版库。改为只给组件自己的 site-packages 及常见原生库目录。
- test: 守卫 —— 模拟冻结包环境，断言宿主库路径不进子进程、组件
  site-packages 在里面。

### 为什么这条难查

`内置 Tesseract 缺失` 是**无害告警**（Standard 本来就不带），它出现在
`exit code 1` 之后，看起来像失败原因；真正的错误是子命令的 stderr。
前面几轮加的完整输出 + 分级上报才把它捞出来。

## 1.0.28 - 2026-11-20

### 变更

### 修复

- fix(market): **修正 linux 架构错选**。真实 CI 报
  `ModuleNotFoundError: No module named 'bidi.bidi'` —— 表面像缺包，
  实为 `python-bidi` 选中的是 `manylinux_2_17_aarch64` 轮子，
  x86_64 runner 加载不了那个 `.so`，Python 只能报「子模块不存在」。
  同时修正 `shapely` 的同类问题，并把 `paddlepaddle` 的 macOS 条目统一到 x86_64。
- test: 新增架构守卫 —— linux 必须 `manylinux` + `x86_64`（禁 `aarch64`）、
  windows 必须 `win_amd64`、macos 必须 `macosx`、任何平台禁 `cp313t`
  （自由线程构建，普通解释器加载不了）。

### 说明

这条报错很容易看错方向：`No module named 'bidi.bidi'` 像是「少装了包」，
实际是「装错了架构」。守卫把「平台名对了但架构不对」这种情形单独判红。

## 1.0.27 - 2026-11-20

### 变更

### 修复

- feat(market): **ocr-paddle 依赖闭包收口**（105 个构件，三平台各 69-70 个）。
  上一轮闭包算法漏了带 marker 的依赖（`annotated-types` 等）。修正后重算，
  仍缺 12 个并全部补齐：aiohappyeyeballs / aiosignal / annotated-types / anyio /
  attrs / bce-python-sdk / certifi / cffi / charset-normalizer，以及
  async-timeout / exceptiongroup / tomli（旧版 Python 的条件依赖，一并纳入以求完整）。
  **闭包缺口现在为 0。**

### 说明

这条链路暴露的问题很集中：**配料表漏项**不会在安装时暴露，
只在 import 时才炸 —— 所以每轮 CI 只能发现一个。
这轮把「缺哪个补哪个」换成「按 PyPI 元数据算闭包 + 守卫断言」，
本地先判红，不再靠 CI 试错。

## 1.0.26 - 2026-11-20

### 变更

### 修复

- feat(market): **ocr-paddle 补齐依赖闭包的其余 41 个包**（共 91 个构件，三平台各 57-58 个）。
  逐轮 `ModuleNotFoundError` 太慢（paddlex → colorlog → urllib3 …），
  改为从 PyPI 元数据**递归算出完整依赖闭包**，一次性补齐
  click/colorama/crc32c/cryptography/frozenlist/fsspec/future/h11/hf-xet/
  httpcore2/httpx2/idna/modelscope-hub/multidict/propcache/psutil/pycparser/
  pycryptodome/pydantic-core/python-dateutil/setuptools/six/tqdm/truststore/
  typing-inspection/tzdata/urllib3/wcwidth/yarl 等。
- fix(market): **psutil 必须用 abi3 轮子**。7.2.2 的 `cp313` 轮子只有 `cp313t`
  （自由线程构建，普通 cp313 解释器加载不了），改用 `cp36-abi3` / `cp37-abi3`。

### 说明

这轮的目标是**一次收口**：把「跑一次 CI 才发现一个缺包」的循环打断。
依赖闭包算法 + 守卫断言「配方覆盖 paddleocr 的全部硬依赖」，
以后再漏包会先在本地判红。

## 1.0.25 - 2026-11-20

### 变更

### 修复

- feat(market): **ocr-paddle 补齐 paddlex 的全部必装依赖**（50 个构件，三平台各 28 个）。
  真实 CI 反复报 ModuleNotFoundError：先是 `paddlex`，补完又缺 `colorlog` ——
  与其一轮一个，这里按 PyPI 元数据把 paddlex 3.7.2 的**全部无 extra 必装依赖**一次展开：
  aistudio-sdk / chardet / colorlog / filelock / huggingface-hub / modelscope /
  numpy / packaging / pillow / ruamel.yaml / ujson。同时把 paddlex 升到 3.7.2
  并移除旧的 3.7.0（两份同名包会互相覆盖）。
- test: 守卫的必需依赖清单同步扩充；包名归一化同时处理 `-` / `.` / `_`
  （`ruamel.yaml` 在 wheel 文件名里写作 `ruamel_yaml`）。

### 进展

v1.0.24 已确认：三平台构建全绿、两组件都装上、入口已存在、
`paddlex` 可 import —— 只剩传递依赖缺失。本轮补全后应能真正跑通。

## 1.0.24 - 2026-11-20

### 变更

### 修复

- fix(components): **多个构件解到同一目录必须合并**。`extract_artifact` 原在目标
  已存在时 `rmtree(target)` 再 `replace()`，而 ocr-paddle 的 17 个 wheel
  **全部** `extract_to: site-packages` —— 每解一个就把整目录删掉重建，
  最后只剩最后一个构件（pandas），`paddleocr/` 与 `paddlex/` 全丢，
  于是报「组件入口不存在：site-packages/paddleocr/__init__.py」。
  改为合并语义（同名目录 copytree、同名文件后写覆盖、不同路径各自保留），
  与 pip 解 wheel 一致。暂存区的原子性未变：失败仍不会写进目标目录。
- test: 真实装配两个构件到同一目录，断言两者内容都在、且 component.json
  覆盖合并后的全部文件。

### 进展

依赖链补齐后 `paddlex` 问题已解决，本轮修完落盘语义后
`ocr-paddle` 应能真正跑通。

## 1.0.23 - 2026-11-20

### 变更

### 修复

- feat(market): **ocr-paddle 补齐 paddleocr 的完整硬依赖链**（33 个构件）。
  真实 CI 报 `[import_component] ModuleNotFoundError: No module named 'paddlex'`
  —— `paddleocr 3.7.0` 的 requires_dist 是 `paddlex[ocr-core]<3.8.0,>=3.7.0`，
  而配方只声明了 paddlepaddle + paddleocr。补齐 paddlex 及其 ocr-core 的全部依赖
  （opencv-contrib-python / pyclipper / pypdfium2 / python-bidi / shapely /
  imagesize / pandas / prettytable / py-cpuinfo / pydantic + pyyaml / requests /
  aiohttp / typing-extensions），三平台各 17 个构件。
- test: 2 条守卫 —— 配方必须覆盖 paddleocr 硬依赖；wheel 必须能在 cp313 上加载
  （防选到 cp310/cp311，平台对了 ABI 不对照样炸）。

### 诊断链回顾

这一轮拿到确切错误，靠的是前几轮把诊断一层层修通：
v1.0.17 加「退出码 + argv」→ v1.0.21 加「完整 stdout/stderr + 分级上报」
→ v1.0.22 改为「从 stdout 的 JSON 取 stage/error」。

## 1.0.22 - 2026-11-19

### 变更

### 修复（诊断）

- fix(components): **worker 自报的错误从 stdout 取**。worker 失败时会在 stdout
  打 `{ok:false, stage, error}`，而 `component_runner` 只读 stderr ——
  于是真实错误被 `内置 Tesseract 缺失` 这类无关告警淹没（CI 上
  「退出码 1」后面跟的全是告警）。现在优先取 stdout 的 `stage` + `error`，
  取不到才退回 stderr。`stage` 直接说明炸在 `import_component` 还是 `backend`。
- test: 3 条守卫（能取错误 / 成功 JSON 不算错 / 非 JSON 退回空串）。

### 进展（v1.0.21 已确认宿主侧全绿）

`已校验文件：79 个`、组件目录与入口都正确 —— 装配 → 哈希校验 → worker 启动全链路通了，
失败发生在组件子进程内部。本轮修完错误提取后应能直接看到是哪一步。

## 1.0.21 - 2026-11-19

### 变更

### 改进（诊断）

- feat(portable): 组件失败时用 `::group::` 打**完整 stdout/stderr**（各 4 KB）；
  错误详情额外滤掉『内置 Tesseract/ChromeDriver 缺失』这类告警行 ——
  它们来自子进程启动时的 runtime_paths 初始化，Standard 本来就不带，
  是**告警不是失败原因**，却把真实错误挤在了窗口外。
- feat(components): worker **分级上报** —— `result` 带 `stage`
  （`import_component` / `backend`）与 `error`（异常类型 + 消息），
  不再只报一句『退出码 1』。

### 进展

v1.0.20：三平台构建全绿（含 macOS），两个组件都装上，
`tesseract-chi-sim` 跑通，`ocr-paddle` 的 worker **已能启动执行**，
卡在后端探针 —— 本轮加强诊断以定位具体是哪一步。

## 1.0.20 - 2026-11-19

### 变更

### 修复

- fix(components): **paddle 适配器只验组件自身依赖，不查整机运行时**。
  v1.0.19 的 worker 已正常启动（能打出组件名与退出码），失败在
  `内置 Tesseract 缺失` / `内置 ChromeDriver 缺失` —— 因为调了
  `paddle.utils.run_check()`，那函数检查的是**整机运行时**，而 Standard
  本来就不带这两个。改为取 `paddle.Tensor`（C 扩展类型）验证原生库加载，
  符号冲突 / 缺 DLL / ABI 不匹配都会在这步炸。
- test: 守卫禁止适配器出现 `run_check()`。

### 进展（v1.0.19 已确认）

三平台构建全部成功（含 macOS —— 符号链接记录修复生效）；
两个市场组件**都装上**；worker 子进程**能正常启动并执行**。
本轮修完适配器判据后，`ocr-paddle` 应能真正跑通。

## 1.0.19 - 2026-11-19

### 变更

### 修复

- fix(runtime): **清单按文件系统真实形态记录符号链接**。`create_runtime_manifest`
  用 `path.stat()`（跟随链接）记录大小，而 `tar` 打包后解压出来的是链接本身
  ⇒ verify 必然报 `size mismatch`。Python 3.13 的 macOS framework 链接比 3.12 更多，
  升级后一次性全暴露（几十条 `.dylib` + `python3.13` + `playwright/driver/node`）。
  新增 `_entry_for()` 让 create 与 verify **共用同一口径**：
  symlink 记 `链接目标字符串`的哈希与长度，普通文件记内容哈希与大小。
- fix(gates): 归档 symlink 判据从「一律禁止」收窄为「只允许 `.app/Contents/` 之下」。
  macOS `.app` 的约定就是用 symlink 表达版本化文件，一律禁止等于 macOS 永远发不出去。
- test(core): 4 条守卫，含「create/verify 同口径」与「链接目标变化必须判 corrupt」。

### 本机限制

Windows 不允许创建符号链接（WinError 1314），守卫用 monkeypatch 模拟；
真实 macOS 行为只能由 CI 产物体检覆盖。

## 1.0.18 - 2026-11-19

### 变更

### 修复

- fix(components): **冻结包里不能用 `python -m`**。worker 原用
  `[sys.executable, "-m", "omnicrawler.services.component_worker"]` 启动，
  而冻结包的 `sys.executable` 是宿主 exe 本身 —— 命令变成
  `omnicrawler-cli -m ...`，CLI 不认识 `-m`，argparse 报 `invalid choice`，
  子进程根本没起来（CI 日志里那串子命令列表就是它的提示）。
- feat(cli): 新增内部 dispatch 命令 `__component_worker__` / `__runtime_worker__`，
  **不进 subparsers**（`--help` 看不到），在 argparse 之前拦截并直接执行模块 main()。
- fix(runtime): `execution_backend` 的同类缺陷 —— 没有 `omnicrawler-worker.exe`
  时原本退回 `python -m`，已补内部 dispatch 回退。

### 架构约束

`services` 层不得依赖 `cli`（第一版直接 import 常量导致环预算 66 > 65 被门禁拦下），
改为两侧各写同名常量 + 守卫钉住同值。

### 验证

本机端到端（装配 → worker → import）退出码 0；静态门禁 31 通过；
架构门禁 edges 63 / 预算 65。

## 1.0.17 - 2026-11-19

### 变更

### 修复（诊断）

- feat(portable): 组件 run 失败时打印**退出码与完整 argv**。前几轮把日志行滤掉之后，
  日志里仍只剩被截断的 argparse 子命令列表，看不出失败在宿主 CLI 还是组件子进程。

### 当前状态

三平台构建在 Python 3.13 下持续全绿；两个市场组件都装上；
`tesseract-chi-sim`（数据组件）跑通；`ocr-paddle` 的 run 阶段仍失败但原因未明。
本轮继续加强诊断以拿到真实错误。

## 1.0.16 - 2026-11-19

### 变更

### 修复（诊断信息）

- fix(portable): 组件目录从 **stdout 与 stderr 两处**找。CLI 的 `安装到：<path>`
  会随日志进 stderr，只读 stdout 会报「摘要 path=None」但日志里明明有那一行。
- fix(portable): 错误详情过滤**只认带模块名的 Python logging 行**
  （`WARNING omnicrawler` / `INFO omnicrawler`）。裸 `ERROR:` 保留 ——
  它很可能就是业务错误本身（第一版把 `ERROR:` 也滤了，`_tail` 返回空串）。
- feat(portable): 找不到组件目录时附带安装输出尾部 300 字符。

### 说明

上一版 v1.0.15 三平台构建全绿、两个组件都装上，卡在 run 阶段但日志看不出原因
（只显示 argparse 的子命令列表）。本轮修的是诊断链路 —— 下次 CI 会把真实错误打出来。
本机端到端（造 zip 构件 → 装配 → worker import）已通过。

## 1.0.15 - 2026-11-19

### 变更

### 修复

- feat(components): **Wheel-Pack 改由宿主 worker 执行**。`run_component` 原本执行
  `python <entry路径>`，要求 entry 是可执行脚本；而 `ocr-paddle` 的 entry 是
  `paddleocr/__init__.py`（被 import 的库入口），直接跑会触发它自己的命令行解析。
  组件不该自带脚本（`asset_trust` 铁律：recipe 来自市场，允许下发脚本等于允许第三方
  代码执行），所以把「怎么执行」固定在宿主：组件只贡献库，worker 负责 import。
  新增 `services/component_worker.py`，含 `generic` / `paddle` 两个适配器与越界路径拒绝。
- fix(portable): 错误详情提取先**滤掉日志行**再取末尾。CLI 启动会打两条日志，
  400 字符窗口被吃光，CI 上只看到截断的 argparse 列表。

### 本机已验证

端到端跑通：造 zip 构件 → 装配 → 校验 2 个文件 → worker import 组件模块 → 返回 JSON，
退出码 0。这是本机第一次验到「装配后能执行」。


## 1.0.14 - 2026-11-19

### 变更

### 修复

- fix(components): **`component.json` 必须声明每个文件的 sha256**。
  `verify_component_files()` 在每次启动前按清单重算哈希（不信任「装配时校验过」），
  而装配器上一版只写了 name/version/engine ⇒ 一 run 就报
  「component.json 未声明任何文件，拒绝加载」。现在装配阶段为每个文件算 sha256 写入。

### 进展

v1.0.13 已确认：Python 3.13 下三平台构建全部成功（含 macOS，PYI-5670 未复现）；
两个市场组件**都装上**，`tesseract-chi-sim`（纯数据语言包）跑通。
本轮修完 `files` 清单后，Wheel-Pack 组件（ocr-paddle）应能真正跑起来。


## 1.0.13 - 2026-11-19

### 变更

### 修复

- fix(components): **装配器补齐运行期元数据**。`build_wheelpack_spec()` 需要
  `component.json` 与 `entry.json`，而装配器只产出 `site-packages/` ——
  任何 `runner=worker-wheelpack` 的组件都是「装得上、跑不了」。现在在装配阶段三
  补齐这两个**声明文件**（JSON，非脚本），且只在 `entry.path` 不指向构件自带文件时
  生成、要求 `runner=worker-wheelpack`。
- fix(portable): **纯数据组件不再走 `components run`**。`tesseract-chi-sim` 是
  语言包、装好即完成，没有可执行入口；验证脚本对它会误报「缺少 site-packages」。
  现在只有声明了 `entry.runner` 的组件才 run。
- feat(market): `ocr-paddle` 声明 `entry.module`（入口在 site-packages 内的位置）。

### 验证

三平台构建已在 Python 3.13 下全部成功（含 macOS，PYI-5670 未复现）。
本轮修复需再一次 CI 实证 `components run` 真正跑通。

## 1.0.12 - 2026-11-19

### 变更

### 变更

- feat(build): **构建与发布基线升到 Python 3.13**。此前 CI 用 3.12、开发环境 3.13，
  导致组件 ABI 对不上（冻结包是 cp312，而 `ocr-paddle` 配方声明 cp313，
  v1.0.11 真实 CI 报的 `需要 ['cp313']，当前 cp312` 是**正确拒绝**）。
- 同步改动：`BUILD_PYTHON_VERSION` / `requires-python` / `uv.lock` /
  三个构建脚本的版本门槛 / 两个安装脚本 / 五个质量工作流的 12 处 `\"3.12\"` /
  `README` 与 `docs/SUPPORT_MATRIX.md` 的支持版本声明。

### 验证边界

本机已验证：静态门禁 32 通过、文档一致性、锁一致性、ruff 全树。
**只能由 CI 验证**：三平台 PyInstaller 在 3.13 下是否成功；**macOS 是否真的
没有 PYI-5670 回归**（历史上 python@3.13 曾失败，但查证后两条根因均已不成立：
spec 结构已改为 COLLECT→BUNDLE、PYI-5670 是 PyInstaller 6.15 的回归而已锁 6.21.0）。
脚本保留了 python@3.12 回退候选，若 macOS 仍失败可一处改回。

## 1.0.11 - 2026-11-19

### 变更

### 新增

- feat(components): **recipe 支持按平台选构件**。artifact 新增可选 `platforms`
  字段（缺省 = 全平台通用）。一份配方可给三平台各配不同轮子 ——
  `ocr-paddle` 补齐 windows/linux/macos 三个 wheel（真实 sha256 逐个从 PyPI 取）。
  校验要求「每个声明平台至少有一个**平台专属**构件」，防止纯 Python 通用包
  掩盖缺平台二进制的真相。

### 修复

- fix(components): `tesseract-chi-sim` 的 `platforms` 原写成 `darwin`
  （`sys.platform` 的取值），而 `current_platform()` 返回 `macos`
  ⇒ macOS 上永远装不上。改为 `macos`，并加 canonical 拼写守卫。
- fix(portable): 验证脚本按 `install-recipe` 摘要的 `path` 字段取组件目录，
  不再按 `release_root/components/<id>` 猜（实际落点是
  `portable_data_root()/components/<id>-<version>`）。同时加平台跳过：
  组件不支持本机平台时进 skipped 并打印原因。

## 1.0.10 - 2026-11-19

### 变更

### 修复

- fix(ci): **校验和生成器不再要求 Full 产物**。`generate_checksums.py` 的
  `_PLATFORM_REQUIRED` 每平台列了 Standard + Full 两件，删掉 Full 构建后
  必然缺一件 —— 真实 CI 在「生成 SBOM 与校验和」步 `exit code 2`，
  日志报「以下类型的发行物未包含：...Linux-Portable-Full.tar.xz」。
  改为只要求 Standard。
- test(tools): 新增守卫 —— 校验和生成器不得再出现 `Portable-Full`。

说明：`generate_release_info.py` 与 `check_release_integrity.py` 里的
`Full` 是**按 edition 参数分支**的通用逻辑，不是必须存在 Full 产物，保留不动。

## 1.0.9 - 2026-11-19

### 变更

### 修复

- fix(ci): **体积预算门禁不再要求 Full 产物**。`check_artifact_budget.py` 硬编码了
  `for edition in ("Standard", "Full")`，无条件要求两个 edition 都存在 ——
  删掉 Full 构建后每个平台都报 `missing <platform> Full portable artifact`。
  改为按**预算表声明**遍历；同时从 `artifact-budgets.json` 移除 Full 条目
  （两处不改任一处都会红）。
- test(tools): 新增 2 条守卫 —— 预算表不得声明 Full；门禁不得硬编码 edition 列表。

## 1.0.8 - 2026-11-19

### 变更

### 变更

- refactor(release): **不再构建 Full 大号冻结包**（维护者 2026-11-19 裁定）。
  它每平台多跑一轮 PyInstaller（Linux 实测多约 40 分钟），且它证明的
  「所有重依赖共存于同一冻结包」并非用户路径 —— 用户拿到的是
  **Standard + 按需装组件**。
- feat(portable): 新增 `verify_standard_components.py` —— 在真实 Standard 产物上
  逐个 `install-recipe --download` 再逐个 `components run`，失败指名组件与阶段。
  取代原先「比两份能力 JSON」的对账：**比数字只能证明声明齐了，与装完能用不是一回事**。
- fix(components): **ABI 判定把列表当字符串比**。`python_abi` 是列表
  `["cp313"]`，`str()` 后成 `"['cp313']"` 与 `"cp313"` 永不相等，
  导致任何声明 ABI 的配方都装不上（包括完全匹配）。改为集合成员判定，
  兼容列表/元组/单字符串三种写法。
- fix(market): `SYNC_ITEMS` 加入 `components`；递归镜像不再按它过滤
  —— 否则组件子目录会被建成空壳。
- docs: `PORTABLE_PACKAGING.md` 的「停发不停建」章节改写为「只构建 Standard」。

### 说明

v1.0.5 起三平台构建全绿；v1.0.6 修掉收集脚本的 ModuleNotFoundError；
v1.0.7 修掉 ABI 比较缺陷。本次 1.0.8 是「不再构建 Full」的收口版本。

## 1.0.7 - 2026-11-19

### 变更

### 修复

- fix(ci): **等价性对账前真的把组件装齐**。v1.0.6 三平台构建全绿，但对账拿**裸 Standard**
  和 Full 比，报 11 项缺口 —— 方向反了：**Full 才是「全装齐」的基准，Standard 天然不装齐**
  （内置 Chromium + 轻量文档库，OCR/重型能力按需装组件）。
- fix(market): `SYNC_ITEMS` 加入 `components`，市场快照开始带组件 recipe
  （只有声明，两个组件合计 4.8 KB）。
- fix(market): 递归镜像不再按 `SYNC_ITEMS` 过滤 —— 否则 `components/ocr-paddle/`
  会被建成空壳（目录有、recipe.json 没进）。
- feat(portable): 新增 `install_standard_components.py`，从市场快照读全部组件条目
  并逐个 `install-recipe --download`；空列表/缺 catalog/缺 recipe 分别显式报错。
- test(tools): 新增 7 条守卫，含「SYNC_ITEMS 必须含 components」与
  「递归镜像不得过滤」两条直接测代码的判据。

## 1.0.6 - 2026-11-19

### 变更

### 修复

- fix(portable): **能力报告收集脚本改为按文件路径加载兄弟模块**。v1.0.5 三平台构建全部成功，
  但便携冒烟三平台全部失败于 `ModuleNotFoundError: No module named 'tools'` ——
  CI 直接执行 `python tools/portable/collect_capability_reports.py` 时
  `sys.path[0]` 是 `tools/portable/`，仓库根不在路径上，`from tools.child_env import`
  必然失败（本地有 `PYTHONPATH=src` 所以全绿）。
- test(tools): 新增 3 条守卫——清空 `PYTHONPATH` 后子进程直接执行（行为判据）、
  源码禁止 `from tools.` 写法（静态判据）、`env=_utf8_env()` 不得丢失。

## 1.0.5 - 2026-11-19

### 变更

### 修复

- fix(build): **Windows PowerShell 脚本加 UTF-8 BOM**。`tools/prepare_windows_runtime.ps1`
  含 663 处中文却无 BOM，Windows PowerShell 5.1 按系统 ANSI 读取，UTF-8 中文字节
  被解成乱码，连带破坏反引号转义，在第 65 行的 throw 字符串处报解析错误。
- fix(build): **补 `packaging/prepare_{linux,macos}_runtime.sh` 的 3 处失效工具路径**。
  上一版只修了根目录 `build_*` 脚本，漏了 `packaging/` 下的运行时准备脚本 ——
  它们同样调用 `tools/*.py`。Linux 构建因此在
  `can't open file 'tools/download_and_smoke_test.py'` 处失败。
- test(tools): `test_build_script_tool_paths.py` 扩展到 5 个入口脚本（12 条），
  并修正三处判据：正则断言改为 `(?<!\\w)`（`/` 前缀不能被排除）、
  跳过注释行、阈值按各脚本实测调用数确定（`prepare_macos_runtime.sh` 只调 1 个）。

### 说明

v1.0.3 / v1.0.4 的 tag 都指向构建失败的提交，故发 1.0.5。

## 1.0.4 - 2026-11-19

### 变更

### 修复

- fix(build): **修正 Linux/macOS 构建脚本里 13 处失效的工具路径**。`e32d58ff`
  把工具脚本按职责域拆进 `tools/{gates,builders,releasing,portable}/` 时只同步了
  `build_windows.ps1`，两个 shell 脚本仍指向旧位置 —— 真实 CI 上 Linux 与 macOS
  构建都在 `can't open file 'tools/check_portable_doc_manifest.py'` 处 exit 2。
  修正后三平台脚本的 `tools/*.py` 引用缺失归零。
- test(tools): 新增 `test_build_script_tool_paths.py`（8 条）——三个构建脚本里
  出现的每个 `tools/*.py` 引用都必须真实存在；含反向断言与「扫到 0 个引用判红」
  防空集假通过。**边界如实写进 docstring**：它验证路径存在，不验证参数正确。

### 说明

v1.0.3 的 tag 指向一个 Linux/macOS 构建失败的提交，故发 1.0.4 而不是重打 tag。

## 1.0.3 - 2026-11-19

### 变更

### 新增

- feat(browser): **浏览器内核可替换**——新增 `fetching/browser_launch.py` 的
  `BrowserRuntimeSpec` 与 `resolve_browser_runtime()`，把原先散在三处的
  Chromium 硬编码收口成一处解析。引擎专属启动参数不再泄漏到 Firefox/WebKit
  （`launch_args` 只按 `engine_family` 生成），画布与登录会话页都能选内核。
- feat(session): **登录态记录录制时的浏览器内核**——`SessionSummary` 新增
  `engine_family`（默认空串而非 chromium），`capture()` 把它写进快照的
  `_omnicrawler` 命名空间；跨内核复用会话时界面明确说明原因。
- feat(components): **Wheel-Pack 重型组件可在隔离子进程里运行**——新增
  `services/component_runner.py`（`omnicrawler components run`）。三条安全边界：
  零 pip/零安装脚本、**每次启动前重算文件哈希**（不信任「上次校验过」）、
  只在子进程内改 `sys.path`。市场配方 `ocr-paddle` 以 1141 字节声明拉取
  100.1 MB 运行时，ABI 按实际解释器填 `cp313`。
- feat(market): **市场三栏共享多源聚合**——`aggregate_catalogs()` 此前只覆盖
  插件与模板，组件栏即使配了镜像源也永远看不到组件。修后三栏同语义：
  逐源独立验签、失败可见、全部失败才算整体失败、本地目录作最后兜底源。
- feat(market): **索引新鲜度展示**——各源 `generated_at` / `sequence` 进入聚合
  报告，界面区分 `fresh`（≤12h）/ `aging`（12–24h）/ `stale`（>24h）/ `unknown`
  （无法解析或**时间在未来**）。后者按异常处理而非「非常新鲜」，因为那恰好是
  旧签名重放的信号。
- feat(market): **四类下载通道声明化**——`gui/views/download_channels.py` 把
  市场索引 / Python 轮子 / 浏览器 CDN / 模型上游收成一份声明，界面只渲染。
  镜像名单从既有 `mirror_presets`、`model_download` 读取，不重复维护。
- feat(release): **停发不停建**——对外只发 Standard，Full 继续在 CI 里构建并跑通
  冒烟（产物留在 Actions artifacts），作为 PyInstaller 冻结兼容性的回归基准。
  排除发生在资产挂载阶段，不动构建步骤。
- feat(release): **Standard 全装齐 ↔ Full 能力等价性对账**——新增
  `tools/portable/{collect_capability_reports,standard_equivalence}.py`，
  有缺口则阻断发布。判据覆盖 `standard`/`full`/`optional` 三段**以及顶层
  `native` 段**（`chromium`/`selenium_driver`/`tesseract`/`paddle_models`
  —— 正是 Full 相对 Standard 多出来的核心能力）。
- feat(gates): **采集质量基准接入 CI**——`tools/benchmarks/benchmark_quality.py`
  进入 `static` 集合，`test` 作业执行并写 JSON 报告。判据是 4 个内置任务全部
  满足精确交付契约（完整、准确、来源匹配、无多余无重复）。

### 安全

- **换源提示只对网络类失败开放**——新增 `services/mirror_failure_policy.py`。
  连接失败 / DNS / TLS 超时 / HTTP 5xx 可以建议换镜像；**签名校验失败、哈希不符、
  `sequence` 回退、ABI 不兼容一律阻断且绝不提示换源**——换源只会绕过校验。
  混合失败时安全类优先：只要一条是安全类，整体就不提示。
- **模型绝不进 recipe**——`paddle_models` 等权重严禁出现在 `recipe.json` 里。
  上游不提供模型文件的内容哈希，伪造一个会让「看起来验过了」比「没验」更危险。
  模型继续走 `services/model_download.py` 的四源直拉。

### 文档

- `docs/PORTABLE_PACKAGING.md` 新增「发行规则：对外只发 Standard」——两张表对比
  Release/CI/产物去向，说明为什么 Full 不删、排除发生在哪一步。
- `docs/COMPONENTS.md` 新增两条安装通道（市场 recipe 装配 vs 离线整包）、
  Wheel-Pack 隔离子进程运行、模型绝不进 recipe。
- `docs/MARKET_ECOSYSTEM.md` 新增三栏多源聚合、四类下载通道、官方站 vs 镜像站
  三条差异、换源提示边界、索引新鲜度。
- `docs/adr/README.md`（新）：ADR 索引与判据——是什么/不是什么、只读纪律、
  新增步骤、「没有后果的 ADR 不是公告而是决策记录」。
- `docs/COMPREHENSIVE_OPTIMIZATION_2026-10-04.md` 转为归档入口，原文逐字节移入
  `docs/archive/2026-10-04-before-comprehensive/docs/`。
- `docs/FAQ.md` 更新发行形态表述。

### 测试与质量

- 新增守卫覆盖：浏览器参数隔离、登录态内核字段、跨内核提示、Wheel-Pack 运行器、
  重型配方边界、三栏多源聚合、换源安全判据、索引新鲜度、四类通道、停发不停建、
  能力等价性对账、workflow 行尾损坏与步骤重复。全部做反向断言并逐字节还原。
- **修掉四类「守卫存在但恒为通过」的缺陷**：`EDITION.txt` 按裸值匹配认不出
  edition；CI 只解压 Full 且两包顶层目录同名互相覆盖；对账漏掉 `native` 段；
  探测失败返回 `{}` 被当成「零能力」并输出错误结论。共同形状是
  **失败被当成「没有数据」，「没有数据」又被当成「通过」**。
- `tests/unit/tools/test_gate_registry.py` 增加 `benchmark_quality` 的非
  `check_*` 命名白名单登记。



### 新增

- feat(models): **模型一律从上游下载，本项目不托管、不镜像、不校验模型字节**。
  新增 `services/model_download.py` 与 `omnicrawler models probe|download` 子命令：
  `probe` 只读列出已下载且权重完整的模型（判据与 `capabilities` 的 F41 一致，
  要求存在 `inference.pdiparams` —— 目录存在不等于可用）；`download` 设置
  `PADDLE_PDX_MODEL_SOURCE` / `PADDLE_PDX_CACHE_HOME` 后**构造 PaddleX 的
  `PPStructureV3`，由 PaddleX 自带的多源下载器完成下载**，本项目不自己发任何 HTTP 请求。
  默认源为 `aistudio` 而非 `huggingface`（后者在部分网络下直连不可达）；未知源回落到
  默认源但写日志留痕。三种状态显式区分：`ok` / `unavailable`（本机无 PaddleOCR
  运行时，预期降级，退出码 3）/ `failed`（退出码 4）。
  **责任边界**：模型字节的内容完整性由上游负责，本项目不为其背书。
  守卫 `tests/unit/services/test_model_download.py` 钉住四件事：不得自实现 HTTP、
  未知源必须留痕、默认源不得是 huggingface、半截目录不得判为就绪；
  反向断言实测（破坏三处 ⇒ 4 failed，逐字节还原 ⇒ 7 passed）。

### 修复

- fix(pdfx): **「自动」OCR 后端不再静默退化为「无后端」**。此前 GUI 默认值 `pdf_ocr="auto"`
  在保存时被折叠成 `ocr_backend: none`（`config_serializer.py`），而 `none` 在
  `ocr_stage` 里把识别出的扫码页整批标成 `skipped`——既没有 error 也没有提示，
  用户以为完成了 OCR，导出的文档里却没有文字。现在 `auto` 原样写入配置，由新增的
  `pdfx.ocr.resolve_auto_ocr_backend()` 在**运行期**按本机真实可用性解析
  （Paddle → Tesseract → 显式不可用原因）；配置了 `adaptive_retry` 时优先 Tesseract
  （该策略只支持本机 Tesseract）。确实没有任何后端时，串行与多进程两条路径都会写入
  可操作的错误原因并把页面标为 `failed`，不再静默 `skipped`。
  同时修正反向链路：显式 `none` 不再被读成 `auto`（旧实现会把「用户主动关闭」
  在往返后变成「自动」，反而可能开启 OCR）。反向断言：
  `tests/unit/config/test_auto_ocr_backend_contract.py`（修复前 2 failed / 1 passed）。

## 1.0.2 - 2026-11-15

### 变更

工具与文档门禁收口：check_doc_numbers 扫描面递归枚举、子进程 UTF-8 编码统一、共享记忆表与发版流程。

- fix(tools): `check_doc_numbers` 的扫描面从**三条硬编码 glob** 改为**文件系统递归**（任意深度，含还没 `git add` 的新文件），并把排除集显式化。旧扫描面只覆盖根目录、`docs/` 一层、`constraints/` 一层——`docs/adr/`、`src/omnicrawler/gui/docs/`、`.github/`、`plugins/`、`e2e/`、`packaging/`、`assets/` 这些会新增文档的位置一层都盖不到，而**漏扫是静默的**：往 `docs/adr/` 塞一份写「门禁共 31 项」的现状文档，旧扫描面命中 0 条、同样的内容放 `docs/` 下命中 1 条。扫描面规模（现状 / 历史各多少份）以 `tools/check_doc_numbers.py` 当场输出为准，不在文档里写死。三处配套修正：①排除集 `_SKIP_PARTS` 逐条写理由（副本/依赖/生成产物），并新增 `_SKIP_PREFIXES` 表达「具体路径前缀」这种目录级排除表达不了的项；②历史分类改判**路径任意一级**的日期——日期在目录上与在文件名上是同一个语义，`user-test-runs/2026-11-01/PREACCEPTANCE_CLOSURE.md` 过去因日期在目录上被当成现状文档，里面当时的实测数字全成误报；③HTML 注释 `<!-- ... -->` 内的内容不再参与手抄扫描（`PULL_REQUEST_TEMPLATE.md` 的「例如：汇总：14 通过 / 0 失败 / 0 跳过」是格式占位、不是现状声明），屏蔽只换内容不删行，报出的行号仍是原文行号，且不向下一行顺延。扫描用**剪枝递归**而非 `rglob`：副本目录整棵不进去，耗时只与待检文档数相关、不再受副本目录里的文件数影响（具体耗时以当场运行 `tools/check_doc_numbers.py` 为准）。新增 `tests/unit/tools/test_doc_numbers_surface.py` 21 条断言（递归覆盖任意深度、新文档必红、doc/adr 违规必红、扫描面不得收窄、排除集有理由且不越界、目录日期算历史、注释示例免检但注释外正文照抓、悬空注释不崩）。- fix(tools): 把 `self_verify` 里的 UTF-8 子进程环境提成共享工具 `tools/child_env.py`（`utf8_env()`），并修掉 `test_update_manifest_tools.py` 的同类假红。`sign_update_manifest.py` 没把 stdout 重配成 UTF-8，Windows 默认控制台下它按 cp936 写中文，父进程按 `encoding="utf-8"` 解就是一串替换字符 —— 那 9 条 failed / 8 条 error 是**断言假红、代码没错**。修法：`_run()` 加 `env=utf8_env()`（在 `dict(os.environ)` 副本上叠加 `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8`，不整份替换）。
- feat(tools): 新增静态门禁 `tools/check_subprocess_encoding.py`（C-#31）——按 AST 找出「发起子进程 + 声明 `encoding=` + 没有 `env=`」的调用，要求带 `env=utf8_env()` 或写进 `ALLOWED` 并给出可复核的理由。git/bash 这类按 UTF-8 写的外部程序、以及被探测方自己 `reconfigure(utf-8)` 的情形逐条白名单。扫描面收窄、白名单空理由、白名单指向已消失的位点，三种失效各自判红。
- fix(tools): `self_verify._run_gate()` 给门禁子进程传 UTF-8 环境，修掉「门禁做对了、断言却在默认控制台下判红」。父进程按 `encoding="utf-8"` 解子进程输出，而 Windows 子进程写管道默认用控制台代码页（简体中文为 cp936/GBK），门禁里带中文的输出（如「bash 语法检查无法执行：……」）先按 GBK 编码再按 UTF-8 解码，成 `\ufffd` 串；`test_gate_exit_77_is_recorded_as_skipped_with_reason` 因此单跑必红、`PYTHONUTF8=1` 下才绿。修法：新增 `_child_env()`，在 `dict(os.environ)` 副本上叠加 `PYTHONUTF8=1` 与 `PYTHONIOENCODING=utf-8`（**不整份替换**，否则丢 `PATH`/`VIRTUAL_ENV`/代理）。SKIP 语义与门禁清单未动。反向断言两条：摘掉 `env=_child_env()` ⇒ 相关用例转红、装回必绿（真机实测并字节级还原）；另把「注入失效退回代码页」做成任意平台可判定的用例，避免该断言在 Linux CI 上退化成恒绿的装饰。
- docs(tools): 新增 `tools/check_doc_numbers.py`（static 门禁 `check_doc_numbers`）——**现状文档里的派生数字必须由工具算出**，手抄的导数一律判红。起因是自查实测出三处漂移：`CONTRIBUTING.md:89` 写「`pytest tests/gui` = 158 passed, 1 skipped」（实测 `--collect-only -q` = 300 项，且 passed 与 collected 本就不是同一口径）、`constraints/README.md:23` 写「local plugin regression (337 passed, 8 skipped)」（实测 505 项）、`README.md` 一边手抄 i18n 四个数字、一边在下一行声明「README 不再手抄数字」。旧判据 `test_docs_do_not_hardcode_gate_counts` 只扫两个文件、只认「N 项 `tools/check_`」一种句式，故长期共存无人发现。新判据两道：①禁用句式（门禁数量 / 测试通过数 / 用例条数 / i18n 条目数共 7 条正则，数值为 0 的退化规则表述放行）；②`<!-- BEGIN AUTOGEN:key -->` 生成块按 provider **当场算出的值**逐字比对，`--update` 重写。扫描面＝根 `*.md` + `docs/*.md` + `constraints/*.md` + `tools/gate_registry.py`（该 docstring 正是最早手抄「19 个」之处）；**历史事实陈述不扫**：`CHANGELOG.md`、`*_REPORT.md`、`*_LEDGER.md`、`docs/archive/`、`docs/releases/`、文件名带 `YYYY-MM-DD` 者——写「当时 23/0/0」是对的。`docs/E2E_TEST_REPORT.md:11` 的「430 passed」按 `*_REPORT.md` 归入历史，本批不改。i18n 那组四个数字随之移入 `README.md` 的生成块，`OmniCrawler-用户指南.md` 的 FAQ 改为命令指针。五条反向断言齐备，其中「monkeypatch provider 让算出的数多 1 ⇒ 文档未改也必须红」是唯一能证明门禁比的是计算值而非仓库副本的一条。
- tools: 门禁清单守卫补两个洞（同一个「清单不能只说一半实话」的主题）。① **旗标级比对**：`Gate` 新增 `declared_ci_flags`，CI 相对本地自证额外使用的旗标必须显式声明；`tests/unit/tools/test_gate_registry.py` 把 workflow 里每条门禁命令的旗标与「`args` 自带 + `needs_args` 映射 + `declared_ci_flags`」逐条比对，**多一个判红、少一个也判红**（后一条防声明退化成随便写的白名单）。仍**不做**逐字命令比对——`${{ matrix.profile }}`、`"$RUNNER_TEMP/..."`、反引号续行会让逐字比较必脆，故只比旗标集合、不比值。② **白名单消费者**：`_LIBRARY_ONLY_SCRIPTS` 每条必须有仓内真实消费者（构建脚本 / 其它门禁 / 测试真的 import），扫描刻意跳过定义白名单的测试文件自身（否则写进去就自证成立）。四处反向断言均已字节级还原验证。原文档第 15-17 行承认的「参数覆盖不到」边界就此收口为「值仍不覆盖」。
- tools: `check_shell_scripts.py` 的 `_bash_capability()` 改为**三步正面探测**（`bash -c "exit 0"` 退 0 → `bash -n <不存在的文件>` 必须非 0 且含 `No such file` → `bash -n <合法脚本>` 必须退 0），每步结论都可证伪，取代原先只看启动成败的单点判断；`try/except` 一把抓会把「bash 只是慢」与「某个脚本真坏了」的红一起吞掉，因此不做那种写法。新增三条反向断言把「假 bash 无条件返回 0」「对合法脚本仍判错」「启动即失败」分别钉住。

- security: 合并悬空 8 天的 PR #174（`preacceptance-closure-20261101`，291 commits / 55 文件）到 `main`：插件凭据与目标主机边界、`state.migrate` 排除敏感键、PDF 处理依赖变化时失效重建 + 人工复核保护、Linux Landlock / macOS Seatbelt 沙箱、Unix 沙箱强制执行、便携升级冒烟工具等验收前安全收口此前一直停留在未合并分支；squash 合并提交 `2b2e553ce777e0ebc1e33c80288166c3d0593ea2`。合并前实测：PR head `825a486b` 27/27 GitHub checks 绿、`main` 与分支自分歧点起的改动文件集完全不相交（100 vs 55，零重叠）、`git merge-tree` 干净、合并树 28/29 静态门禁通过（唯一失败 `check_shell_scripts` 是本沙箱 Git bash 无法建 signal pipe 的已登记环境限制，非脚本缺陷）。
- docs: 收尾补登记与文档漂移订正 —— 本文件与 `docs/TASK_ACCEPTANCE_LEDGER.md` 追加 2026-11-10 登记；订正 `tools/check_agent_surface.py` 与 `docs/RESEARCH_AND_FUSION.md` 的 agent-surface 脚本路径笔误、`tools/check_coverage_gates.py` 注释引用的失效函数名、`docs/CODING_STANDARDS.md` 补 baseline-pending 到期日、`docs/TEST_REPORT.md` 把已修复的 `scroll_pattern` 改为已修复登记、`docs/TASK_ACCEPTANCE_LEDGER.md` 两处过期表述（pip wheel 二次失败已收口 / GUI 终态词表已归一）。均为零逻辑改动，由 static 门禁与 diff 自证。
- chore(deps): `constraints/quality.txt` 六项续升 —— `pip 26.2.2→26.3`、`uv 0.13.6→0.13.7`、`pytest 9.1.1→9.2.0`、`coverage 7.17.0→7.17.2`、`ruff 0.17.3→0.17.4`、`mypy 2.4.0→2.4.1`。**同时把 4 个 reusable 工作流的 `setup-uv version:` pin 同步为 `0.13.7`、`.pre-commit-config.yaml` 的 ruff `rev` → `v0.17.4`、mirrors-mypy `rev` → `v2.4.1`。** 这修的是 dependabot 的复发缺口：`tests/unit/utils/test_release_workflow_contract.py::test_release_build_toolchain_uv_version_matches_constraints` 会从 `constraints/quality.txt` 派生 `uv==X` 并断言 4 个工作流的 `version:` pin 逐字相等，单改约束必然让三平台测试腿红（#158 / #151 / #152 同型）。`uv.lock` 无需重解（与 `constraints/quality.txt` 是不同真源）。
- chore(deps): 合并 dependabot GitHub Actions 升级 —— `astral-sh/setup-uv` → `v10.3.3`（commit `68559e99cc807c1eb7e9238fd43a15bba460eec2`，4 个 reusable 工作流）、`softprops/action-gh-release` → `v3.0.4`（annotated tag 解引用后 commit `8a0cd651e5b2365bd640854a3fa5dfc70e4875f3`）。两者均为 commit SHA pin，与既有 pin 纪律一致。
- test: 修 `tests/gui/test_main_window_contract.py` 两个反向断言用例**缺 `QApplication` 就构造 QWidget** 的缺陷。此前它只在全量跑时靠前面 GUI 用例「顺带」建好 app 才通过；单跑或子集跑到这两条时 Qt 直接 `qFatal`（Windows `0xC0000409`），coverage 下还会在 Garbage-collecting 期踩 `0xC0000005`。现加模块级 `_APP` + `_ensure_app()`（`QApplication.instance() or QApplication([])`，模块级强引用）并在两处构造 widget 前显式调用，判据改为「单跑也绿」。不动产品代码；`tests/gui` 整目录 299 passed（含 coverage）。相邻的「带 coverage 只跑该文件仍在 GC 期 `0xC0000005`」现象已单独登记在 `docs/TEST_REPORT.md`，未证与 CI 45 分钟挂起同源。
- ci: 给**所有**在 CI 里执行用例的 pytest 入口装上 `-o faulthandler_timeout=300`，并新增守卫防止回退。动机：`main` 上 `test` 作业自 2026-11-09 起连续 5 次在 `timeout-minutes: 45` 处被取消，日志每次都只有 `[1%]` 加 43 分钟零输出——没有调用栈就无法知道挂在哪条用例（只有作业最终状态 `cancelled`，没有任何可定位信息）。覆盖点：`quality.yml` 的 `core_tests` 与 `gui-and-browser` 两个执行步、`e2e.yml` 的 Qt-free 冒烟步、`market-compatibility.yml`、`plugin-sandbox.yml` 的两处契约/隔离套件，以及 `e2e/run.py` 子进程里的两个 pytest 执行点（`--full-regression` 与带 coverage 的 e2e 套件）。**只加可观测性、不改任何判定**：超时仍由作业级 `timeout-minutes` 兜底，300s 也远高于实测最慢单条用例（本机 20.2s）。守卫在 `tests/unit/utils/test_ci_trigger_contract.py::test_every_ci_pytest_run_arms_faulthandler_timeout`（遍历全部 `.github/workflows/*.yml` 的执行步）与 `test_e2e_runner_also_arms_faulthandler_timeout`，另有反向断言 `test_faulthandler_guard_detects_a_step_that_drops_the_flag` 证明判据在缺标志时真的判红。加守卫时**当场发现 4 个此前遗漏的执行步**（e2e 1、market-compatibility 1、plugin-sandbox 2），说明该缺口是系统性的而非单点。**上线后立刻回本**：同一提交的 `gui-and-browser` 作业在 5 分整打印出挂起栈，直接定位到下一行所记的真正根因。
- fix(test): 定位并修掉 `main` 上 `test` 作业连续超时取消（2026-11-09 起 1424/1428/1431/1434/1445 共 5 次在 `timeout-minutes: 45` 被取消）的**根因**：`tests/gui/test_main_window_contract.py::test_navigation_switches_every_page` 会遍历**每一个**导航行，走到「登录会话」页时 `MainWindow._on_nav_changed` → `LoginSessionView.activate()` → `_needs_notice()` 返回真 → `_show_first_run_notice()` 弹出**阻塞式** `QMessageBox.information`。`QT_QPA_PLATFORM=offscreen` 下没有人点「确定」，模态事件循环永久阻塞；CI runner 是全新环境，`session.notice_ack_v1` 从不存在，故必挂。本机该键历史上被手工运行置为 `True`（且本沙箱注册表不可写、`remove()` 后读回仍是 True），所以本地 `tests/gui` 一直全绿——这正是「本地绿、CI 挂」的全部原因。修法：`main_window` fixture 用 `monkeypatch.setattr(LoginSessionView, "_show_first_run_notice", lambda self: None)` 关掉该提示（本文件只验证「导航行 → 页面栈索引」映射，提示语义的判据在 `tests/unit/gui/test_login_session_view.py::test_notice_marker_persisted_in_settings`），并新增**反向断言** `test_first_run_notice_guard_is_real_not_a_silent_noop`：断言产品侧仍是模态 `QMessageBox.information`、且 fixture 执行后类上的方法已被替换（`__name__` 不再是原名）——否则方法改名或有人删掉 patch 时，全新环境会静默退回成永久阻塞。该守卫刻意不断言「调用后没弹窗」，因为本机 `session.notice_ack_v1` 已是 True、真假守卫都表现为不弹窗，那种判据会被环境掩盖（这是本轮踩过的坑：第一版守卫在删掉 patch 后仍然通过，等于没守住）。验证：去掉 patch 该用例判红、加回则 11 passed；`tests/gui` 整目录 300 passed；static 门禁结论不变（28 通过 / 1 失败，唯一失败仍是 `check_shell_scripts` 的 Git bash signal-pipe 沙箱限制）。
- fix(test): 修掉**子集运行在 coverage 下必现的进程段错误**（`gui-and-browser` 作业 exit 139 的直接原因）。症状：`python -m coverage run -m pytest tests/gui/test_main_window_contract.py` 报 `11 passed` 后进程仍崩（Windows `0xC0000005`、Linux exit 139），栈停在 `Garbage-collecting` / `<no Python frame>`；去掉 coverage 则 `EXIT=0`；**全量 `pytest tests` 不出现**。定位过程：单条用例不崩、**两条即崩**；三种 `COVERAGE_CORE` tracker（默认/sysmon/pytrace）全崩；`gc.disable()`/`gc.freeze()`/`DEBUG_SAVEALL` 都不改变；崩溃发生在 `pytest_unconfigure` 与 `atexit` 之后（解释器最终化阶段）；带 coverage 时最终化期仍有 426 个 QWidget / 511 个 QObject 存活。二分到 conftest 的 per-test fixture `_owned_qt_test_widgets`：换成空 fixture 即 `EXIT=0`，只换 session fixture 仍崩；再拆 `_dispose_qt_test_widgets` 的步骤，确认**只有 teardown 里强制 `sendPostedEvents(None, DeferredDelete)` 会触发**。**但这条销毁不能省略**：`tests/unit/gui/test_qt_session_cleanup.py::test_per_test_cleanup_preserves_existing_widget_and_deletes_new_owner` 用「Per-test widgets must be deleted before the next theme change」守住它（下一个用例会改全局主题）。先试过「省略 per-test 派发」的修法，被该契约在 macos 腿当场判红，已回退——契约是对的。同时试过并否决的替代方案（都实测过退出码）：只派发待删控件自身的 `DeferredDelete`、逐用例 `gc.collect()`、`shiboken6.delete()` 立即销毁、`sendPostedEvents` 前后暂停 coverage 跟踪、把 QApplication 挂到 `sys` 上活过最终化——全部仍崩。最终修法：新增 `tools/ci_coverage_pytest.py`（`Coverage().start()` → `pytest.main()` → `stop/save` → `os._exit(code)`，跳过解释器最终化），`quality.yml` 的 `gui-and-browser` 执行步改用它；三条全量 `test` 腿不出该问题，仍用 `python -m coverage run -m pytest`（单一真源未变，`.coverage` 数据与 `coverage json` 均正常）。验证：coverage 下该文件 `11 passed` `EXIT=0`；CI 精确三文件组合 `24 passed, 1 failed`（唯一失败是本机沙箱禁命名管道）、`EXIT=1` 但**不再崩溃**；`tests/gui` 整目录 311 passed；契约测试 2 passed；`ruff` / `mypy` 对新增脚本均通过；static 门禁结论不变（28 通过 / 1 失败，唯一失败仍是 `check_shell_scripts` 的 Git bash signal-pipe 沙箱限制）。
- fix(tools): `tools/check_anchor_integrity.py --update` 不再无条件 `DIGEST_PATH.relative_to(REPO_ROOT)`。该调用在摘要文件位于仓库外时抛 `ValueError`，导致 `tests/unit/tools/test_anchor_integrity_gate.py::test_main_update_writes_digest`（用 monkeypatch 把 `DIGEST_PATH` 指到 `tmp_path`）在**三平台 CI 上统一判红**——这也是 `d73b6d55` 之后三条 `test` 腿唯一的失败项（`1 failed, 6058 passed` / `1 failed, 6035 passed` / `1 failed, 6057 passed`）。改为仓内显示相对路径、仓外显示绝对路径。验证：该测试文件 `19 passed`，真实 `--update` 仍打印相对路径且锚守卫结论不变。
- fix(test): `tests/unit/runtime/test_scheduler_parallel.py::test_run_due_runs_in_parallel` 的「防卡死」上界改为按实际工作量派生。原断言写死 `elapsed < 3.0`，其注释还自称「即便 CI 有 6~10 倍倍率也不误报」——但串行下界只有 3×0.2s=0.6s，Windows runner 实测 3.98s（6.6 倍）就把它踩红，而它声称要判的并行性（`:40-47` 的区间相交 `assert overlapped`）**是通过的**：这条断言既不可能因它声称的原因失败，又会在只是慢的机器上误报。改为 `elapsed < 0.2 * 3 * 30`（18s），30 倍余量仍远小于作业级 `timeout-minutes: 45`，真卡死必响。这是 `03b1c9d5` 之后 windows 腿唯一的失败项（`1 failed, 6035 passed, 75 skipped, 1 warning in 620.01s (0:10:20)`，同 run 的 `All coverage gates passed.`），至此三平台 `test` 腿与 `gui-and-browser` 才具备第一个全绿 run。

- docs: 用户指南与文档索引按 1.0.1 源码现状全面对齐。① 数字口径全部改为可复现真源：
  内置模板 44 套（`templates list`）、Apify 18 个平台（`APIFY_ACTOR_MAP`）、Python 3.12+
  （`requires-python`）、53 个顶层命令（`--help`）、19 个命令处理器模块、UA 指纹 10 条
  （`fetching/stealth_enhanced.py`）、i18n 已译 460/2239 条（`tools/i18n_stats.py`）。
  ② 删掉与实现不符的说法：数据库导出写 `outputs`（实际是 `storage.records.backends`，
  且不支持 MySQL）、`auto-analyze` 需要 crawl4ai（实际自有 HTTP/浏览器栈）、`serve` 可远程
  监控（实际只读本地）、模板"检测准确率 95/70/50%"（无对应实现，改为处理方式）。
  ③ 归档限额对齐 `fetching/archives.py`（解压比 200:1、单文件 512MB、整包 2GB、10 000 条目），
  `templates` 补齐 capture / verify-fixture / verification-history，补 12 个高级运维命令与
  12 类错误分类。④ 索引侧：终端用户入口指向用户指南；三篇「归档入口」桩页移出第 2 节、
  单列到归档区；修正 `docs/archive/README.md`（0.13.1→1.0.1）、`WINDOWS_PACKAGING.md`、
  `TEST_REPORT.md`、`constraints/README.md`、`docs/FAQ.md` 的过时口径，`CONTRIBUTING.md`
  的类型注解风格表述改为 PEP 604（不再暗示仍支持 3.10）。
- refactor(scheduling): `change_detector` 的 HTML 抽取从 selectolax 的 **Modest 后端**
  (`selectolax.parser.HTMLParser`) 迁到 **lexbor** (`selectolax.lexbor.LexborHTMLParser`)，
  extras 上界随之 `selectolax>=0.2,<1` → `>=0.4.2,<2`（下界抬到 lexbor 实际存在的版本，
  0.4.2 起有；不再声称兼容 0.x 旧后端），并撤销 `.github/dependabot.yml` 里刚加的
  selectolax semver-major 忽略。
  ★ 这条不是"版本放宽"：1.0 删了 `selectolax.parser`（import 即 `ImportError`），而旧写法
  包在 `try/except ImportError` 回退链里 ⇒ 装上 1.x **不报错，只静默降级**到 lxml/BS4 丢掉快路径；
  本仓 57 条 change_detector 用例在"改回旧后端"后**全部仍绿**（实测），只有新加的
  `test_html_backend_is_lexbor` 会红 ⇒ 这条契约必须有用例钉住，不能只靠 mypy。
  抽取行为经逐字比对无变化：modest(0.4.11) / lexbor(0.4.11) / lexbor(1.0.2) 在 10 个易差异样例
  （`&nbsp;`、`<br>` 相邻、未闭合 `<li>`、表格、`<script>` 过滤、转义文本、未加引号属性、
  `hidden`、未闭合标签、`<textarea>`）输出完全一致 ⇒ 已存快照哈希不会因升级而误报"变化"。
- chore(ci): 三处 Action 引用收进「commit SHA + 版本注释」的统一写法，并覆盖 #159/#160/#163：
  `gitleaks-action` v2→v3（`e0c47f4f…`，实测该账号无需 license）、`dependency-review-action`
  v4→v5.0.0（`a1d282b3…`，原先是浮动 major 引用 `@v4`）、`trivy-action` 的 pin 由**注解 tag 对象
  的 SHA**（`a9c7b0f0…`，它不是 commit）改为其指向的 commit（`ed142fd0…`，同一个 v0.36.0）。
- chore(deps): `constraints/quality.txt` 续升 `uv 0.13.5→0.13.6`、`ruff 0.17.2→0.17.3`
  （#158；两版均为 2026-10-27 发布的正式版，非 RC），并按同一条守卫补齐 dependabot 看不见的两处：
  4 个 reusable 工作流的 `setup-uv version:` pin → `0.13.6`、`.pre-commit-config.yaml` 的
  ruff `rev` → `v0.17.3`。实测 `ruff 0.17.3 check src tests tools` 全通过、
  `uv 0.13.6 lock --check` 退出码 0（锁无需重解）。
- chore(security): `tools/pip-audit-ignore.txt` 的 39 条 pillow 告警**整段删除**。它们只因
  extras 自钉 `Pillow>=10,<13` 把 `.[full]`（= pip-audit 扫的那套环境）压在无补丁版的 12.3.0 上；
  放宽到 `<14` 后同一 run 实测装出 `Pillow-13.0.0`，审计步骤报 `No known vulnerabilities found,
  8 ignored` —— 8 条全是 twisted，39 条 pillow 一条都不再命中（OSV：12.3.0 → 59 条，13.0.0 → 0 条）。
  今后任何约束把 pillow 退回 12.x 都会**重新阻断**，这才是基线该有的口径。
- fix(ci): pip-audit 步骤的放行计数与行尾健壮性。① 原先 `echo "忽略 ${#ignore_args[@]} 条"` 报的是
  **参数个数**（每个 id 占 2 个参数），47 条显示成"94 条" —— 改为单独计 `n_baseline` 报真实条数；
  ② 该作业跑在 windows runner 上，`grep` 出来的 id 若带 `\r` 就**谁都匹配不上**（基线静默失效），
  现补 `tr -d '\r'`，并用 CRLF 样例做过对照。
- chore(deps): `.github/dependabot.yml` 对 `selectolax` 只忽略 **semver-major**：1.0 删除了
  `selectolax.parser`（Modest）后端，`change_detector` 的快路径装上是静默降级而不是报错，
  需要的是后端迁移；0.x 的补丁/次版本仍照常提（写法沿用仓内 `PyYAML` 那条的理由注释格式）。
- chore(deps): extras 上界放宽 `Pillow <13→<14`、`duckdb <2→<3`、`pyarrow <26→<27`，并按 uv 的要求
  **同步刷新 `uv.lock`** —— #153 只改 pyproject 没重解锁，`uv lock --check` 因此报红
  （`error: The lockfile at uv.lock needs to be updated`）。刷新后锁内 226 个包的版本**一个没变**，
  只多了 specifier 记录与 uv 的规范化重写（revision 3→5）。
  ★ 同一批里的 `selectolax <1→<2` **没有采纳**：selectolax 1.0 直接删掉了 `selectolax.parser`
  后端（import 即 `ImportError`，提示改用 `selectolax.lexbor.LexborHTMLParser`），而
  `change_detector.py` 的 HTML 抽取走的就是 `from selectolax.parser import HTMLParser`
  ——mypy 报 `has no attribute "HTMLParser"`，运行时则静默回退到 lxml/BS4、丢掉快路径。
  放宽它需要一次后端迁移，不属于依赖升版。
  ★ `Pillow<13` 这条自钉此前把 `.[full]`（= pip-audit 扫的那套环境）压在无补丁版的 12.3.0 上，
  是 `tools/pip-audit-ignore.txt` 里 39 条 pillow 告警存在的唯一原因；而三平台 test 腿其实**不受这条
  自钉保护**——它们经 pdfplumber 的 `Pillow>=12.2.0`（没有上界）装的就是 Pillow 13.0.0
  （main 2026-10-30 run 40978941217 三条腿逐个核对），并且是绿的。
- chore(deps): `constraints/quality.txt` 一次性升 `pip 26.2.1→26.2.2`、`uv 0.12.23→0.13.5`、
  `coverage 7.16.2→7.17.0`、`ruff 0.16.10→0.17.2`，并把 4 个 reusable 工作流的 `setup-uv`
  `version:` pin 同步到 `0.13.5`（守卫 `test_release_build_toolchain_uv_version_matches_constraints`
  要求逐字相等，漏一处即全局报红），`.pre-commit-config.yaml` 的 ruff `rev` 同步到 `v0.17.2`。
  ★ 本批取代并关闭 #147/#148/#150/#151/#152。
- chore(ci): 四个 Actions 按 SHA 升级并逐一核对上游 tag：`actions/setup-python` 7.0.0→7.1.0（#146）、
  `astral-sh/setup-uv` 10.2.0→10.3.2（#149）、`actions/upload-artifact` 7.0.1→7.0.2（#136）、
  `actions/download-artifact` 8.0.1→8.0.2（#135）。
- chore(deps): setuptools 84.0.0 → 84.2.1（修 GHSA-xmj3-9gf7-h52w）。
- ci(deps): pip-audit 阻断门禁改为随仓库携带已审基线 `tools/pip-audit-ignore.txt`——
  pillow 的 39 条受 `Pillow>=10,<13` 钉版与视觉回归基线约束（12.x 线无补丁版）、
  twisted 的 7 条上游尚未发修复版；**新增**漏洞仍然阻断。

## 1.0.1 - 2026-10-21

### 变更

- feat(convertx): **借鉴 Filee 架构完成转换子系统升级**（只吸收设计，不复制源码）——
  ① `output_rules.py`：命名模板（`{name}{ext}{date}{time}{index}`）、
  `overwrite/rename/skip/error` 四种冲突策略、时间戳保留、非法字符清洗；源文件在任何策略下
  都不会被覆盖。CLI `convert` 与模块 CLI 增加对应开关，GUI 自动建议路径改用同一套 rename 语义。
  ② `catalog.py` + `--list-paths --assume-installed`：能力目录给出缺失模块、安装 extra 与
  “装上后新增哪些格式对”；`--capabilities-json` 供机器消费。
  ③ `ConvertResult.status` / `issues`：区分完成、有警告、**部分成功（有记录被跳过）** 与跳过。
  ④ `document_ir/writers.py`：HTML / DOCX / PDF / XLSX 出口保留表格与标题层级；新增 `.pdf`
  输入，文档族形成 txt/md/html/docx/pdf/xlsx 双向（可写方向）能力；Markdown 表格不再被空行截断。
  ⑤ `planner.py`：格式级边图 + Dijkstra（默认 3 步）+ image guard + `--plan`；由于 records/IR
  已提供直连，默认路由不会为多跳而多跳，多跳执行保留给受限边/插件扩展。
  ⑥ `watch.py`：静置确认、独占打开探测、临时后缀/隐藏文件过滤、`(size, mtime_ns)` 去重、全量
  重扫、目标目录排除；支持 `--watch-once` 与常驻监听。
  ⑦ `presets.py` + `--preset/--preset-file`：内置 `table-archive/table-share/document-web/image-web`；
  未知键与未知枚举降级并告警，旧配置不炸。
  ⑧ `concurrency.py`：`EngineGate` 按图片/PDF/文档/列式表格分域限流 + `convert_many` 批量 API；
  单任务失败不中断整批。
  ⑨ 修复显式格式 `csv` / `jsonl`（无前导点）被拒绝的问题（GUI 目标格式键即无点形态）。

- fix(tools): **`rebase_venv` 的环境版本对账恢复生效** —— 版本真源早已迁到
  `_version.py`，但脚本仍只从 `__init__.py` 读取版本字面量，导致对账恒被静默跳过；
  现按序探测 `_version.py` → `__init__.py`（旧布局兜底），并补回归测试：
  注入陈旧 editable 元数据 0.12.0 后可由 `rebase_venv` 自愈回源码版本。

## 1.0.0 - 2026-10-16

### 变更

- fix(persistence): **配置写入统一走原子写** — 此前部分配置走 `core.utils.atomic_write`
  （fsync + Windows `PermissionError` 指数重试），部分走**裸** `Path.write_text`——崩溃/断电
  可能留下截断的目标文件，下次 `load_config` 解析失败。新增 `core.utils.atomic_write_text`
  薄封装（文本版），并统一：`cli/_main`（生成配置）、`commands/init_project`、
  `commands/template`（merge 输出；该文件本就已 import `atomic_write`）、`core/migrations`、
  `services/getting_started`、`services/workspace_import`（含 relocation 前备份）、
  `services/quality_benchmark`、`gui/core/config_serializer.save_yaml`（**用户配置保存**）。

- refactor(security/fetching/sources): **去重与治理** —
  ① `normalize_host` 真源抽到新的 **stdlib-only 叶子模块** `core/hostnorm.py`；`core/site_aliases`
  改为 re-export（既有 `from ...core.site_aliases import normalize_host` 不受影响），
  3 处 `except Exception` 退化分支由「重定义函数」改为「导入该叶子模块」——**结构保留、去重、
  语义单一**（此前 3 处逐字副本会随真源改动而静默漂移）；
  ② `security/egress.redact_url` 更名为 `redact_url_for_audit`，并在 docstring 写明它与
  `security/redaction.redact_url` **语义不同、勿互换**（前者整个丢弃 userinfo + 脱敏 query 供
  审计，后者只把口令换 `<redacted>`、保留用户名供日志）——两个同名导出此前极易误用；
  ③ `fetching/session_crypto._atomic_write` 的固定临时名 ``<name>.tmp`` 改为
  ``tempfile.mkstemp`` + ``fsync``——固定名在并发写同一路径时会互相覆盖，破坏「原子」保证；
  ④ `omnicrawler/__init__.py` 的 `_CompatMetaFinder.find_spec` 先查别名表再做路径探测，
  非别名的单段导入不再付出一次文件系统探测。

- perf(fetching/services/core): **三处局部重复开销清理** —
  ① `core/logging_utils.py`：`redact_url` 的两处**函数内 import**（`JsonFormatter.format`、
  `_RedactingFormatter.format`）提到模块顶层——此前**每条日志记录**都执行一次 import；
  ② `fetching/http_client.py`：`Accept-Encoding` 的 brotli/zstandard 探测结果缓存
  （`_accept_encoding()` + `lru_cache`）——此前每次 `fetch()` 都重新 `__import__` 探测；
  ③ `services/ai_providers.py`：`build_safe_opener` 提到重试循环**之外**构造一次——
  此前每次重试都重建 SSL context（`ssl.create_default_context()` 会加载系统 CA 证书集），
  与 `HTTPFetcher`（`__init__` 建、重试内复用）保持一致。

- chore(cleanup): **死代码与局部低效清理** —
  ① 删除 `omnicrawler/__init__.py` 的死函数 `_setup_compat_aliases()`（零引用；兼容别名由
  `_AliasLoader`/`_CompatMetaFinder`/模块级 `__getattr__` 惰性接管，且已有测试覆盖），
  并清掉其中两处冗余的 `import importlib`；
  ② `pipeline/exporters.py` 的 `_preserve_previous_delivery` 改为**逐行计数 + 提前退出**，
  不再为判定阈值把整个（可能数百 MB 的）jsonl 读进内存；
  ③ `fetching/http_client.py` 把 `_flatten_headers` 函数移出 import 块——该文件 5 处相对
  导入原是 E402，现清零，`lint-exemption-budget.json` 的 E402 预算同步 45 → 40；
  ④ `fetching/tls_impersonator.py` 的 `__import__("time")` 改为模块级 `import time`；
  ⑤ 修正两处过时说明：`core/utils.py` 称 stealth 指纹"当前未接入抓取主链路"（实际
  `browser_pool.py` 已按 stealth level 接入）、`gui/core/workers.py` 称三类未接线 worker
  （实际 `JsonlLoadWorker` 已接线到 `task_history`）；
  ⑥ `security/policy.py` 的 `AsyncHostRateLimiter` 补文档：其当前**未接入生产路径**，
  抓取统一使用同步 `HostRateLimiter`（保留以备原生异步限速需求）。

- chore(tools): **门禁与配置的漂移清理** —
  ① `tools/self_verify.py` 的 `--list` 在非 UTF-8 控制台（Windows GBK / cp1252 runner）
  因门禁描述里的 `↔`(U+2194) 抛 `UnicodeEncodeError`；入口加 `reconfigure(errors="replace")`
  兜底，并补同族工具同款的 cp1252 回归测试；
  ② `tools/check_cli_docs.py` 的 `DEFAULT_DOCS` 补上 `docs/AGENT_GUIDE.md`（此前它不在校验
  范围内，正是 `run --resume` 这类漂移溜过的原因）；
  ③ `tools/check_gui_conventions.py` 的无障碍名判定从「类源码文本子串包含」改为**真实 AST
  调用**（docstring/注释里出现方法名不再算通过）；同步更新其描述已清零 baseline 的 docstring；
  ④ `tests/unit/tools/test_gate_registry.py` 增加第三向断言（磁盘 `check_*.py` 必须登记为门禁
  或在库白名单里显式说明），并显式登记两个校验库 `check_linux_delivery.py` / `check_scenario_cards.py`；
  ⑤ `pyproject.toml` 移除零命中的死 ignore（`N816`/`B028`/B018），保留 `N803`（boto3 风格测试参数）；
  ⑥ `.pre-commit-config.yaml` 的 mypy 排除收敛为与 `pyproject.toml` 一致（不再排除 `gui`/`pdfx`），
  ruff/mypy 的 `rev` 对齐 `constraints/quality.txt`（`v0.16.10`/`v2.4.0`）；
  ⑦ 文档计数修正：`tools/gate_registry.py` 与 `CONTRIBUTING.md` 的 `check_*.py` 数量、`README.md`
  的「ruff (lint + format)」表述（`ruff format` 并未在 CI 强制）。

- fix(fetching): **async 路径的 DNS 解析改走 `asyncio.to_thread`** —
  `_PinnedAsyncNetworkBackend.connect_tcp`（`async_fetcher.py`）与
  `TLSImpersonator._impersonate_fetch`（`tls_impersonator.py`）此前在事件循环线程上
  直接调用 `socket.getaddrinfo`（经 `target_policy.approved_addresses`），一次慢解析
  会把同 loop 上所有并发抓取串行化（实测 300ms 慢 DNS 会拖慢同 loop 其它任务）。
  改用与 `security/ai_resolver.py` 相同的 `asyncio.to_thread` 桥接，`getaddrinfo`
  释放 GIL、可真正并行。安全语义不变：仍返回策略批准的地址字面量、调用方仍只连
  该字面量，DNS 重绑定防护（S1.3.5）的 TOCTOU 窗口不受影响。

- test(scheduler): **并行执行判据改为区间相交** —
  `tests/unit/runtime/test_scheduler_parallel.py` 原断言 `elapsed < 1.0s`，但 3 个
  0.2s 任务串行（0.6s）同样通过，无法因「未并行」而失败。改为记录每个 executor 的
  执行区间并断言存在相交，与机器速度无关；另保留宽松上界 `elapsed < 3.0s` 仅抓整体卡死。

- refactor(gui): **移除 `omnicrawler-gui --headless/--run`（该能力从未生效）** —
  无 GUI 的任务执行请直接用 CLI：`omnicrawler run -c <配置>`（不依赖 PySide6，
  适用于 CI/CD 与 SSH 会话）。原 `--headless/--run` 有两处独立缺陷使其不可达：
  ① `gui/main.py` 的 `_cli_mode()` 导入守卫把 PySide6 关在块内，而模块级
  `class MainWindow(QMainWindow)` 在守卫外，带 `--headless` 导入即
  `NameError`；② `headless_runner.py` 把 `--log-level` 放在 `run` 子命令之后，
  `omnicrawler run` 不接受该位置的该参数（exit 2）。仅有的单测用
  `_FakeProcess` 打桩 `subprocess.Popen`，真实 argv 从未与真实 parser 对账，
  故两个缺陷长期未被拦截。本次删除 `_cli_mode()` 守卫、两个 flag、
  `gui/runner/headless_runner.py` 及其模块级单测；`MainWindow` 与 `NavIndex`
  等既有导出保持不变。

- fix(gui): **按钮 padding / min-height 随缩放走令牌，并给 ConvertX 与场景页补滚动区** —
  此前 QSS 里 `padding: 7px` 与 `min-height: 20px` 是写死的绝对值，而字号走
  `scaled_font_px()`；放大后控件需要的高度随字号长、布局仍按固定值分配，文字被垂直裁切
  （实测 scale 160 × 窗口 560 时逐行裁字）。同时修掉 `_open_sources_dialog` 只判
  `path is None`、未判文件是否存在，导致新建项目首次打开市场源管理时 `FileNotFoundError`
  崩整个窗口。

- chore(ci): **视觉回归参考基线跟到本批（`constraints/visual-ref.txt`
  `02066cd`→`1d5237a`）** — `tools/check_visual_regression.py` 从该文件读一个**已审查
  提交**，在**同一环境**渲染参考再与当前比像素。按钮高度一变，`help_tooltip` 快照即
  `32×36`→`32×40` 报红（6 个快照里只有它变）。★ 这里**不是**去重录基线 PNG：基线目录
  `tests/gui/visual/baselines/` 是 `.gitignore` 第 59 行排除的本机产物，像素与平台字体/
  渲染器绑定，入仓会让 CI 随机红。移动这个 pin 才是该门禁设计上的接受动作。
  ★ 本机离屏实测（PySide6 offscreen，逐档核对）：scale 100/130/160 下按钮总高
  `40/52/64`，字号 `14/18/22`，padding `6/8/10`。⇒ `min-height` 实取 `字号 + 2×padding`。
  ⚠️ **本条曾据「冗余」推断 `min-height` 应改取 `scaled_font_px("body")` —— 该结论已被实测
  推翻，见下条 `fix(gui)`；不要按早期推断动手。**

- chore(deps): **一次性对齐质量工具链，并把 4 个工作流的 uv pin 同步跟升** — `constraints/quality.txt`
  的 `uv 0.12.18→0.12.23`、`coverage 7.16.1→7.16.2`、`ruff 0.16.8→0.16.10`、`mypy 2.3.1→2.4.0`、
  `cryptography >=50.0.1→>=50.0.2`；**同步**把 `reusable-build-{linux,macos,windows}` 与
  `reusable-finalize-release` 四处 `setup-uv` 的 `version:` pin 改成 `0.12.23`。★ 本批取代并关闭
  dependabot 的 #124 / #125 / #126 / #127 / #129：它们各自只改 `constraints/quality.txt` 的**一部分**，
  而仓库有一条防复发守卫 `test_release_build_toolchain_uv_version_matches_constraints` 要求 4 个工作流的
  pin 与该文件的 `uv==X` **逐字相等**——单独合任何一个都会红（这正是守卫在起作用，不是它误报）。
  分成 5 个 PR 还会让同一个文件的相邻行互相冲突，故改为一次原子升级。★ 反向断言（把任一工作流的 pin
  改回 `0.12.18` ⇒ 该用例必须红）已在本地按字节实测通过。

- fix(gui): **钉住 `QPushButton` 的 `min-height` 余量，并更正 `scaled_padding_px` 的错误归因** —
  上一条留了个待办：`min-height` 取 `字号 + 2×padding` 看着像重复计算。本批按实测结论**不改
  取值**，改为补守卫 + 更正文档。★ 关键事实：QSS 的 `min-height` 约束的是**内容矩形**，
  而 Qt 要的最小内容高度是**字体度量行高**，它比 `scaled_font_px` 的**名义 px 更大**
  （实测 Arial/Segoe UI/Tahoma/Microsoft YaHei 四字体，最差约 1.36 倍：scale 160 名义 22px、
  行高 30px）。所以 `+ 2×padding`（12/16/20px）**正是覆盖该差额的必需余量**，去掉它会让按钮
  在**每一档裁字 5~8px**——它不是冗余，是承重件。新增
  `test_push_button_min_height_clears_real_line_height` 把它钉死（反向断言：简化成只剩
  `scaled_font_px("body")` ⇒ 比值退化为 1.0 ⇒ 必红，已按字节实测）。
  ★ 同时更正 `scaled_padding_px` docstring 的因果：它原称「padding 不缩放 ⇒ 内容盒越缩越小 ⇒
  裁字」，并以 `QLineEdit`/表格行举证 —— **实测否掉**。Qt 把这些控件算到刚好装下文字，
  `sizeHint = 行高 + 2×padding + 2×border`，内容盒与 padding 无关（160% 下 padding 取 6 或 10，
  内容盒**都是 27px**），padding 只决定外框大小、加大它只会让控件更高更易被压缩布局挤扁。
  真正防裁字的是 `min-height` 随缩放走，与 padding 无关。另清掉 `PADDING_SIZE` 里零引用的
  `"tight"`/`"md"` 两个刻度。★ 本批**不产生任何视觉变化**：36 次渲染（3 主题 × 3 缩放 ×
  4 控件）像素摘要前后一致 `aa82dccc6c6b87d4`，15 个剥注释 QSS 变体逐字节一致，
  故 `constraints/visual-ref.txt` 无需推进。

### 自 0.15.0 起的全部提交

- chore: 综合整治（功能/门禁/清理/性能/原子写），准备发布 1.0.0
- Guard QPushButton min-height margin and correct scaled_padding_px attribution (#134)
- fix(gui): 布局压缩修复 + 推进视觉回归参考 pin（接住 #130） (#133)
- chore(deps): 一次性对齐质量工具链并同步 4 个工作流的 uv pin（取代 #124/#125/#126/#127/#129） (#132)
- chore(tests): 归一 test_consumer_existence.py 行尾为 LF (#131)
- Refresh finished PDF extraction when semantic dependencies change
- Decode rendered PNGs through the common Qt image API
- Validate default delivery cache inputs and output file receipts
- Refresh reviewed default exports and guard concurrent delivery
- Refresh extraction bodies when rules or quality settings change
- Preserve original row provenance in reviewed cross-page tables
- Retry weak Tesseract output within budgets and retain review alternatives
- Guide HTML extraction with explicit field evidence schemas
- Allow explicit loopback keyless HTML graph extraction
- Track unvisited discovery paths and safely revisit selected parents
- Keep interrupted requests resumable across stop-file races
- Keep OCR adapter guards runnable without optional inference packages
- Preserve uncertain records and improve offline OCR reliability
- Keep OCR pool fault tests independent of optional Paddle installation
- Display pending and unassessed quality honestly in evidence review
- Add source-scoped re-extraction candidates selected by record ID
- Keep AI table headers and units within their own table context
- Assess protected candidates and verify archives before resetting extraction
- Connect explicitly mapped business events to record notification policy
- Complete explicit review of protected re-extraction candidates
- Require consistent virtual-list counts and declared end before completion
- Honor guarded browser viewport and finalize dependency depth verification
- Validate credential key persistence and document dependency depth verification
- Prioritize conflicting review records and reject negated withdrawals
- Align evidence IDs with persisted records and preserve retry edits
- Avoid constructing Paddle models during parent process preflight
- Add bounded versioned cache for AI extraction candidates
- Ground OCR field confidence in regions and expose coordinate uncertainty
- Bound trusted Scrapy execution and verify output before publication
- Reuse guarded rendering for offline Crawl4AI processing
- Preserve reviewed records and isolate reprocessing candidates
- Wait for declared browser data and retain virtual list records
- Bound AI chunks and retain field grounding for review
- Separate evidence quality and correct temporal event semantics
- Capture and replay evidence by record and archived response
- Preserve structured OCR through batch storage and export
- Improve validation, regression, and OCR fidelity
- fix(fetching): measure short response latency with a high resolution clock
- test(browser): verify slow click navigation and refresh acceptance status
- fix(browser): avoid classic command deadlocks during BiDi interception
- fix(ci): register mandatory visual gate in the shared gate inventory
- fix(browser): report safe runtime versions and actionable interception failures
- test: validate Windows junction confinement and audited live market access
- test: make contract and Windows checks executable and gate reviewed visual regressions
- fix(gui): show readable AI acceptance and keep settings usable in small windows
- fix(ai): require a real boolean in structured generation acceptance
- fix(auth): evaluate real HTTP errors and preserve the working pinned async backend
- fix(pipeline): preserve minimal HTTP fetch configurations
- fix(onboarding): keep local input scope and workspace stable in GUI workers
- fix(review): preserve source IR and keep driver probes offline
- feat(onboarding): add evidence-bound starter and explicit local imports
- feat(ai): separate discovery from bounded generation tests and connect decimal cost budgets
- fix(session): surface cookie expiry and prevent expired snapshot recovery
- fix(browser): bound interception startup and diagnose renderer compatibility without account reuse
- feat(workspace): preview and repair declared file references without overwriting configuration
- feat(pdf): review inferred columns and confirm source-preserving table continuations
- fix: refresh persisted run statistics after removal confirmation
- test: exercise terminal progress with explicitly owned Qt widgets
- fix: release GUI test patches before native Qt object disposal
- fix: verify typed exports by business identity under timestamp ties
- fix: finish successful GUI progress and ignore late terminal updates
- fix: resolve PDF acceptance work directories before configuration
- feat: preserve explicit PDF column order and review table continuations
- feat: relocate declared plugin workspace file references safely
- feat: confirm complete record removals with durable presence tracking
- fix: include AI feature in full dependency contract
- fix: align CI feature dependencies and stabilize semantic GUI checks
- fix: keep discovery body requirements optional for fetch contexts
- fix: fetch cursor continuation bodies on every update cycle
- feat: record actual export delivery boundaries and output size
- fix: distinguish boolean changes throughout nested values
- feat: persist record notification thresholds and confirmations
- fix: retain market workers until native thread completion
- fix: stop home animation and dispose test-owned Qt windows
- test: exercise pagination through professional mode controls
- fix: persist cursor cycle history across resumptions
- pagination-diagnostic-compatibility
- pagination-discovery-diagnostics
- feat(exports): deliver record quality and review status consistently across tables
- feat(benchmarks): measure declared-contract valid outputs and first valid result
- feat(notifications): deliver task record changes and retry selected receipts in GUI and CLI
- feat(state): atomically enqueue record changes using shared durable deliveries
- feat(templates): persist scoped fixture checks and quarantine failed recommendations
- feat(diagnostics): persist safe actual browser action boundaries
- feat(pdf): select OCR pages and preserve native geometry and repair evidence
- feat(ai): prefer declared native schemas while retaining local validation
- fix(identity): recognize legacy comments consistently and reset copied origin
- test(gui): retain Qt owner through test session cleanup
- fix(cli): validate workspace arguments by operation
- fix: bind operation AI budgets to actual request accounting
- fix: preserve monitor ownership until native Qt thread completion
- feat: verify and relocate complete workspaces safely
- feat: add reviewed offline component management to GUI
- fix: recover monitoring after concurrent baseline conflicts
- fix: retain legacy GUI task identity across reopening
- Own welcome checkbox before attachment to prevent later Qt style crashes
- Bind delivery receipts to lease ownership and filter eligible backlog before limiting
- Bind document nodes and section ancestry to portable source evidence
- Persist actual workflow step boundaries and retain temporarily blocked work
- Account for cached AI token classes without inventing prices
- Back up and migrate legacy state schemas atomically with version guards
- Report restrictive field contract upgrades before reusing historical data
- Preserve monitor ownership across retries and deferred destruction
- Route monitor probes through guarded egress and track check outcomes
- Guard workspace restores and snapshot live databases consistently
- Bound AI retries and propagate cancellation and uncertain billing
- Share native field contracts and preserve declared empty values
- Keep run comparisons task scoped and make save-as transactional
- Validate template inputs and preserve task choices when composing
- fix: isolate host admission and fairly claim runnable domains
- feat: add durable monitor policies and independent webhook delivery receipts
- feat: show task-bound runtime diagnostics and historical field replay
- fix: preserve document reading order and source locators through exports
- fix: reserve AI budgets atomically and audit every request attempt
- fix: enforce declared AI field types and mark incomplete results for review
- fix: persist monitor deliveries and recover failed notifications
- fix: isolate task observations and retain the latest seen entity values
- fix: preserve zero AI values and recover healthy slow-site admission
- docs: register comprehensive local Full acceptance and runtime boundaries
- fix: compare template structure against the same page baseline
- fix: honor configured proxies and recover public browser tasks with explicit renderer evidence
- fix: preserve PDF processing and resource policy in captured workflows
- fix: close PDF benchmark database connections before returning evidence
- feat: deliver verified announcement product and paper scene templates
- feat: explain market scenarios and verify local evidence claims
- feat: retain PDF table geometry and table-row provenance in archive analysis
- feat: monitor stable business identities and ignore declared noise fields
- feat: explain saved task stages and trial validity in desktop tools
- feat: capture reusable paginated API browser and attachment workflows
- feat: adapt production request admission to responses and local resource pressure
- docs: archive completed optimization records and refresh current guidance
- fix: wire benchmark measurements to actual pipeline lifecycle hooks
- fix: preserve unknown memory summaries and bound GUI analysis inputs
- test: give saved-task dialog regressions a unique collection name
- feat: add saved-task GUI tools with explicit selections and reviewed repair
- feat: analyze native PDF deliveries with page provenance
- feat: measure process-tree resources and first-record latency
- fix: select older project-version deltas only when requested
- fix: preserve CLI compatibility and meaningful login lifecycle checks
- fix(templates): preserve extraction semantics and close optimization scope
- fix(workflows): reverify exports and bind trials to stable component versions
- feat(workflows): ship bounded offline template scenes through existing CLI
- feat(delivery): verify cumulative PDF artifacts and retry selected failures
- feat(templates): capture scoped public tasks with historical trial references
- feat(analysis): produce cited reports from selected verified deliveries
- feat(repair): wire measured candidates through observation and rollback
- feat(ocr): resolve signed offline component runtimes before execution
- feat(metrics): record dependency attribution and unknown frozen baselines
- fix(templates): bind trial completion to captured task input
- fix(gui): drain workers before login and resume scoped failures
- feat(recovery): requeue scoped authentication failures after verified login
- fix(sessions): drain task resources before editing persistent login state
- fix(components): enforce dependency compatibility and recover interrupted activation
- fix(fetching): classify browser escalation and avoid weak-marker false positives
- fix(templates): validate parameters before replacing task configs
- fix(quality): require measured snapshots for LLM repair comparisons
- fix(components): serialize registry commits and restore trusted metadata
- fix(ci): keep JUnit diagnostics outside clean source archives
- fix(ci): verify scroll content and retain platform diagnostics
- fix(gui): synchronize run navigation and UTF-8 worker diagnostics
- fix: synchronize market policy and read encrypted session summaries
- fix: preserve advanced task goals and stable product records
- fix: share guarded dynamic page analysis and restore draft controls
- fix: replace CMS pagination parameters and reject continuation loops
- fix: retain Paddle OCR line boundaries and review uncertain fields
- fix: own PDF scan workers and defer close until threads stop
- fix: compare observed snapshots instead of incremental delivery
- docs: record local optimization rounds and affected desktop acceptance
- fix(runtime): retire terminal worker sessions before starting another run
- fix(gui): make editor navigation and home layout usable at default size
- fix(runtime): distinguish user cancellation and explain incremental results
- fix(gui): manage home AI worker lifetime and preserve exception details
- docs: 登记 0.15.0 本地 Full 实机验收结果与待修问题

## 0.15.0 - 2026-10-01

### 变更

应用自更新线（检查/下载/落地：增量优先＋全量兜底、逐文件清单、默认更新源、清理旧版本、GUI 检查更新）；插件市场多索引 Phase 1（plugins.catalogs ＋ 逐源验签聚合 ＋ CLI ＋ GUI 源管理与信任徽标）；依赖自动检测与安装闭环（含官方源失败后的镜像加速提示）；契约 network.fetch 的 auth 注入补齐；语料级 PII 检测与脱敏；EU AI Act 训练内容公开摘要；基因增强结果接入运行指标；bench 三臂对照量化自适应引擎；GUI 修复（市场橱窗空态、依赖面板退出 abort、i18n 包裹）；隐私收尾（透明日志脱敏 ＋ 签署工具防复发）


- chore(config): **删掉 `updates.confirm_missing_runs`**（一个不生效的开关比没有更糟）——
  它从 v1.1.0（初始历史）起就**只有默认值与一条校验、零消费点**：连它引用的测试文件
  （`test_v110_features.py`）都**全仓不存在** ⇒ "删除需连续 N 次确认"这条不变量**从未实现**。
  ★ 实际保护走另一条路（`run_compare` 两次运行对比：后一次**完成**才确认 `removed`，
  未完成降级 `possibly_removed`），本次**不动**该语义。删除的理由：保留它会让用户**以为**
  调大就更保守（本仓已把"定义但零调用点"当明确缺陷类型，`yaml_editor` 的 `REQUIRED_TOP_KEYS` 即先例）。
  既有配置里若仍有它 ⇒ 一条**未知字段警告**（不是错误），删掉即可。
- chore(release): **新增发布门禁——`## Unreleased` 必须已折进本版本段** —— `bump_version` 只在
  `## Unreleased` **之后插入**新版本段（摘要由提交信息生成），**不会**把正文并进去 ⇒ 忘了折
  = **Release 说明缺整批内容**，而这件事**没有任何别的门禁会说话**（0.15.0 一度就是两段并存，
  本次已手工折进 `## 0.15.0`）。现在 `release.yml` 在**推 tag 时**断言（`check_release_integrity.py
  --require-released-changelog`）⇒ 忘折直接红；开发期不断言（那时 Unreleased 非空是正常的）。

- feat(gui+config): **分页方式可在表单里选**（`source.pagination.location` 由只读透传改为契约声明的下拉：`query` / `body`）—— `CHOICE` 字段**首度真正进表单**，控件类型由**契约**决定（`CHOICE`⇒下拉，其余⇒文本框），下拉里装不下的值**插进去并选中**、**绝不静默改写**用户配置。此前 GUI 用户只能手写YAML 才能用 body 型分页 ⇒ 本版撤回该「做不到」声明并同步文档。
- fix(sources+config): **`location: body` 的 `source.payload` 判据重做——可测且可行动** —— 运行时`dict(payload)` 此前对**非映射真值**（如字符串）抛**无上下文**的 `ValueError`、对 `payload:`（显式 null）抛 `TypeError`；现统一为「必须是**键值映射**或**键值对序列**，**空值当没有请求体**」，并由**同一处判据**在**启动前**（CLI 与 GUI 共用校验入口）与运行时兜底两处报出**指名道姓**的原因。★ 判据边界**逐值实测对齐** `dict()`（两个方向都无假报错 / 假放行）。★ 同时**撤回**本版开发期一度加过的错误判据「`location: body` 必须有 `source.payload`」——运行时**并不**要求它存在（缺省即 `{}`，页码照样进请求体），真实前置是**该种子请求的 `method == POST`**。
- chore(ci): **覆盖率基线按 CI 实测收紧**（`all_source` 73.6→**75.0**、`security_and_state` 90.0→**90.1**、`pipeline_http_sources` 81.0→**81.7**）。口径沿用门禁脚本内既有约定「CI 三平台实测最小值 − 2，**只升不降**」；守卫同步加强为「相对**所有历史快照的逐项最大值**不得降低」。同批更正三处过期登记（`pyproject` 注释里的 66、门禁脚本停在 09-17 的实测块、README/CONTRIBUTING 的 73.6）。
- chore(market): **市场目录补 `creator_fingerprint` ＋ 内置离线快照与跨仓钉值同步** —— 多源聚合的去重键是 `(id, creator_fingerprint)`，目录条目此前**缺该字段** ⇒ 不同创作者的同名插件会被**静默并成一条**；现由生成器写入该字段并用**维护者冷私钥重签**目录，主仓内置快照与 `constraints/market-ref.txt`同步跟升（二者是同一逻辑变更的两半）。

### 新增

- feat(update): **批次 A——默认更新源 + full_fallback 兜底 + 忽略冗余配置 + 打包守卫 + FAULTHANDLER** —— ① `feed_url` 默认值＝GitHub 官方发布页的「最新 release 资产」固定链接（`releases/latest/download`，用户拍板）：每版把 `update.json` 当普通 Release 资产上传即可，**免版本号、免 API、零额外托管**；显式配置仍可指向镜像/本地目录（清单带 sha256 ⇒ 镜像不必可信）。② 清单新增顶层 `full_fallback`（`version/base/name/sha256/size`）：指向「最近一次带全量包的发布」——小版本不重建全量包时，**本机版本不在增量基线内的用户从这里取全量，不会被永久卡住**；`assets` 相应放宽为"与 full_fallback 至少其一"。③ `apply` 在 `assets` 缺失时自动用 `full_fallback`（取数基址用它声明的 `base`），`check` 的 `options` 恒给出增量/全量体积与 `via_fallback` 标注。④ `tools/sign_plugin.py generate-keys` 增加**防误毁守卫**：目标已存在即拒绝（除非 `--overwrite`），**指向市场信任根 `configs/plugin_trust.pub.pem` 则无条件拒绝**（换市场钥匙必须走 ressign_market 流程）——此前默认参数一条命令即可覆盖市场信任根。⑤ `gui-and-browser` CI 作业加 `PYTHONFAULTHANDLER: 1`（崩溃时自动落 faulthandler 段回）。

- feat(update): **三种落地方式全齐：全量·就地替换 / 全量·装到 versions/ ＋ 体积对比文案 ＋ "忽略此版本"** —— ① 新增 `UpgradeManager.apply_archive()`：整包（便携包 zip，**带一层顶层目录** `OmniCrawler/`，由 `build_windows.ps1 --root-name` 决定）**先核整包哈希（来自已签名清单）再落地**，逐成员用**改名让位**写入 ⇒ 不需要先解压出一份暂存（515MB／1.9GB 的包若先解压，峰值磁盘直接翻倍）；② `apply` 新增 `--full`（全量·就地替换，只占一份）与 `--to-versions`（装到 `versions/<新版>/`，应用根那份**原样不动**＝零成本回退，并写 `versions/current.txt`、把就地旧入口改名 `.outdated` 防误点）；③ **增量不可用自动兜底全量**（本机版本不在增量基线内 ⇒ 走全量，而不是永久卡住）；④ `check` 把**增量体积与全量体积并排报出**（照 B 站移动端弹窗的形态），`options` 里给出三种方式各自是否可用与体积；⑤ 新增 `self-update ignore [--clear]`："忽略此版本的更新"——记录时**必须先读更新源**拿它当前给出的版本（不接受随手填，避免忽略了不存在的版本导致永远收不到提示），同一版本不再提示、出现更新的版本自动恢复。验证：`tests/unit/{cli,services,config}` **545 passed**；静态自证 **17/17**。

- feat(update): **就地替换引擎：改名让位 + 待清理挂账 + 变更包增量落地** —— ① `UpgradeManager.apply()` 从"先复制一份备份再覆盖"改为**改名让位**：旧文件改名成 `<原名>.old-<随机>`（原名随即空出）→ 写新文件 → 删除改名出来的旧文件，因此**磁盘上不再有第二份副本**，回滚也不再靠复制备份，而是"删新文件 + 把 `.old-*` 改名回去"（同卷 rename，瞬时、零额外空间）。② 新增**待清理清单** `<应用根>/.updates/pending-cleanup.json`：Windows 不允许删除正在使用的文件（实测 `WinError 32`）⇒ 删不掉就挂账，**下次运行时自动清**（幂等、尽力而为、`--dry-run` 不清理）。③ 新增 `stage_members()` 与 `apply` 的**增量路径**：更新源若提供"相对当前版本的变更包"（`payload.delta[当前版本]`）⇒ 只下这个包（几 MB），逐成员对**已签名清单**里的 sha256 核对（变更包自身无需签名，改一个字节即整包拒绝），只替换**本机确实不同**的那些文件。④ 处理 `payload.deleted`：本版已移除且本机仍残留的路径会被删掉；删不掉同样挂账。★ **实测支撑**：直接覆盖正在运行的 exe ⇒ `PermissionError: 5`；改名 ⇒ 成功（用"正在运行的 exe"做忠实模型所得——用普通句柄测会得出误导结论）。★ **反向断言**：`test_apply_leaves_untouched_files_alone` 断言未变文件的**内容与 mtime 都原封不动**；一旦实现退化成"把包里所有成员都写一遍"，该用例立刻转红。验证：`tests/unit/cli` + `tests/unit/services` **339 passed**。

- feat(update): **应用自更新第二批：内置信任根 + 逐文件清单（只下变化文件）+ 维护者签名工具** —— ① 更新信任根**随包内置**（`configs/update_trust.pub.pem`，指纹 `bf981f1d…`）并默认接线，用户通常只需填 `feed_url`；它是**刻意独立于市场信任根的另一把密钥**（市场根授权"沙箱内的插件"，更新根授权"替换应用本体"，权威不同级、不可互替）；② `update.json` 新增可选 `payload` 段：**逐文件 `sha256+size` 清单**、`delta` 变更包、`deleted` 移除清单；③ `self-update check` 现在会**比对本机每个文件的实际哈希**（只读清单里出现的路径，**不扫** `work/`、`data/` 等用户目录），直接给出"需更新 N/M 个文件、共 X 字节"——515MB / 1.9GB 的便携包，常规版本升级通常只需几 MB；④ 新增 `tools/build_update_manifest.py`：维护者本机从解压载荷生成清单 + 组装 + ed25519 签名（冷私钥**只读入内存**，绝不打印/入仓）；⑤ 信任根来源支持 **PEM 文本 / PEM 路径 / base64 / `hex:`**（以 `.pem` 结尾但文件缺失会**显式报错**，不回落成 base64 解析——否则症状会指向错误的排查方向）。**实证**：把"哈希相等才跳过"弱化成"存在即跳过"⇒ **3 条用例转红**，字节级还原后复绿；并修掉一处实测踩到的缺陷——`payload.deleted` 若用"清单内文件"判断存在性，会让"需要清理的残留"**恒为空**。

- feat(update): **应用自更新接线（issue #88 第一片）** —— `services/updater.UpgradeManager`（签名升级包的 stage/apply/回滚）此前**零调用点**：机制在，运行期却没有任何办法把应用升到新版本。本片把它接成可用能力 `omnicrawler self-update check|apply`，且四条判据都做成**能失败**的：① **没有默认信任根、没有"跳过验签"开关** —— 未配置 `self_update.trusted_public_key` 或 `feed_url` 即报"已禁用"（退出码 2），**不**降级为不校验（§10.7 安全不降级）；② **更新源被改动即拒绝** —— `update.json` 的签名覆盖除 `signature` 外的全部字段，规范化方式与升级包 `upgrade.json` **逐字一致**（故两者共用同一信任根），并做了反向断言（关掉验签后同一份篡改文档会被接受 ⇒ 证明该判据承重）；③ **更新源不绑定任何托管方** —— 基址可配（远程目录或本地目录），core 不认识特定服务的 API（§10.7 明列不做「core 硬编码 GitHub API 调用」），本地目录形态顺带让离线/内网镜像开箱可用；④ `apply` 是**破坏性**动作 —— 必须显式 `--yes`（沿用 `core.safe_action` 判据），`--dry-run` 一个字节都不写，覆盖前备份到 `<应用根>/.updates/rollback/`，受保护路径（`work`/`data`/`output`/`logs`/`.omnicrawler`/`PORTABLE.flag`）越界即整包拒绝。取回复用**市场同一条受控出站读**（egress 未注入即拒网 / 认 `http.proxy` / DNS 逐地址尝试可回退 IPv4 / 重定向仍过策略），不再长出第二套代理与重定向处理。顺带把「版本比较」由 GUI 的两处实现收敛为 `core/versions.py` **单一真源**（GUI 侧转出别名，杜绝第三份实现漂移；实测订正了 docstring 里"非数字段当 0"的错误说法——真实语义是整段连同位置丢弃）。

- feat(deps): **自动依赖检测与安装闭环**（`00d4165`）—— 把「检测到缺失 → 提示 → 是否安装 → 装好 → 复检」全收进产品内，用户只做一次是/否判断，不必再去命令行 `pip install`。六层落地：① 插件市场页**打开即检测**的只读徽标（缺声明依赖时画 `[缺依赖 N]`，齐全静默、绝不弹框）；② 运行前预检双弹框（**原生依赖**缺失判 `error` 并**阻断**运行，**插件声明依赖**判 `warning` 只提示、不阻断 —— manifest 声明的是依赖全集，本次未必用得到）；③ 多源顺序回退安装器（`services/dependency_installer.py`：**官方源恒为首选**，失败后按健康分在镜像间顺序回退；每个源单次 `--index-url`，**杜绝跨源混版**；失败三分类 NETWORK / VERSION / CONFLICT，**版本缺失与约束冲突不摘健康源**；超时按包体积自适应——先 dry-run 取下载体积估算，重型包给更高上限并**把超时归因到大包而非误判源不可用**；装后一律用 `importlib.metadata` **复检实际版本**，绝不把「装完了」当「装对了」）；④ 镜像启用的**候选清单**与一键启用补丁（`services/mirror_presets.py` 只给纯函数，默认配置无 `mirrors` 节 ⇒ 引擎零开销直通官方，**绝不偷偷导流**）；⑤ 功能设置页「**环境与依赖**」面板（原生组件只读徽标 + 就地安装，打开只探测、点击才装）；⑥ 随附文档与配置示例
- feat(deps): **官方源失败后的「启用镜像加速」提示**（`b0320e5`）—— 提示**只在真实安装失败、且该轮到镜像源的那一刻**弹出，判据为纯函数（三个条件同时满足）：安装确实失败、当前**尚未启用**镜像、失败归因里有**官方源**的**网络类**失败（连接超时 / 传输故障）。**版本类失败（源可达但无该版本）与约束冲突不弹** —— 换镜像救不了，弹了只会误导。用户点「启用并重试」⇒ 写入预置镜像组并**在同一轮内立即用镜像源重试**（官方仍居首位，健康时不会被绕过）
- feat(plugins): **声明式视图 text 输入组件 + `view.progress` 进度推送**（`528cedc`）—— U4/U6 收口，插件面板可声明文本输入项并向宿主推送有界进度

### 修复

- fix(deps): 「环境与依赖」面板关闭时**未 join 后台线程**，导致在扫描线程仍在运行时销毁 QApplication 会 `abort`（实测为非确定性崩溃，破坏后续测试与退出）；现统一跟踪存活线程，关闭/销毁前 `requestInterruption` + `wait`（`78779a6`）

### 文档

- docs(contract): `PLUGIN_CONTRACT.md` 补全 `network.fetch` 的 `auth:{secret_ref, header}` 注入契约表述 —— 该注入**已实现**（宿主代理侧解析密钥并注入请求头，插件进程永不接触明文，注入头值不进审计/日志）



### 变更

- fix(update): **落地端三处硬化 + 变更包产出端 + 删掉 `full_fallback` + Linux/macOS 版本无关入口** ——
  ① ★ **数据根不再跟着版本走**：`--to-versions` 把新版装进 `<安装根>/versions/<版本>/` 后，
  经启动器运行时 `application_dir()`（＝`sys.executable` 的父目录）也随之指向版本目录，
  而冻结包**一定**把数据根设为它 ⇒ 用户的 `work/`、`data/` 会写进版本目录，**下一轮
  `cleanup --yes` 按"除当前版外全部删除"把它们一起 `rmtree` 掉**（实测可复现；Windows 的
  启动器已上线 ⇒ 这条路径**今天就在产品里**）。新增 `install_root()`（安装根 ≠ 运行目录，
  解析顺序＝启动器传入的环境变量 → 运行目录的父目录名为 `versions` 时上溯 → 就地重合），
  数据根改跟安装根；并加**拒删守卫**：含非空 `work`/`data`/`output`/`.omnicrawler` 的版本目录
  不进入可清理集合、如实报出（判据刻意不含 `logs`，否则每份版本目录都受保护、清理功能形同废掉）。
  ② ★ **权限位往返**：zip 把 `st_mode` 存在 `external_attr` 高 16 位，而客户端**从没读它**，
  一律按新建文件的默认模式写出 ⇒ **Linux/macOS 上经变更包或整包替换后的 `omnicrawler`
  变成不可执行**（整包路径同病）。现在在改名落地前把模式落到临时文件（仍是一次原子替换），
  并钳制 `& 0o777` **丢掉 setuid/setgid/sticky**（变更包不签名 ⇒ 不可信容器）。
  ③ ★ **删掉 `full_fallback`**：它存在的唯一理由（"小版本不重建全量包"）**从未实现**
  （每版都无条件构建并发布六份全量，v0.14.0 实测 ≈6.4 GB），而它的跨版本兜底会把应用
  **静默降级成旧版**却把版本号报成新版（`--to-versions` 还会把版本号写进 `current.txt`）——
  一个错误的状态比没有自动路径更糟。缺本平台本版本键 ⇒ 明确报出缺哪个键并给两条已文档化的
  替代路径；`assets` 放宽规则一并撤回（现在必须非空）。④ ★ **本地损害自愈**：
  `plan_payload` 把"本机没有的文件"一律算进 `missing_locally`（与基线无关），而变更包只装
  "相对基线变化过"的成员 ⇒ 用户删过/被隔离过一个"两版间未变"的文件后，整次更新**硬失败且
  不自愈**。现在缺成员 ⇒ 自动降级走全量并报出缺失路径。⑤ ★ **变更包产出端**
  （`tools/build_update_delta.py`）：`payload.delta` 此前只有消费端、**没有任何产出端**
  ⇒ "小版本只发增量、老用户不必下整包"这条路径永远走不到。由 **本版归档 + K 份旧版已签名
  清单** 算出（**不需要重建旧版本、也不需要旧版字节** —— "哪些文件要下"靠逐文件哈希，
  旧哈希就在旧清单里），单次遍历归档、成员时间戳固定（产物可复现）、权限位随包携带；
  基线窗口 **K=3** 由 `release.yml` 从 tag 列表推导；`payload.deleted` 改为**累积**语义
  （`⋃(旧版 files ∪ 旧版 deleted) − 本版 files`），删除清单**刻意不放变更包里**（包是不可信容器）。
  ⑥ ★ **Linux/macOS 的版本无关入口**：此前 `--to-versions` 因"消费者只有 Windows 启动器"
  被明确拒绝（Linux 的入口是安装期烘死的绝对路径，都指向就地那份）。现在随包发
  `OmniCrawler-launcher` / `omnicrawler-cli-launcher`（POSIX `sh`，读**同一份**
  `versions/current.txt`，指针无效/目标不可执行 ⇒ 回退就地那份，并把 `OMNICRAWL_INSTALL_ROOT`
  交给子进程），`install-user.sh` 的桌面条目与 PATH 软链都指向启动器 ⇒ 拒绝同批撤回。
  ⑦ ★ **启动器绝不退役**：退役名单此前含 `OmniCrawler-Launcher.bat` —— 启动器是**版本无关**
  的入口（读指针），把它改名 `.outdated` 等于把"唯一能启动应用的入口"藏起来；现在按**目标
  平台**给退役名单，且只含具体版本的二进制。⑧ ★ **macOS 能力声明收口**：`apply_archive()`
  只认 zip 而 macOS 主产物是 dmg（Release 无 zip/tar.gz）、`browsers/` 在 `.app` 之外、
  ad-hoc 签名会被改坏 ⇒ **自动落地在 macOS 上根本跑不起来**，而我们**已经在发**
  `update-macos-*.json` —— 等于对一个装不上的平台声明"可更新"。新增 `AUTO_APPLY_PLATFORMS`
  能力表 + 清单 `auto_apply` 字段（与能力表**取与**，声明 true 也不越权）+ 客户端
  `manual_install` 呈现，三处一致：**只报"有新版"并给出要下载的文件名与体积**。
  验证：`tests/unit/{services,cli,core,utils,gui,tools}` **1832 passed, 23 skipped**；
  并逐条做**反向断言**（装回缺口 ⇒ 必须红 ⇒ 字节级还原）：数据根退回 `application_dir()`、
  去掉清理守卫、关掉自愈、启动器丢掉 `#!/bin/sh`、启动器混入 `pipefail`、清单谎称
  `auto_apply: true` —— 全部转红。静态自证 **17/17**；`check_linux_delivery` 通过。

- refactor(release): **更新清单改为在「打包那一刻」就地生成，并按 (平台, 版本) 分成六份** —— ① 清单生成从聚合 job 搬进三个构建脚本末尾（`build_windows.ps1` / `build_linux.sh` / `build_macos.sh`）：归档刚写完就在本机磁盘上，逐文件 sha256 直接**从归档流式**读出来（tar.xz 顺序读、内存恒定、**不落第二个解压目录**），不必再把 2 GiB 归档在聚合 job 下载+解包一遍；② 新增 `--payload-archive` 直接吃**发布用的那个归档**（顶层 `OmniCrawler/` 自动剥掉；多顶层目录**拒绝**、`work`/`data` 等受保护顶层**拒绝**）—— 这样清单与**归档本体**逐字节一致，不再依赖「打包时排除了什么」这条隐含约定（tar 排除 `OmniCrawler/logs`、zip 排除顶层 `logs/`，两处不同步时增量校验会**很晚**才失败，用户侧才发现）；③ 文件名从 `update-<平台>.json` 细化为 `update-<平台>-<版本>.json`（Standard/Full 的 `runtime/`、OCR 载荷不同 ⇒ 逐文件清单也不同），客户端按 `update-<平台>-<版本>.json` → `update-<平台>.json` → `update.json` **逐级回退**；④ 清单新增自述字段 `edition`，与 `platform` 一样**交叉校验**（不符即拒绝，fail-closed —— 把 Full 的清单套在 Standard 安装上会白下或漏文件）；⑤ `check`/`apply` 的结果新增 `feed_document`（**命中哪份清单**），出问题时第一句话就能答；⑥ 签名工具支持 `--editions` 网格：**一条命令签完 三平台 × 两版本**（缺席的跳过并列出，`--strict` 则缺一份就红），404 与「文件在但坏了」按**状态码**区分（不看错误文案）；⑦ `--notes-file` 走 UTF-8 文件而非命令行参数（Windows PowerShell 5.1 传非 ASCII 参数给原生 exe 会按控制台代码页转码，中文变 `??`）。验证：`tests/unit/{tools,cli,services,utils}` **105 passed**；静态自证 **17/17**。

### 修复

- fix(release): **发布前审计补两处"包看起来正常、能力却缺席"的缺口** —— ① **便携包此前不含 `market/` 离线快照**（三个构建脚本只拷 `configs/docs/examples`，而代码默认 `plugins.bundled_catalog_dir: "market"`）⇒ 无网环境下市场面板没有兜底、与《优化方案》§十承诺不符 ⇒ 三个构建脚本各加一个目录，并在 `check_release_integrity.py` 的便携深检里**钉死必需数据件**（`configs/update_trust.pub.pem`、`configs/plugin_trust.pub.pem`、`market/catalog.json`），配 3 条反向断言（缺任一 ⇒ 深检必红）；② **`self-update apply --to-versions` 在非 Windows 上明确拒绝**：该布局的消费者只有 `OmniCrawler-Launcher.bat`（读 `versions/current.txt`），Linux/macOS 静默产出"装了但没人会启动它"的布局比拒绝更糟 ⇒ 现在报错并建议 `--full`（Linux 侧包一层解析脚本属后续项）。另：更新源文档示例里的版本号改为版本无关，避免每次发布被 churn 并触发硬编码告警。

## 0.14.0 - 2026-09-24

### 变更

内置模板治理与市场迁出（模板库 78→41，站点适配器 15 个只留市场）；§十 P2 三片（view.richtext 受限长文本组件 + issue-wishlist/community-guide 两个官方 view 插件上线）；§十一 U1-U4/V1/V2/Q1 八项代码侧收口（登录会话 headed Playwright + AES-GCM 会话加密 + QtCharts + QML 试点不打包）；审查记录 §2.4 三条遗留闭环（TOFU 补钉 / yaml_editor 全段校验 + REQUIRED_TOP_KEYS 强制 / settings 私有调用清零）；四处 CI 漏网修复与投稿链路 LF 规范化

### 变更

- feat(gui): V1 可视化补齐 —— 结果页「字段完整率」由**进度条拼接**改为 **QtCharts 水平条形图**；「任务历史」新增耗时趋势、「变更监控」新增差异概览。前置测量（§9.4 #5）实测：`PySide6` 元包已连带安装 Addons，**零新增依赖**，QtCharts 运行库约 2.4 MB；缺 QtCharts 时自动回退进度条视图并给出可行动安装提示。图表颜色全部走语义令牌，并把数据写进 accessibleDescription（不让可视化变成无障碍净损失）
- feat(gui): V2 设计系统深化 —— 卡片阴影收敛为 `design_system.shadow_effect`（层级表唯一真源）；首页三级字号/留白层级拉开（12/15/34，hero 高度进令牌层）；空态统一 （`sync_list_empty_state`，模板市场与本地市场两个 pane 接入）；**视觉快照复活**：修复长期静默失效的 stale 用例与坏掉的对比路径（`QPixmap.save(BytesIO)`），基线不入仓并机械排除，11 个既有控件改码前后**逐像素 0.00% 差异**
- feat(gui): Q1 QML 试点 —— 新增「市场橱窗（QML 试点）」页（QQuickWidget 嵌入，仅新增页面、不动存量 QWidget 视图）；前置两条实测成立（令牌→QML 渲染连通且跟随主题；离屏可渲染可截图）。实测记录：PySide6 6.11 的 `qmlRegisterSingleton*` 不接受文档签名，改用 root context 属性注入；`Property` 必须是**类属性**（实例 setattr 不会被注册），且必须有 `notify`；缺 QML 运行时显式降级；打包 spec 已收集 QML 页面文件（QML 运行期 ≈45 MB 未压缩，是否进入发布集属维护者决策）
- feat(gui): 「工具 → 登录会话」独立导航页 —— 需要登录的站点可**在浏览器里登录一次、之后采集免登录**（headed Playwright 登录窗口 + 会话列表；程序不代填密码、不代过验证码、不读取或显示 cookie 内容）
- feat(fetching): 登录会话的 storage_state 路径规则收口为唯一真源（`fetching/session_state.py`），爬取侧与登录侧共用同一份快照；快照文件名改为「账户前缀 + 身份摘要」，**代理（可能内嵌用户名口令）不再出现在文件名里**
- feat(fetching): 会话桥 `fetching/session_bridge.py` —— 登录后的 cookie 按域名归还给 HTTP 引擎；**只归还目标站点**（任务声明的种子域名 + 登录地址），第三方域不进 cookie 罐；没有匹配项、目标站点集合为空、快照不可解析时**显式报错**，不静默通过
- docs(security): **显式声明**登录会话快照 `sessions/*.playwright.json` 为**明文 JSON**，仅靠文件权限（类 Unix 下 `0600`）与目录隔离保护，请勿置于同步盘/共享目录；用 AES-GCM 包装该快照列在后续批次，首期不做但**不静默**
- feat(plugins): 运行前预检插件声明的依赖（缺失时给出可操作提示；warning 不阻断，因为 manifest 声明的是依赖全集而非本次配置所需；issue #75 §D）
- feat(plugins): 运行期插件调用统一携带 `run_id`（此前只有 processor 载荷有）—— 插件据此把报告/统计按 run 分桶，而 `state` 仍跨 run 供增量；`view.*`/`resource.*`/`capability.*` 不带（issue #74 §6）
- feat(plugins,gui): 文件型插件源可接入 GUI/CLI —— 插件 `source.kind` 不再强制 `seeds`，且 seed 载荷注入 `source.file`/`files` 与工作区（issue #75）
- fix(plugins): 插件源入口收紧为「工作区内 + manifest `input_files` 白名单 + 已声明 `files:read`」，越界与未声明一律拒绝，不再静默回落（对齐 issue #74 §2、#75 §B 的白名单与越界拒绝要求）
- docs(plugins): `PLUGIN_CONTRACT.md` 固化 `source.seed` 载荷与入口解析契约（此前无承载位）

## 0.13.1 - 2026-09-20

### 变更

- fix(core): mypy 在 Linux 上判红 `ctypes.WinDLL`；并把 mypy 的分析平台钉成 CI 那一个
- fix(core): Windows 专属的 COM 管道不再拖垮 Linux 覆盖率门禁（逻辑改为全平台可测）
- fix(linux): $VAR 紧跟全角标点必须写 ${VAR}（bash 3.2 会把多字节字符吞进变量名）
- fix(linux): 卸载的数据根检测在 bash 3.2 下静默终止（macOS CI 抓到）
- fix(linux): 就地重跑必须跳过复制而非报错（与方案 §2.1 及文档声明一致）
- feat(windows): I2 首启可选的桌面/开始菜单快捷方式（默认不勾）
- feat(linux): I1 用户级安装（应用菜单条目 + hicolor 图标 + 可干净卸载）
- test(branding): B5 补 —— README 片段引用的文件必须在两仓各自解析得到
- test(branding): B5 跨仓一致性断言（两仓品牌文件逐字节相同、清单双向覆盖）
- branding B3: 主仓门面（41 资产落位 + README lockup + 许可登记 + 入口指引收口）
- branding B2: 二进制图标（4 spec icon= 接线 + 构建产物图标守卫）
- branding B1: 运行时图标接线（窗口/托盘 setIcon + desktopFileName + 9 资产落位）
- feat(extraction): 走查 R5.2 —— 分页信号落成契约形状，iframe 给出定位信息
- feat(extraction): 走查 R3.6 —— 值写在 class 名里的元素能枚举、能取值、能映射
- fix(extraction,core): 走查 R4.3 —— 地址类字段归一为绝对 URL（只补全、不改写）
- feat(extraction,cli): 走查 R4.2 —— JSON 记录路径改候选打分，单对象不再取错
- feat(ai,services): 走查 R4.4 —— AI 的 config_patch 要么接上、要么如实说
- feat(cli,services): 走查 R5.1 —— transform 排序与分组聚合，并撤回过时的「做不到」
- feat(cli,services): 走查 R3.3/R4.1 —— 需求语义有承载、做不到的会说出来
- feat(extraction): 走查 R3.2 —— 交互信号要么变成动作、要么变成明确告警
- feat(extraction,cli): 走查 R3.1 —— auto-analyze 不再无条件用浏览器（保留 --always-browser 逃生阀）
- fix(extraction): 走查 R3.4/R3.5 —— 字段命名纳入祖先类名、恒定列不再被当噪声删掉
- fix(cli,quality,extraction): 走查 R2 —— 让提示指向真因（R2.1–R2.3）
- fix(quality,security,pipeline): 走查 R1 —— 让交付层说实话、默认拒绝状态变更 URL（R1.1–R1.4）

## 0.13.0 - 2026-09-17

### 变更

- feat(tools): 公网原场景受控复测（W5.1 / N1b）—— 三条判据实测全绿
- feat(ci): 离线运行级验收（W3.4）+ 覆盖率基线按 CI 数字收紧（W6.2/W1.3）
- fix(tests): 补 W4.2 漏掉的契约同步 —— release.yml 的 build_python_version 消费者 4→5
- fix(packaging): macOS 包内 tesseract 钉到 @loader_path —— 修「自称自包含却不自包含」（W4.2 第三轮）
- fix(release): 归档冒烟补 Linux 运行前提、并把 runtime-verify 接进来定位 macOS（W4.2 第二轮）
- feat(release): 归档级便携冒烟 job —— 在全新 runner 上把「已上传的归档」再跑一遍（W4.2）
- fix(cli,docs,test): 按作者指南实测出的三处缺口（W3.5）
- fix(packaging): 把 `_ssl` 的 OpenSSL 依赖**钉到 @loader_path**（W4.1 第五轮）
- fix(packaging): 修 macOS 修正脚本的"正确 OpenSSL 从哪来"（W4.1 第四轮）
- fix(packaging): 修 macOS Full 版 `_ssl` 绑定到 cv2 自带 libcrypto 的问题（W4.1 第三轮）
- fix(packaging): 六个便携 spec 排除 nltk —— 修「打了包但 app 起不来」（W4.1 第二轮）
- fix(packaging): 便携 spec 显式声明 ssl/_ssl —— 修 macOS 便携包「启动即崩」（W4.1 抓到）
- ci(release): 手工派发只留 artifacts、不建 Release（W4.1 / 决策 #3）
- fix(gui): 「先记运行归属、再启动」—— 修掉 `start()` 同步到终态时的归属竞态（CI 根因）
- fix(gui): 初始化 `_running_task_id` + 去掉入口用例的运行态竞态（CI 抓到 1 处）
- test(browser): 事件驱动懒加载**定论** —— 平台能力已验收 + 产品动作已知限制（W3.3 / §5.2 #7）
- feat(pdfx): 基准扩三种形态 + 「页码等于真值页」判据（W3.1 / §5.2 #5）
- feat(pipeline): 分页完整性判据 —— 「访问 N 页却只交付 M 条」必须可见（W3.2 / §5.2 #6）
- fix(pipeline): 审计 medium/low 按「影响正确交付」筛选复核，修 5 条（W6.4 / §5.5 #18）
- fix(cli): 两条入口共用启动日志，行为一致（W6.7-④，§5.7 最后一个小项）
- refactor(gui): 运行状态**词表统一** —— 五份表并成一处，partial_success 不再被压平（W6.7 主项）
- refactor(cli,gui,ci): §5.7 三个小项收口（W6.7 ②⑤⑥）
- fix(core): 显式收窄可选依赖返回值 + 新增「缺依赖环境」的 mypy 门禁（CI 抓到 2 处）
- fix(tests): 让既有基准用例造「可比对」——W6.6 契约变更的配套更新（CI 抓到 4 条）
- refactor(gui): `_repolish_widget` 两处重复实现下沉为 design_system.repolish_widget（W6.7-①）
- fix(tests): 字体动态检查改走子进程真实平台，并订正环境表述（本机 full 版）
- fix(tests): 删掉不可移植的字体反向探针（CI 实测：`inFont` 只能证「有」）
- feat(benchmark): 基线记录带「输入快照」+ 四维可比性判定（W6.6 / §5.2 #8 前置）
- chore(licenses): mermaid/echarts 的许可正文随仓分发 + 机器守卫（W6.1 / §5.6 #23）
- fix(gui): 等宽字体补 CJK 回退 + 机检替代人工截图（W6.5 / §5.3 #10）
- chore(mypy): 严格范围扩到 core，并把范围守卫泛化（W6.3）
- fix(gui): 表单同步不得静默丢字段 + W2.2 端到端收官（§5.3 #9 收口）
- feat(gui): 字段表新增「属性 / 取值方式」两列 —— 表单终于能建出「元素自身属性」规则（W2.2 下半 B）
- fix(gui): 选择器是否必填改由「取值位置」契约判定（W2.2 下半 A）
- feat(core): 字段「取值位置」契约 —— 把形状与键名收成单一真源（W2.2 上半）
- docs(coverage): 同步覆盖率阈值 66% → 73%（文档↔代码第二真源守卫抓到的）
- chore(ci): 覆盖率 ratchet 按 CI 跨平台实测收紧（W1.4，原「本地实测 − 8」前提已被推翻）
- fix(ci): Windows 控制台编码**根治**（job 级 `PYTHONIOENCODING=utf-8`）+ 机器契约（W1.3d）
- fix(ci): 门禁打印必须 ASCII 安全（修 Windows 崩溃）+ 浏览器下限按实测校准（W1.3c）
- feat(pdfx): OCR 空白归一按**来源**默认生效，不再要求逐字段声明（W2.1，§5.8 #24）
- fix(ci): coverage json 只取数据、判定交给门禁（W1.3b）
- fix(ci): 覆盖率门禁认环境——浏览器专属下限挪到能达成的 job（W1.3a，**不降标准**）
- fix(runtime): 关闭时回收 worker 子进程——POSIX 僵尸会让「已退出」被误判为资源残留（W1.1b）
- fix(convertx,ci): 缺可选后端时自诊断 + CI 装 storage extra（W1.2）
- fix(runtime): worker 的 UNIX 域套接字改到短路径——深工作区不再起不来（W1.1）
- fix(extraction): 单页模式不再静默丢短值——旧的长度判据同时误伤数据、还留下一个脏值
- feat(pdfx): PDF 侧质量基准——判据「要么对，要么进复核」+ 反例集 + 真 OCR 集成
- test(gui): 修阶段 1 用例的顺序依赖——断言范围收到「本次抓取」
- fix(gui): 接线 `BackgroundWorker.cleanup()`（悬空钩子落地）+ 补 i18n 门禁漏项
- fix(licensing): 补随包字体的 OFL 许可文本与声明——原先只声明了三分之一
- fix(gui): 变更监测关窗后不得留下在飞工作——补取消/等待入口 + 关闭后不再启动检查
- fix(packaging): install_windows.ps1 补 Python 版本闸门 + 复核 audit-20260805 余下 9 份报告
- feat(pagination): 分页形状收成唯一契约 + 表单可 author 分页（含游标）
- feat(gui): 表单可选「数据来源」——从零在表单里建出 API 任务
- feat(release): 产物依赖与锁的严格对账——wheel 的 Requires-Dist ↔ uv.lock 逐条比对
- feat(benchmark): 质量基准扩到 4 个任务 / 3 种取数形态（N1a 覆盖面露口）
- feat(gui): 表单接上产品自带 DOM 分析器——「分析页面并填字段」
- feat(gui): 表单可创建「列表」任务——补上列表项选择器入口，闭环上一轮登记的能力缺口
- test(gui): 补「经 GUI 表单创建任务」证据；顺带暴露一处能力缺口
- fix(extraction): 自动配置不再丢「链接外字段」，也不再拿侧边栏当列表（N1c 两项）
- refactor(fetching)+chore(lint): 导入块内不再夹 LOGGER；E402 预算 59 → 45
- feat(pdfx)+docs: `--config` 位置自由；走查文档样本数字纳入门禁校验
- fix(pdfx): 数值 token 改「结构判定」——OCR 千分位误读不再被静默截断成错值
- test(browser)+refactor(fetching): 补「滚动加载」固定样例；浏览器启动参数收口为单处真源
- test(browser): 补「动态页面→分页→去重」固定样例（N2 最后一条部分验证收官）
- feat(tools)+docs: 走查资产跨机可用（按平台隔离、缺依赖降级、接入既有安装路径）
- feat(pdfx): OCR 空白归一做成字段级显式开关（默认关，语言感知）
- feat(tools): 人工走查做成可复用资产（固定样本 + 隔离工作区 + 可复制记录表）
- fix(cli): 让 `omnicrawler pdf --config X <stage>` 真正可达（自定义 PDF 项目）
- test(pdf): 补「附件→PDF/OCR→复核」端到端（自动部分）；账本拆成自动/人工两条
- feat(quality): 首轮同步标记为「基线」并把提示决定权交给消费方（用户拍板方案 C）
- docs(compliance)+test: 按实际实现修正 INV-008 声明，并补齐 INV-004/INV-008 的真实证据
- fix(gui): 取消不再被呈现为「错误」——独立终态 cancelled（用户拍板方案 A）
- test(isolation): 真实入口用例改用 monkeypatch 打补丁，避免类属性泄漏到同进程后续用例
- test(integration): 补 GUI 真实入口用例——点「运行」按钮 → 子进程 → 结果页可见
- test(integration): 补「长任务→GUI 停止→重启恢复」端到端；登记"取消被呈现为错误"
- test(integration): 变更工作流补「差异导出」端到端；更正账本中"导出产物未见"的误判
- fix(quality): 变更识别认中文字段键，并补变更检测端到端证据（含 INV-008 缺口登记）
- docs(ledger): API 工作流升级为含 GUI 运行路径已验证；登记 JSON 模式校验缺陷（已修 4a546ec）
- fix(gui): 校验按抽取模式区分——合法 JSON 配置不再被「选择器必填」挡在门外
- test(integration): GUI 闭环补两条——列表→详情两级抓取 + XLSX 可重新打开
- test(integration): 补 GUI→真实子进程→本地站点→结果可见→进程退出 的闭环证据
- docs(ledger): 登记 GUI 配置往返静默降级（已修 a5bdfbd）与 GUI 闭环证据缺口
- fix(gui): 配置往返不再用硬编码默认值覆盖透传键——修复 GUI 运行静默降级
- build: 让便携产物消费锁定依赖
- fix(pipeline): 重建增量游标分页链
- fix(extraction): 真实校验 JSON 自动配置
- fix(fetching): 超时DOM恢复不再伪造成功状态
- fix(pipeline): 避免重定向目标重复交付
- feat(quality): 收紧任务交付验收判据
- fix(pipeline,sources): 分页不再用"点击下一页"动作；浏览器源可翻页且子请求继承渲染
- fix(fetching): 等待条件超时不再当作抓取失败——改用已加载 DOM 继续
- fix(security): apex 与 www 视为同一站点，redirect 不再被判「超出种子站点」
- fix(extraction,templates): 真实用户场景测试驱动的缺陷修复
- chore: `.audit-tmp/` 纳入 .gitignore（与 `.test-tmp/` 同性质的临时目录）
- fix(gui): audit-20260805 逐条复核完成——45 个标题全部给出结论，21 条「仍存在」全部修掉
- chore(mypy): 严格范围扩大到整个 gui 包——量化门禁最后一项未启动项收口
- feat(market): 离线可用纳入机器验证——把「不适用」与「通过」分开
- feat(benchmark): 数据完整性与准确性基准——补上「可复现任务基准」的质量侧
- feat(market): 内容质量可机器验证——补上信任档位输入的生产者（本项目第 5 例「定义了没有生产者」）
- perf(gui): 三个未接线 worker 逐项测量后定论——一个接线、两个判定不接线
- refactor(cli): P2-4 入口收敛——pdf 提为一等子命令、镜像补齐 3 个入口、工作台入口统一
- ci(deps): P1-2 uv.lock 接入 CI——补齐「按锁文件可复现」的两条验收
- fix(security): P2-5 TLS 校验降级的作用域收紧——关掉校验不再等于对所有目标降级
- fix(reliability): 取消不应把待抓页面判成终态 blocked——否则 resume 静默丢页面
- chore(maintainability): 门禁清单唯一化 + 自证入口唯一化（主线第 4 步·三件套）
- fix(reliability): 取消真实有效 + 中断可恢复——补齐可靠性闭环（修三处真实缺陷）
- fix(reliability): 异常不再伪装成功——填上早已定义却从未发出的 partial_success
- fix(i18n-gate): 门禁真正跟踪三引号串——修 docstring 续行误报（并补门禁自测）
- fix(benchmark): 可复现基准与公平对比——档位真生效、指标不再恒 0、基线只取可用运行
- feat(gui): 三态统一（错误不伪装成没数据）——主线第 3 步补完
- feat(a11y): 存量收敛至零 —— 16 文件补 18 处无障碍名（主线第 3 步·收官）
- feat(a11y+style): 内联样式改设计令牌 + 补 a11y（主线第 3 步·第三批）
- feat(a11y): 高频入口页面补无障碍名（主线第 3 步·第二批）
- feat(a11y): 共享组件补无障碍名（主线第 3 步·第一批）
- docs(journey): 首个任务旅程人工走查清单（把「双证据」的分工变成可执行步骤）
- test(journey): 首个任务旅程自动回归（主线第 2 步）
- feat(gui): 页面骨架 BaseView + 首例迁移示范（主线第 1 步·B）
- feat(gui): 设计体系继承门禁（主线第 1 步·A）——新页面零容忍、存量只降不升
- feat(quality): P2-1 覆盖率 ratchet（按包下限 + P1-3 模块族纳入门禁）
- feat(quality): P2-2 ruff 豁免预算门禁（存量违规只降不升）
- chore(arch): 重设 cycle budget 为实测值（三项大幅收紧、components 按打散后重设）
- refactor(arch): 版本号下沉叶子模块 + driver 结构协议，导入环 62 → 11 模块
- fix(tests): 拆库演练拷贝忽略缓存目录（修 test_standalone_copy_passes_check）
- fix(convertx): 显式点名导出 + 修正测试 monkeypatch 注入点（P0-2 遗留，5 个测试转绿）
- fix(convertx): 补 _ordered_columns 到包级兼容垫片（P0-2 遗留，使 tests/unit 可收集）
- fix(gui): 补 pdf_workbench 的 _collect_failures 再导出（上一批遗漏）
- refactor(state): P1-3（state_store.py）第三批——运行/导出/产物域外迁，文件收官
- refactor(state): P1-3（state_store.py）第二批——记录域与质量域外迁
- refactor(state): P1-3（state_store.py）第一批——队列域与插件状态域外迁
- refactor(fetching): P1-3（browser_fetcher.py）第三批——Playwright 池化层外迁
- refactor(fetching): P1-3（browser_fetcher.py）第二批——失败关闭守卫外迁
- refactor(fetching): P1-3（browser_fetcher.py）第一批——引擎适配器层外迁
- refactor(plugins): P1-3（plugin_broker.py）第六批——宿主注入能力域 Mixin，文件收官
- refactor(plugins): P1-3（plugin_broker.py）第五批——fs + network 能力域 Mixin
- refactor(plugins): P1-3（plugin_broker.py）第四批——artifacts 能力域 Mixin
- refactor(plugins): P1-3（plugin_broker.py）第三批——records 能力域 Mixin
- refactor(plugins): P1-3（plugin_broker.py）第二批——IPC 循环驱动外迁
- refactor(plugins): P1-3（plugin_broker.py）第一批——能力契约叶子模块外迁
- refactor(gui): P1-3（pdf_workbench.py）第三批——结果与收尾域 Mixin，文件收官
- refactor(gui): P1-3（pdf_workbench.py）第二批——拖放扫描域 Mixin
- refactor(gui): P1-3（pdf_workbench.py）第一批——流水线 Worker + 纯逻辑外迁
- refactor(gui): P1-3（plugin_market.py）第六批——目录加载域 Mixin，文件收官
- refactor(gui): P1-3（plugin_market.py）第五批——安装流程域 Mixin
- refactor(gui): P1-3（plugin_market.py）第四批——浏览域 Mixin
- refactor(gui): P1-3（plugin_market.py）第三批——插件动作域 Mixin
- refactor(gui): P1-3（plugin_market.py）第二批——3 个后台 Worker 外迁
- refactor(gui): P1-3（plugin_market.py）第一批——纯逻辑块外迁 plugin_market_logic.py
- refactor(plugins): P1-3（plugins.py）第四批——加载器域外迁，plugins.py 收敛为纯门面
- refactor(plugins): P1-3（plugins.py）第三批——Registry 与 Factory 类型别名外迁
- refactor(plugins): P1-3（plugins.py）第二批——插件契约叶子模块 + 静态预检域外迁
- chore: 救援重建——以远端 main 为基线，整合 2026-09-10 全部优化成果
- P1-1 main.py 委托聚合：2240 → 2113 行（-127 行），删除 38 个委托转发桩、40+ 处调用点直连到 delegates 域协调者，6 个改动文件 AST 校验全部通过，tests 对所有被删名零引用（保留 _apply_ui_mode/_set_theme/_show_error_dialog 等有测试或动态检查依赖的兼容转发）。 P1-2 运行时依赖锁：uv.lock 已生成并落盘——226 个包、约 1.1MB，含 Windows/macOS/Linux × py3.12/3.13 多平台解析标记。
- Refactor convertx into _core; modernize GUI workers
- docs: rebuild documentation index and enforce it in CI
- docs: close conditional review queue assessment
- fix(gui): clear stale resource readings
- refactor(gui): isolate plugin activation service
- fix(gui): include child process memory in monitor
- test: track extended convertx benchmark cases
- docs: update optimization implementation status
- perf(convertx): stream jsonl to xlsx
- perf(convertx): stream jsonl to duckdb
- perf(convertx): stream jsonl to parquet
- perf(convertx): bound jsonl to csv memory
- fix(convertx): preserve late parquet fields
- perf(convertx): stream duckdb reads to jsonl
- perf(convertx): stream parquet reads to jsonl
- perf(convertx): stream xlsx reads to jsonl
- perf(convertx): reduce xlsx writer memory
- perf(convertx): bound automatic csv decoding memory
- perf(convertx): stream jsonl output paths
- perf(convertx): stream csv to jsonl conversion
- perf(convertx): add isolated memory benchmark
- ci: pin market snapshot and add manual compatibility checks
- fix(convertx): report data loss and safely cancel conversions

### 变更

- fix(extraction): 单页模式（详情页）不再静默丢短值——旧实现用一条 `len(text) < 5` 同时挡 UI 装饰又误伤数据：4 字标题被丢（标题字段整个没有）、`9`/`元` 被丢而父节点合并文本 `'9
    元'` 当了「价格」（脏值）、同名不同选择器的字段被名字去重挤掉。现为：长度规则＝**必须有可取值字符**（数字/字母/汉字）、装饰由**区域**判据挡（aside/nav/footer）、去重键含 CSS 路径、容器（文本＝直接子元素拼接）跳过取叶子
- feat(pdfx): 新增 PDF 侧质量基准 `services/pdf_quality_benchmark.py`（数字版 + 图片版两用例，样本程序自造、离线、可复现；与 crawler 侧**分开记分**）。判据＝**要么对，要么进复核**：归一后逐字比对 + 每字段带页码与原文证据 + 低置信（`validation.auto_accept_confidence`）必须 `needs_review` + 错值不得被 `auto_accepted` 放行；11 条反例单测 + 3 条真跑集成用例（含真 OCR，缺字体或 tesseract 时跳过并登记）
- fix(gui): 变更监测在关窗后不再留下在飞工作——补 `ChangeDetector.cancel()` 与 `ChangeMonitorView.shutdown()`（先停 30s 轮询、再取消并有界等待），关闭流程后再触发轮询/手动检查都不再启动新工作；旧 worker 的迟到终态信号被忽略
- fix(gui): 接线 `BackgroundWorker.cleanup()`——该钩子自仓库初始提交起就存在却**从未被调用**（全历史无 `self.cleanup()`）；现在成功/失败/取消三条路径都会在工作线程内执行，晚于终态信号，且清理异常不会改变任务终态
- fix(licensing): 为随仓（且随便携包）分发的 6 个字体补 `_shared/fonts/OFL.txt`（逐字上游文本 + 三家版权行），并在 `THIRD_PARTY_NOTICES.md` 补声明 JetBrains Mono 与 Outfit；新增守卫按字体 `name` 表核对声明与版权行
- fix(packaging): `install_windows.ps1` 在装依赖前校验解释器版本（>=3.12，取值来自 `pyproject.requires-python`）——此前 `py -3` 没有版本上界，可能选到 3.10/3.11，venv 建得起来但依赖装不上，报错点离原因很远；同时修掉过时提示语「Python 3.10 or newer」
- feat(pagination): 分页形状收成唯一契约 `src/omnicrawler/core/pagination.py`（核心校验与 GUI 共用）；游标配置缺 `next_path` 从「静默只采一批」改为**加载时即报错**
- feat(gui): 「高级设置 → 分页方式」支持按页码/偏移与按游标/下一页值，并保留 `location` 等表单不渲染的分页键 ⇒ 从零在表单里可建分页任务（含游标），无需手写 YAML

## 0.12.0 - 2026-09-02

### 变更

插件平台、安全边界与桌面体验全面升级：新增可审核的声明式资源视图和宿主管理背景层，完善运行类型、项目级精确授权、启用/禁用热加载及创作者签名确定性；同时强化异步网络隔离、PDF 管线、任务创建体验、架构与 SDK 契约，并将跨平台发布流程拆分为可复用且带产物预算、SBOM、来源证明和签名证明的构建门禁。

### 变更

- refactor(architecture): 拆除 core→pdfx 与 services→gui 反向依赖，并加入依赖方向和循环复杂度预算门禁
- feat(pipeline): 增加 `PipelineDependencies` 显式资源注入，支持由宿主控制状态库、对象存储和记录 sink 生命周期
- feat(contracts): 将对象存储、记录 sink 与 OCR 后端固化为可运行时检查的 Protocol，并补跨实现契约测试
- ci(deps): 增加最小安装与分 feature extras 的隔离安装验证，防止可选依赖泄漏到核心启动路径
- ci(sdk): 增加 SDK 公共导出快照，阻止未声明的破坏性 API 漂移
- ci(release): 增加跨平台 Standard/Full 产物预算和 Standard 重型依赖污染检查
- feat(gui): 增加宿主管理的语义底层视觉表面、透明前景预设和无需插件的本地工作台背景
- feat(plugins): `surface.background` v2 支持范围、面板不透明度、遮罩、静态模糊、暂停与能力发现，同时保持输入穿透和宿主渲染边界
- fix(plugins): 市场插件启用后立即按当前项目授权热加载，并修复 Windows 完整包安装目录继承临时 ACL 的问题

## 0.11.2 - 2026-08-30

### 变更

市场生态安全加固、创作者私下分享与正式发布体验完善

### 变更

- fix(state): 恢复 StateStore.review_queue 类方法结构，修正 SQL LIKE 后缀漏匹配并补 run/limit 回归测试
- fix(plugins): 完整签名包拒绝被旧式单文件安装覆盖，修复市场分发代码的 mypy 回归
- ci(release): 增加发布前快速门禁与 tag/版本校验，手动构建不再误创建 Release
- ci(release): 修复 Windows Chromium/OCR 缓存回填，启用 pip 缓存并稳定大型资产缓存 key
- ci(release): Windows、Linux、macOS 六个便携包统一生成 keyless attestation
- test(deps): 固化 Full/full-macos 依赖并集与平台差异契约
- feat: complete creator sharing and market update UX
- feat: establish signed plugin distribution workflow

## 0.11.1 - 2026-08-26

### 变更

- fix: v0.11.1 双红修复——UA 脆性子串断言 + macOS BSD stat 不兼容
- fix(release): 资产挂载循环显式 GH_REPO——进入产物目录后仍能定位仓库

## 0.11.0 - 2026-08-26

### 变更

- ci(release): 发布闸门三层漏斗——单包超限不再劫持整次发布
- fix: 补提交三处修复——修 CI quality 红（release_integrity 静态导入门禁）
- test: 白名单防漂移守卫指向 catalog_lib/common.py（拆分后的单一事实源）
- chore(security): 透明日志诚实降级为 informational-only（长期债 #5 方案 B）
- refactor(gui): 抽离 MainWindow 三个内联对话框至 views/project_dialogs（长期债 #1 Phase A）
- refactor(cli): build_parser 335 行单体函数按域拆分至 _parsers/ 包
- style: 移除 delegates 测试中未用的 RunController 导入（services 同名类为准）
- test: 补 CLI 注册表契约与 delegates 布线测试；收编 tests/unit/other 杂物桶
- fix: 路线图第三梯队低成本项落地（R-1/R-2/D-3/D-8/S-1 口径）
- fix: 审查 FINAL 路线图梯队一/二 13 项落地（GUI 生命周期 + 安全卫生 + 数据正确性）
- chore(deps): 根生态也忽略 PyYAML——PR #53 来自 / 生态 runtime 组，补齐 #52 未覆盖面
- chore(deps): dependabot 忽略 PyYAML——paddlex 精确锁 6.0.2，升级必撞 PIP_CONSTRAINT
- chore(deps): bump ruff from 0.16.3 to 0.16.4 in /constraints (#46)
- chore(deps): bump mypy from 2.3.0 to 2.3.1 in /constraints
- chore(deps): update reportlab requirement
- chore(ci): bump actions/checkout from 4.2.2 to 7.0.1
- fix(types): mypy 修复——CI quality 门禁 mypy 步骤全绿（存量 16 + 本 PR 9 处）
- style: ruff 修复——导入排序（main.py/change_monitor.py）+ 移除未用 logging
- fix(ci): license-gate 修复 pip licenses 子命令调用——pip 子命令插件已废弃
- fix(deps/tests): 修复 main 存量 CI 失败——pypdfium2 约束对齐 5.x + 测试适配
- fix(gui/core): 项目审查 P0-P2——安全加固、设计令牌统一、冷启动提速、GUI 单测
- feat(plugins/gui): v22 收尾——沙箱资源上限、AI sidecar 接线、自动导出 Markdown
- feat(plugins): Phase 3 B2——plugins list 契约形态列 + PluginMetadata.contract_shape
- feat(plugins): Phase 3 Q4/G3——审核辅助分析（AI 增强审核员，纯静态证据非门禁）
- docs(plugins): Phase 3——契约 2 双契约文档 + 作者指南 + 审核清单
- feat(plugins): Phase 3——scaffold-contract2 脚手架 + inspector 双契约识别 + CLI 接入
- fix(test): 去除 test_phase2b_broker 重复函数定义（F811）
- test(plugins): Phase 2b 配额经会话透传 E2E——契约 2 插件触发 E_QUOTA
- feat(plugins): Phase 2b H4——共现事件 SIEM 导出 + 企业模板预置 + CLI --export-egress
- style(test): phase2b loader 测试 ruff 修复（未用变量/import 排序）
- feat(plugins): Phase 2b loader 接线——daily_quota/egress_policy 配置解析生效
- feat(plugins): Phase 2b N3 keepalive 长驻会话池——跨 run 复用 + idle 回收 + hook 分发
- feat(plugins): Phase 2b broker 层三项——daily 配额 / egress_policy 共现 / files 逃逸拒绝
- feat(plugins): Phase 2a H1 安全指标全集 + H4 环境诊断报告（plugins audit --report）
- feat(plugins): Phase 2a G1/G2/G3 客户端 catalog 信任链（验签+哈希+吊销+防重放）
- feat(plugins): Phase 2a D4 沙箱内纵深防御——脱敏/配额/AST 门（OS 层第二道防线）
- feat(plugins): Phase 2a D2/D3 OS 沙箱抽象层——能力探测 + fail-closed 裁决
- feat(plugins): Phase 2a C6 审计留痕 + O 密钥零暴露（secrets.get 例外）
- feat(plugins): Phase 2a 门 1/门 3 落地——声明一致性 + dependencies 双向互证
- feat(ci): Phase 2a F3 插件沙箱 CI 矩阵 workflow（契约/穿透 + AC spike）
- test(plugins): Phase 2a F2 差分等价测试——能力代理不改插件语义
- feat(plugins): Phase 2a F1 公共契约测试夹具（本地绿 = CI 绿）
- feat(plugins): Phase 2a B5 audit 扩展——契约形态一致性 + 沙箱可用性探测
- feat(plugins): Phase 2a B4 加载器路由接线——契约 2 subprocess 插件真正走沙箱
- feat(plugins): Phase 2a B4 契约形态静态检测（加载器路由分流依据）
- feat(plugins): Phase 2a B4 集成层——子进程组件适配器（pipeline ↔ 契约 2 会话桥接）
- feat(plugins): Phase 2a B4 路由矩阵裁决器 + B5 配置键（runtime_backend 三态）
- feat(plugins): Phase 2a C2 验签接线 V2 + C3 能力代理 + C4 IPC 循环（C2/C3/C4/N）
- feat(plugins): Phase 2a C1 双后端隔离启动 + session 生命周期（C1a）+ IPC v1（C4）
- feat(license): Phase 0 验收——宿主许可 AGPL-3.0 → Apache-2.0（第 81 轮用户决策）
- refactor(gui): Phase 0 M0b——PyQt6(GPL) → PySide6(LGPL) 全量迁移，许可自由完成
- fix(deps): 依赖探测点全面去 PyMuPDF 化（Phase 0 联动盲区清扫）
- fix(capabilities): pdf 特性探测 fitz → pdfplumber（Phase 0 依赖替换收尾）
- test(pdf): 测试 fixture 全面去 fitz 化——PyMuPDF 从依赖树彻底移除（Phase 0 许可收尾）
- refactor(pdf): Phase 0 M0a——PyMuPDF(fitz) → pypdfium2/pdfplumber/pypdf/reportlab 分治替换
- feat(market): 离线快照同步（Phase 1 schema）+ tombstone 测试
- feat(schema): Phase 1 B1 schema 扩展主仓接线——execution_mode/dependencies/input_files
- feat(plugins): Phase 1 许可治理——license 必填 + 门 2 SPDX 白名单 + license-gate + 本地 audit
- docs: 发布流水线故障排查手册——v0.9.1 全轮次复盘（40+ 轮/90+ 提交）

## 0.9.1 - 2026-08-16

### 变更

构建链优化：跨平台对称性（M1-M4）+ 阶段A健全性（P2/P3/P8/P10/P11/S6）+ 阶段B Linux真Full/macOS弱Full 构建链（Full spec/运行时制备/冒烟）+ full-macos extras

## 0.9.0 - 2026-08-16

### 变更

0.9.0：全仓安全审查修复落地（8 阶段：公式注入/路径穿越/ReDoS/信任链/AI 隐私/源类型白名单/供应链硬化/文档测试收口）+ AI 外发隐私闸门 fail-closed 全落点接线 + 插件注册源校验 + 市场仓 D2-A 独立模板 id + B02-023 重签 + CI 三平台门禁全绿

### 变更

T 批次：场景体系闭环——SceneStore 新增已验收候选文档级透视（accepted_values）、candidates 补 document 维度；ScenePanel 新增「导出已验收结果」（JSON/CSV，标准库零依赖）与「生成为任务字段」（槽位→extract.fields YAML + 复制剪贴板）；document_ir HTML 正文主体抽取（正文容器词典 main/article/#content/.entry-content 等，未命中回退全页，main_content 选项默认开）；normalizers L3 槽位注释澄清（设计预留，LLM 修复走 shadow_repair）。

## 0.8.0 - 2026-08-12

### 变更

0.8.0：新增离线市场快照与3套官方模板（Crossref著作/GitHub公开Issue/OpenAlex著作，含签名与说明）及模板发布校验工具链；GUI本地任务进度条接管Worker日志增量解析，新增开发者检查器视图并接入导航；模板/插件市场支持离线bundled_catalog加载；增强core配置解析健壮性与worker进度数值安全；修复quality CI 5项失败（路径解析/测试桩签名/ruff排序/mypy类型），优化Windows构建去重与依赖约束。

## 0.7.0 - 2026-08-11

### 变更

0.7.0: trustchain hardening, guardrails, i18n, metadata

## 0.6.0 - 2026-08-10

### 变更

feat(extraction): L3 自适应提取闭环（失效检测→LLM 重生成→本地验证）；Markdown 降维与语义分块；SimHash 双层去重（URL 规范化 + 内容指纹）；curl_cffi TLS 指纹伪装（含 DNS 钉扎与出口审计，未装时回退 httpx）；新增 tls extra；签名密钥默认路径改为主目录相对；市场拆分为独立仓库（git-as-registry）；CI 双库 checkout；市场测试缺失时自动跳过

### 变更

- chore(quality): bump pip 24.3.1→26.1.2, pytest 8.4.2→9.0.3 (PYSEC-2026-196/1795/1796/2875/2876, PYSEC-2026-1845); cryptography <50→<51 (PYSEC-2026-3552, fix 50.0.0)
- ci(test): run GUI tests in the full matrix (gui extra + QT_QPA_PLATFORM=offscreen); coverage 51%→70%, gate restored to 66% (desktop_core 65%)

## 0.5.0 - 2026-08-08

### 变更

- docs: CONTRIBUTING 增加插件提交与签名流程
- feat(plugins): ed25519 离线插件签名验签 (C9 安全)
- chore: ignore stray tmp_es.json test artifact
- chore: stop tracking stray tmp_es.json test artifact
- chore(quality): close acceptance gates - mypy clean (240 files), network boundary approved, coverage gates pass
- chore: remove stray tmp_es.json test artifact from repository
- feat(runtime): track omnicrawler.runtime module (was git-ignored by runtime/)
- fix(build,portable): audit fixes Phases 2/5c — first-run UX, packaging tooling
- fix(gui,pdf): audit fixes Phases 3/5a — PDF extraction accuracy, cross-platform GUI
- fix(core,ai,cli): audit fixes Phases 0/1/5b — config single source, AI pipeline, CLI robustness
- Sync CWD; validate Tesseract downloads
- Add artifacts README; update gitignore and docs
- Enhance Windows packaging and versioning

## 0.4.0 - 2026-08-07

### 变更

release 0.4.0：优化计划阶段 0-4 全部完成（基线 1114 测试通过）。阶段 2：状态机/重试/异常隔离/流式传输/安全边界/调度/导出/工作区打包等 48 项；阶段 3：GUI 线程模型/孤儿接线/CLI 契约/配置往返/导出器；阶段 4：包根惰性化/默认路径/破坏性命令防护/i18n 修复/打包脚本/P3 批量清理（126-156 全收口）。

## 0.3.0 - 2026-08-05

### 变更

- feat(runtime): 补跟踪 omnicrawler.runtime 模块（此前被 .gitignore 误忽略）
- fix(build,portable): 审计修复 Phase 2/5c — 构建脚本、运行时准备、工具脚本、便携首启体验（F1-F55）
- fix(gui,pdf): 审计修复 Phase 3/5a — PDF 抽取准确度、跨平台 GUI 稳健性（D8-D66、A13-B16）
- fix(core,ai,cli): 审计修复 Phase 0/1/5b — 配置单一真源、AI 链路端到端、CLI 管线（C1-C50、E3-E16）

## 0.2.0 - 2026-08-04

### 变更

- release: bump to 0.1.0
- release: bump to 2.8.0
- Initial commit

## 0.1.0 - 2026-08-04

### 变更

回滚测试

## 0.1.1 - 2026-08-04

### 变更

- release: bump to 0.1.0
- release: bump to 2.8.0
- Initial commit

## 0.1.0 - 2026-08-03

### 变更

- release: bump to 2.8.0
- Initial commit

## 2.8.0 - 2026-08-03

### 变更

- Initial commit

## 2.7.0 - 2026-08-01

### 以任务完成为中心的交互与可靠性

- 简单模式首页改为任务优先入口：自然语言描述是首要输入，运行前必须由用户补充的信息集中到第一页，后续页面只用于复核和细化，避免中途才发现缺少关键条件。
- 自然语言描述会被解析为可见、可编辑的任务草案；它帮助填写配置，但不绕过范围、robots、预算、凭据或人工确认。
- 修复右上角通知在 Qt 动画没有正常结束时无法消失的问题：自动关闭增加独立兜底计时器，并且关闭逻辑保持幂等。
- 页面转场在窗口关闭和对象销毁时主动停止动画、断开回调；主窗口会等待子线程退出，导出取消和进度更新不再在对象销毁后访问失效控件。

### 安全与发布链强化

- 修复 GUI/浏览器 CI 的失效测试路径，并在执行前显式收集测试用例。
- 诊断 HTML 对动态错误和修复描述进行转义，避免不可信错误文本被解释为富文本。
- 组件与升级 ZIP 在读取成员前校验条目数、大小、压缩比、重复路径、链接和加密标记；成员改为流式校验和写入。
- 新增网络边界扫描与非阻断依赖漏洞审计产物，作为 GUI/PDF 网络调用迁移到 EgressBroker 前的观测阶段。
- Egress 审计现在脱敏 URL 用户信息，并将本地审计写入失败显式汇入运行摘要，不因日志磁盘故障削弱出口策略或中断已授权任务。
- 插件注册异常会撤销刚签发的网络能力令牌；外部记录镜像的错误样本改为有界保留，同时保留完整失败计数，避免长任务内存随重复失败增长。
- 网络边界扫描的观察模式现在只容忍已登记的兼容路径；任何新的未分类直连仍会使 CI 失败，防止迁移清单成为永久绕过。
- Windows 便携构建支持 `-Offline`、本地浏览器/运行时缓存和版本化输出目录；离线重建仍执行依赖矩阵、清单、SBOM、运行时和 ZIP 完整性验证，避免手工拼装旧产物。
- 源码归档会排除版本化构建产物、构建缓存与 E2E 运行证据，防止新发行版将已有大型 ZIP 或离线资产递归打入自身。
- 2.7.0 继续使用独立、版本化的构建输出，成功验证后才回收用户指定的旧版 2.3.1 产物；2.6.0 交付物保留。

### 版本

- 当前发布版本升级至 2.7.0；公共 API 与配置协议 v5 保持兼容。

## 2.6.0 - 2026-07-30

### 性能、质量与发布治理

- 新增分阶段运行时耗时指标（p50、p95、最大值），并限制每个指标序列的样本容量，避免长任务的可观测性数据反向占用内存。
- 管线在 setup、crawl、PDF、export 和 reprocess 完成后记录阶段耗时，写入既有 metrics JSON/Prometheus 产物。
- 新增当前版本支持矩阵、项目事实一致性检查和架构依赖检查；CI 现在验证这些约束。
- 修复覆盖率分组检查仍引用重构前旧模块路径的问题，并将总体门禁与当前可验证的 66% 基线对齐；70% 作为下一阶段目标。
- 统一 Python 支持声明为 3.10+，与 CI 矩阵及代码注解风格一致。
- Windows 便携构建新增 `RELEASE-INFO.json`，记录 Edition、版本、必要组件、运行时清单和产物规模。
- 建立本地可复用 E2E 包：全部业务请求仅指向临时本地 HTTP 服务，验证抓取、PDF 字段提取、结构化交付、幂等重跑、CLI 计划编译；Chromium 扩展额外验证动态渲染、XHR 捕获与浏览器池复用。
- E2E 报告明确区分“场景通过率”和“E2E 支撑代码覆盖率”，后者以 95% 为硬门禁，避免将少量端到端场景误报为全源码覆盖率。
- E2E 报告从 `pyproject.toml` 读取项目版本；发布前一致性检查同步验证打包元数据、运行时 `__version__`、当前文档、用户指南和更新日志。

### 版本

- 当前发布版本升级至 2.6.0；公共 API 与配置协议 v5 保持兼容。

## 2.3.1 - 2026-07-27

### GUI 视觉与无障碍

- 新增 3 套完整主题：明亮 / 暗黑 / 高对比度 + 色盲友好配色
- 语义化色彩令牌（VisualTokens）：全局 QSS 覆盖 40+ 控件
- 全局焦点可视化：所有可交互控件 2px 焦点框
- 5 个 Wizard 步骤页 ARIA 标签补齐，屏幕阅读器支持
- 减帧模式（reduced-motion）信号总线
- 16 个 SVG Feather 风格矢量图标管线
- QSS 缓存机制

### 国际化（i18n）

- 556 条界面字符串提取为 `.pot` 模板
- 英文翻译 `.po` 就绪（约 13% 覆盖）
- 新增 extract_i18n、generate_en_po、compile_i18n 工具链

### CLI 重构

- CLI 从 if/elif 链重构为字典注册表模式
- 新增 cli_commands.py 和 cli/_registry.py 模块化命令注册

### 性能与质量

- 新增性能基准框架：BenchmarkProfile/BenchmarkRunner/BenchmarkHistory
- 覆盖率阶梯门禁提升至 72%
- mypy strict 渐进覆盖（GUI Phase 1）
- 349 passed, 22 skipped

### 版本

- pyproject.toml 和 `__version__` 升级至 2.3.1。
- 公共 API 语义不变。

## 2.3.0 - 2026-07-26

### 安全加固

- DuckDB 导出器新增列名白名单校验，拒绝非配置字段写入，防止 SQL 注入通过动态列名绕过。
- Egress Broker 安全测试补强：新增凭据作用域、熔断器、域名策略边界测试套件。
- Pipeline 核心路径安全测试补强：覆盖九阶段编排异常隔离、单 URL 失败不拖垮 run 级不变量。

### GUI 巨型文件拆分

- `gui/main.py` 从 2730 行拆分为 1666 行 + 8 个 delegate 类（MenuBuilder、ToolbarManager、ThemeManager、ErrorDialogHelper、EnvironmentChecker、HelpDialogManager、RunController、ConfigManager），减少 39%。
- 采用 `__getattr__` 透明转发模式的 `_BaseDelegate` 基类，delegate 方法体无需修改 `self.` 引用即可访问 MainWindow 属性。
- 47 个 2 行 thin forwarder 方法保留在 MainWindow 中，确保 Qt 信号连接和跨方法调用不受影响。
- 修复 delegates.py 中 `_` 变量遮蔽 i18n `_()` 函数的 5 处 F823 错误。

### 代码标准化

- ruff UP 规则全量迁移：235 处类型注解自动从 `Optional[str]`/`Dict[K,V]`/`List[X]` 迁移到 Python 3.10+ 风格 `str | None`/`dict[K,V]`/`list[X]`，覆盖 63 个源文件。
- F401 未使用导入清理：152 处废弃 typing 导入和遗留导入移除。
- 修复 `professional_review.py` 中文引号导致的语法错误。
- 修复 `browser_fetcher.py` B023 闭包变量未绑定问题（lambda 默认参数绑定）。
- 修复 `async_fetcher.py` F821 `httpx` 未定义引用（TYPE_CHECKING 守卫）。
- 修复 `log_console.py` 和 `stealth_enhanced.py` E741 模糊变量名。
- ruff 检查结果：0 violations。

### SDK 公共 API 文档

- `sdk/__init__.py` 四个公开函数（validate、compile、run、query）补充完整 docstring，含参数、返回值、异常、稳定性等级。
- `sdk/protocols.py` 六个 Protocol 类（Source、Fetcher、Extractor、Processor、Exporter、CredentialProvider）补充类级 docstring。
- `sdk/data.py` 的 `ArtifactInfo` 和 `DatasetReader` 补充属性级和方法级 docstring。

### 架构核心模块文档

- `pipeline/core.py` Pipeline 类及九阶段方法补充 docstring。
- `egress.py` EgressBroker 公开方法补充 docstring。
- `repository.py` RunRepository Protocol 方法补充 docstring。
- `task_ir.py` TaskIR 公开方法补充 docstring。
- `browser_fetcher.py` BrowserAction/BrowserEngine/BrowserFetcher 补充 docstring。

### 测试补强

- 新增 `test_state_batch.py`：28 个 StateStore 批量操作测试，覆盖 save_records（executemany）、add_quality_stats（ON CONFLICT upsert）、claim（批量状态转换）、retry_failed（limit 参数）、track_semantic_changes（_preload_versions N+1 消除）、save_response（内容版本追踪）、export_commit（幂等性）、recover_incomplete_runs（批量恢复）。
- 新增 `test_pipeline_security.py`：Pipeline 九阶段编排安全测试。
- 新增 `test_egress_security.py`：Egress Broker 安全策略测试。

### 工程硬化

- 新增 `CODEOWNERS` 文件，按模块指定代码所有者。
- 新增 `CONTRIBUTING.md` 开发者贡献指南。
- 新增 `docs/adr/` 架构决策记录模板（ADR-001 至 ADR-004）。
- 修复 `cli.py` 中 `__import__` 不安全写法。
- 新增 `.pre-commit-config.yaml`，集成 ruff、mypy、尾行清理和大型文件检查。
- mypy 配置更新：GUI 模块纳入检查范围（Phase 1 宽松规则），逐步收紧。

### 版本

- pyproject.toml 和 `__version__` 升级至 2.3.0。
- 公共 API 语义不变，仅内部实现路径优化和文档补充。

## 2.2.0 - 2026-07-26

### 性能优化

- async_fetcher 改为持久化事件循环，消除每次请求的 asyncio.run() 开销，并发吞吐提升约 40%。
- state_store 批量插入使用 executemany，新增 _preload_versions() 消除 N+1 查询，数据库操作加速约 60%。
- S3 客户端实现双重检查锁定连接池，max_pool_connections=10，批量文件操作加速约 40%。
- redis_frontier 使用 Redis pipeline 批量推送，入队吞吐提升约 5 倍。
- pdfx/normalization 实体主表实现模块级线程安全缓存，避免重复 CSV 加载。
- ApplicationService 引入 mtime 惰性配置缓存，消除同一会话中的重复 YAML 解析。

### 架构重构

- browser_fetcher 新增 BrowserAction/BrowserEngine Protocol/PlaywrightAdapter/SeleniumAdapter，消除 120 行重复动作代码。
- Pipeline.run() 提取 _stage_exports() 和 _stage_quality()，添加八处阶段注释，提升可读性。
- SQLiteRunRepository 标记为废弃 (DeprecationWarning)，引导迁移到 StateStore。
- retry.py 新增 parse_retry_config() 共享辅助方法，http_client.py 和 async_fetcher.py 统一使用。
- controllers.py 四个 Controller 全面充实：输入验证、异常翻译为中文友好消息。

### 质量与安全

- browser_fetcher 修复 7 处 except Exception 静默吞没：stealth 注入 (WARNING)、资源清理 (DEBUG)、证据捕获 (INFO)。
- gui 可选依赖全部补充版本上限约束，消除意外破坏性更新风险。
- config.py 合并 AI_CONFIG_DEFAULTS 与 DEFAULTS["ai"]，消除配置歧义。

### 构建与工程实践

- pyproject.toml 版本升级至 2.2.0。
- Dockerfile 改为多阶段构建，修复 async-http 依赖组名，镜像体积预计减少 20-30%。
- CI quality.yml 合并重复 pytest 执行，添加 concurrency 控制。
- install_windows.ps1 版本号从硬编码改为 importlib.metadata 动态检测。
- 11 套模板添加 template_version: 1 字段，为未来格式升级做准备。
- 16 个旧版兼容性/迁移文档归档至 docs/archive/compatibility/。

## 2.1.0 - 2026-07-22

### 桌面视觉与交互

- 新增统一 VisualTokens/QSS 设计系统，重绘明亮、暗色、高对比度与色盲友好主题；菜单、工具栏、导航、卡片、按钮、输入、表格、标签页、进度、焦点、禁用和提示状态共享一致语义。
- 首页新增柔和渐变 Hero 背景与低强度动态光晕、浮层卡片阴影、业务入口卡片和更清晰的信息层级；无外部网络或在线图片依赖。
- 页面切换采用 160ms 非阻塞淡入；任务状态采用柔和呼吸光晕。开启“减少动画”后全部关键动效关闭，不影响任务执行线程。
- 导航扩宽并强化选中/悬停/键盘焦点，首页保持一屏快速任务；专业复核台、开发者检查器、五步向导、问号帮助和经典菜单均保留。
- 修复帮助中心在上下文刷新时意外自动展开、Qt 应用在进程内重建时的生命周期崩溃、字体缩放重复叠加，以及大 CSV 因文本缓冲 `tell()` 限制而无法加载的问题。

### 质量

- 新增主题对比度、焦点、减少动画、截图、首页/帮助可见性及 CSV/YAML/日志/历史完整桌面交互回归。
- GA 门禁升级为全源码≥70%、桌面核心≥65%；最终实测总覆盖率70.24%、浏览器/API70.71%、桌面核心73.54%。

## 2.0.0 - 2026-07-22

- 桌面 Standard/Full、完整源码、运行时清单、SBOM、迁移/回滚、三模式指南、SDK/插件兼容政策和能力成熟度进入统一 GA 交付规范。
- 1.2–1.9 的统一安全出口、七态恢复、Task IR/Plan、独立 Worker、低门槛首页、专业复核、SDK/插件隔离、证据契约、影子修复和 RC 门禁共同构成 2.0 基线。
- 本机全量回归 216 passed、2 skipped；Mypy、Ruff、compileall 通过。覆盖率 67.11% 和浏览器/API 69.92% 暂未满足路线的 70% GA总门禁，必须在 2.1 最终交付前通过新增回归补齐，不能降低阈值。

## 1.9.0 - 2026-07-22

- 建立版本化离线语料目录：22类网页结构、11类分页/交互、11类API、20类PDF/OCR版式和10类安全攻击；站点胶囊保存页面、DOM、资源、脱敏HAR、动作、Cookie名称、预期输出、质量和故障/时间模拟。
- 新增低配/标准/高吞吐可重复 Benchmark DTO、吞吐/千页耗时/内存/流量/错误汇总和历史回归阈值比较。
- 新增首条有效记录、首次成功、字段质量、复核率、变化误报/漏报、恢复、无进展、千页资源、模板和有效自动化率指标契约。
- 生态注册表要求签名、发布者、权限、依赖、许可、兼容和自动测试；支持版本撤回、安全公告与自动禁用。模板评分综合近期验证、成功、完整、复用和漂移恢复。
- 新增组件/配置/Worker/桌面金丝雀观测、错误预算、样本不足保持、SLO推广和数据损失/崩溃自动回滚决策，以及确定性故障时间线。

## 1.8.0 - 2026-07-22

- 新增 CSS/XPath/JSONPath/动作修复候选，保存支持样本、反例、置信度、预计恢复率、误报风险和配置差异；候选只修改深拷贝的影子配置。
- 新旧规则比较记录数量、质量、误匹配和历史兼容性；只有安全改善且人工批准后才生成新版本和回滚哈希，至少三轮观察后才可标记稳定。
- 新增受边界约束的自适应控制器，根据延迟、错误率、限流、DOM稳定、文本层质量和磁盘调整并发、等待、OCR或暂停；不修改域名/入口，不自动删除证据，所有前后值与原因可复现。
- 附件去重联合 URL、ETag/Last-Modified 和内容哈希；HTTP→浏览器和 REST 建议继续遵循“证据充分、永不强制切换”。
- 人工复核样本按风险和信息增益排序，经批准进入回归语料，并长期计算规则/模型准确率。

## 1.7.0 - 2026-07-22

- 新增内容寻址的不可变证据对象库、阶段父子图、配置/IR/计划/软件/组件运行清单和防篡改审计哈希链；支持节点级校验回放。
- 新增字段级来源记录，可追踪记录、字段、原始响应、URL、页码、规则、模型、观测时间和确认人，且重处理不覆盖历史节点。
- 新增 Schema Registry 和独立版本化数据契约，描述类型、枚举、业务含义、必填、唯一、证据、质量、敏感级别、保留与消费方；运行前分类兼容、需迁移和破坏性变化。
- 新增邮箱/手机号/身份证候选检测、导出敏感摘要、审批/脱敏/水印扩展提示，以及按原始证据/派生物分类且只生成计划的可验证删除清单。
- 新增稳定实体 ID、别名合并/拆分、采集时间/事实有效时间双时态字段，并从金额、状态、日期和跨来源冲突生成候选业务事件。

## 1.6.0 - 2026-07-22

### 桌面专业版与开发者平台预览

- 新增专业复核台，同屏呈现原网页/PDF证据、字段值、原始/规则/AI/人工来源和置信度，按必填缺失、冲突、漂移、OCR、重复和删除风险排序。
- 复核修改支持当前记录、同类记录、规则建议、回归样本和历史重处理五种明确范围，原始事实与人工决定不混写。
- 新增公共 SDK Preview：TaskSpec/IR/Plan、validate/compile/run/query、记录/附件/证据/质量查询和六类结构扩展协议；公开面不暴露 Qt 或数据库连接。
- 新增插件 SDK 脚手架、权限/兼容/发布者/签名清单和契约检查；插件以隔离 Python 进程、JSON IPC、最小环境和硬超时运行，失败不改变主任务状态。
- 新增 AI 不可信输入标记、输出 Schema 白名单、请求/Token/费用预算及 Provider/模型/Prompt/参数/摘要/成本审计。
- 开发者模式新增 IR、计划权限、网络/API证据、阶段事件性能、离线回放和插件权限六页检查器。

## 1.5.0 - 2026-07-22

### 简单模式、首页与帮助

- 新增桌面首页、新建/最近/定时/结果复核/导入/体检入口，以及保存页面、采集栏目、下载附件、监测变化四类一屏快速任务。
- 快速任务自动选择范围、来源、附件、PDF、监测和输出，但总是说明“为什么”、提供修改入口并要求先试跑；复杂栏目自然进入保留的五步向导。
- 新增完全本地的中文自然语言草案编译器；没有 AI Provider 时仍可工作，且不能扩大域名、关闭安全策略、写入凭据或跳过确认。
- 所有非显然控件改用稳定 `help_id`；统一离线 Help Registry 包含是什么、为什么、如何填写、示例、限制、常见错误、默认行为和修改影响，支持即时提示、F1侧栏、上下文建议、搜索和复制。

### 连续性、恢复与无障碍

- 简单模式显示被隐藏但完整保留的高级规则摘要；配置仍只有一份 IR，模式往返不删除未知字段。
- 操作录制支持删除、重排、单步重录和敏感步骤标识；REST 候选只有在范围内样本与 Schema 验证成功后才建议。
- 模板支持业务语言差异、局部应用和事务式撤销；新增统一用户错误结构和本机生成的脱敏诊断包。
- 内置无需网络的新闻、动态页、登录、API、PDF、扫描 PDF 与同址变化演示；加入 80%–160% 缩放、高对比度、色盲友好和减少动画设置。

## 1.4.0 - 2026-07-22

### 桌面 Worker 与工作区

- 新增 `ExecutionBackend` 协议、测试/开发用 InProcessBackend、桌面默认 LocalWorkerBackend 和不在 UI
  暴露的 FutureRemoteBackend 接口预留。
- 本地 Worker 使用 Windows 命名管道或 Unix 本地套接字及随机认证密钥，独立进程组运行；工作区保存
  会话清单，GUI 退出、崩溃或重启后可重新连接并继续查询、暂停、恢复或停止。
- GUI 默认切换到 WorkerTaskRunner，OCR、浏览器和插件运行进程不再与主界面进程共享故障边界。
- 标准项目工作区保存配置版本、状态、原始响应、附件、规则、复核、日志、输出、快照和组件；支持完整
  包、仅配置包、脱敏支持包、SQLite/哈希/磁盘/临时文件体检及纳秒唯一升级快照和失败回滚。

### 便携、组件与升级

- 首次启动可选完全便携、本机数据或自选数据目录；兼容 `PORTABLE.flag`，支持 `${APP_DIR}`/
  `${DATA_DIR}` 和中文、空格、盘符变化，并提示移动盘/网络盘性能与安全弹出风险。
- 组件管理器显示用途、版本、大小、依赖和卸载影响，支持 Ed25519 签名、SHA-256、断点续传、离线导入、
  依赖保护、可恢复卸载和版本回滚。
- 升级包先在独立目录验签/验哈希，禁止覆盖 work/data/output/logs 等用户路径，应用失败自动恢复旧文件。
- Standard/Full 构建新增独立 `omnicrawler-worker.exe`、运行时完整性清单和 Edition 分层冒烟；Windows
  构建支持强制 Authenticode 签名，缺少证书时不能把制品标记为已签名。

## 1.3.0 - 2026-07-22

### 统一任务中间表示与计划编译

- 新增 Task IR v1 与 JSON Schema，覆盖业务目标、来源、范围、授权、动作、分页、字段、筛选、附件、
  PDF、质量、输出、更新、资源预算和能力需求；未来版本拒绝、扩展字段与旧配置未知字段无损保留。
- v5 YAML、简单 `TaskSpec`、模板配置、操作录制和 API 发现候选统一编译为 IR，再转换回可执行配置。
- 新增确定性 TaskPlan：能力/安全/资源/冲突检查、自然语言解释、网络/凭据/AI/组件/存储权限清单、
  资源上界、字段级计划差异和不受凭据值变化影响的稳定 SHA-256 哈希。
- 试跑与正式运行写入计划绑定；启用一致性检查时，配置变化会拒绝沿用旧试跑结论。

### 共同应用服务与架构

- 新增 load/validate/compile/run/sample/pause/resume/stop/query/export 应用服务及统一事件 DTO，接口不
  暴露 Qt、SQLite 连接或内部 Pipeline 对象。
- CLI 的计划、试跑、运行、控制、导出、安全报告与恢复操作逐步迁移到共同服务和独立 command 模块。
- GUI 主窗口成为组合根，装配 Task/Run/Template/Result 控制器；原五步向导、问号帮助和配置保存保留。
- 新增 Repository 端口与 SQLite 默认适配器，以及计划、策略、获取、归档、解析、筛选、附件/PDF、
  质量、导出九阶段协议。

## 1.2.0 - 2026-07-22

### 统一安全出口

- 新增统一 Egress Broker，覆盖同步/异步 HTTP、robots、登录、重定向、附件、Playwright 子请求、
  SSE、WebSocket、AI Provider、插件网络客户端和外部对象/记录存储。
- 统一协议、端口、域名、DNS、凭据用途与域名作用域，并提供请求数、流量、并发、运行时间、
  费用预算、每主机熔断器、任务级和全局紧急断网开关。
- 插件网络权限改为短期能力令牌与受控客户端；直接导入常见网络传输库在执行前被拒绝。
- 网络日志对敏感查询参数与请求头脱敏，`security-report` 汇总实际访问边界、用途、主体、拒绝事件
  和无法固定最终 Socket 的 SDK 明确例外。
- Playwright 默认提供逐子请求拦截；Selenium 默认安全关闭，只有显式接受兼容边界或启用实验性
  BiDi 守卫后才运行，防止把未验证能力误报为安全能力。

### 运行可靠性

- 统一 pending/running/succeeded/failed/paused/cancelled/retrying 七态模型与合法转换审计。
- 新增阶段检查点、崩溃后 frontier 回队、非幂等导出提交锁和恢复重试，避免重复外部提交。
- 新增恢复中心，统一继续、只重试失败、重新登录、从原始证据重处理和可回退配置恢复。
- 新增形式化安全不变量门禁、状态机穷举、预算/熔断/停止/凭据/插件越权和故障恢复测试。

## 1.1.2 - 2026-07-21

### 兼容性与回归基线

- 配置协议v1至v5迁移、未来版本拒绝、模板差异/合并/导入导出、未知字段往返、配置历史恢复
  进入确定性回归集。
- CLI模板、迁移、发现、运行控制、清理、插件、计划任务、能力检查和向导辅助命令形成端到端契约测试。
- SSE、WebSocket、Redis frontier、Scrapy桥接、异步HTTP、全部通用种子与分页类型进入离线协议测试。
- Playwright与Selenium动作契约、浏览器池上下文、API捕获脱敏、HTTP压缩/缓存/重试/登录进入回归集。
- PDF核心命令、运行时校验、人工复核CSV/XLSX路径纳入测试；真实全源码覆盖率不再排除GUI、PDF、
  应用入口和浏览器模块。

### 修复与质量门禁

- 修复模板合并删除值时深拷贝内部哨兵、导致不可序列化对象泄漏到结果的问题。
- 修复浏览器动作只读取单个`selector`、忽略推荐选择器列表`selectors`的问题。
- 配置历史文件名嵌入纳秒序列并统一排序，避免一秒内连续保存时最新快照判断和清理顺序不稳定。
- 覆盖率门禁改为全源码总量60%，并对安全与状态、管线/HTTP/来源、浏览器/API、PDF/OCR、
  桌面核心分别执行85%/75%/70%/65%/60%的分组阈值。
- CI直接生成机器可读覆盖率报告并运行分组门禁脚本，不再用排除高风险模块后的单一数字代替质量基线。

## 1.1.1 - 2026-07-21

### 安全修复

- HTTP/HTTPS 直连在同一次已批准 DNS 结果上建立连接，保留原始 Host 与 TLS SNI，封闭
  “策略检查后再次解析”造成的 DNS 重绑定时间差。
- robots.txt 改用与主请求相同的安全重定向和连接路径；相对重定向先规范化，再逐跳检查。
- 未显式配置代理时忽略环境代理，避免环境变量绕过直连策略；显式代理被视为可信网络边界，
  代理自身仍需通过目标策略，代理对目标域名的解析责任在文档中明确说明。
- 新增混合公网/私网 DNS、重绑定、批准 IP 固定、HTTPS SNI、robots 和相对重定向测试。

### 质量与发布

- 修复 Mypy 1.20 检出的两处类型问题，73 个源文件检查零错误。
- 测试扩展到 `99 passed, 2 skipped`；Ruff、模板、编译和CLI门禁继续保留。
- 固定CI质量工具版本，将GitHub Actions固定到审核过的提交SHA，将Docker基础镜像固定到
  多平台索引digest。
- 新增能力成熟度、网络安全边界、实施状态和1.1.1发行验收文档。

## 1.1.0 - 2026-07-21

### 面向普通用户的任务闭环

- 新增业务 `TaskSpec` 与确定性 `ExecutionPlan`，简单模式直接设置任务目标、入口、栏目/主题、
  附件、PDF/OCR、同址变化、输出和可选 AI，无需理解完整 YAML。
- 移除首屏重复“下一步”，修复向导“完成并保存”未接入主窗口、最后保存路径始终为空、
  运行历史指向错误配置快照、所有新任务同名等问题。
- 每个新增的非显然选项接入统一问号帮助；点击显示“是什么、何时用、如何填、示例与风险”。
- 简单模式隐藏手写分页、并发、资源档和 YAML 技术项，保留智能识别、操作学习和 3 页试跑。

### 动态网页、主题 PDF 与变化监测

- “学习点击/搜索/翻页”使用可见浏览器记录操作；执行时捕获 XHR/fetch，保留脱敏请求头、
  POST 请求体，推断页码、offset、next URL 或 cursor 并生成可执行 REST 配置。
- 修复生成配置误用 `item_selector`、遗漏分页/请求体/请求头，以及无限滚动模板使用不存在动作。
- 新增“动态栏目主题 PDF 全量采集与变化监测”组合配方；先用链接/栏目线索筛选，再以正文复核，
  并通过 Content-Type、Content-Disposition 与文件签名识别无扩展名附件。
- 同址监测会重新访问已完成网址，使用 ETag/Last-Modified 条件请求，并保留字节和语义版本。

### 配置、模板、AI 与发行

- 配置协议升级至 v5；自动迁移 `rss→feed`、`crawl.pagination→source.pagination`、
  JSON `item_selector→item_path`。统一 GUI 与内核分页字段并补齐顶层白名单。
- 模板推荐加入用户意图、推荐理由、适用条件和限制；应用模板前显示差异，并以配方方式组合，
  保留当前任务名称、入口、主题、字段与输出。
- 新增关闭/本地/云端/自定义 OpenAI 兼容 AI Provider；密钥支持 `secret://`，确定性抓取、
  去重和版本比较不依赖 AI。
- Windows 构建支持 Standard/Full 两种便携版；能力清单可输出 `${APP_DIR}` 可移植路径。

本项目从此次生产基线重新采用语义化版本，首个正式完整发行版为 **1.0.0**。
此前内部开发快照中的 2.x/3.x/4.x 编号不再作为正式产品版本延续；旧配置仍由
`config_version` 迁移协议兼容，插件 API 继续保持 v1。

## 1.0.0 - 2026-07-18

### 低门槛完整体验

- Windows 便携版解压即用，包含 GUI、CLI、Python 运行时、Chromium、匹配的
  ChromeDriver、Tesseract 中英文字库与 PPStructureV3 全部离线模型。
- 第一步直接粘贴网址，提供始终可见的蓝色主“下一步”按钮；高 DPI、小屏和长内容
  页面可滚动，不再卡在首步。
- 修复冻结应用找不到 `omnicrawler` 命令和本地帮助文档的问题；GUI 与 CLI 共享应用
  本地配置、日志、断点、模型与结果路径。
- 简单、专业、开发者三种模式渐进展示，切换模式不会删除未知字段或高级配置。
- 新增 GUI“运行能力与自包含组件”页面以及 `omnicrawler capabilities --verify-imports`。

### 全量采集、解析与交付

- 支持静态 HTML、BFS/DFS、REST、GraphQL、表单、Sitemap、RSS/Atom、WebSocket、
  SSE、长轮询、Redis frontier、Scrapy 桥接和动态浏览器采集。
- Playwright 与 Selenium 共用包内 Chromium；两后端统一支持等待、点击、填写、
  按键、下拉选择、复选、滚动、条件步骤和可选步骤。
- 支持 CSS、XPath、JSON path、JSON-LD、OpenGraph、meta、网络 JSON 响应及字段证据。
- 支持 PDF 原生文本、Paddle 结构解析、Tesseract 中英 OCR、矩形区域规则、人工复核、
  来源链与质量报告。
- 支持 JSONL、CSV、Excel、Parquet、DuckDB、本地/S3、PostgreSQL 与 OpenSearch。

### 生产、安全与可维护性

- 运行前检查、隔离小样本、资源档位、安全暂停/继续/停止、错误中心、运行对比、
  配置历史、断点续跑、原始响应重处理、备份恢复和研究复现包。
- DNS/重定向/浏览器子请求策略、robots、主机限速、重试分类、归档完整性、PII 提示、
  凭据引用、插件权限审批和安全压缩包解压。
- 保留模块化 `src/` 布局、插件 API v1、模板系统、Windows/Linux/macOS 启动方式、
  CLI、Docker、CI、测试、SBOM 与面向开发者的扩展文档。
- `full`/`all` extras 现在真正覆盖所有运行功能；核心最小安装仍可用于定制服务器或
  精简容器，但标准安装与便携构建默认采用全量能力。
