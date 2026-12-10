# 插件契约（API v1）

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行

> 本文档是插件的**强制功能契约**。市场只接受契约 2（`handle`）。契约 1
>（`register`/继承）仅用于明确受信任的本地原生 UI 等进程内扩展，不接受公共市场投稿。

## 契约形态

| 形态 | 入口 | 运行模式 | 说明 |
|---|---|---|---|
| **契约 2**（推荐） | 顶层 `handle(operation, payload) -> dict` | 缺省 `subprocess`（隔离沙箱） | 自包含、无 `import omnicrawler`、能力经 `omnicrawler_sdk` 代理 |
| **契约 1**（本地特权） | `register(registry)` | 仅 `in_process`（无隔离可用，见下） | 仅供明确受信任的本地扩展；市场可收，但需 MaintainerSigned + 高风险标注 + 用户逐台审批 |

契约形态由加载器静态检测（顶层 `handle` → 契约 2；仅 `register` → 契约 1）；两者共存按契约 2。

### 当前可用的扩展类型

当前契约 2 加载器会自动接入：

- `source` → `handle("source.seed", payload)`；
- `fetcher` → `handle("fetcher.fetch", payload)`；
- `processor` → `handle("processor.process", payload)`；
- `parser` → `handle("parser.process", payload)`；
- `extractor` → `handle("extractor.process", payload)`；
- `auth_provider` → `handle("auth.prepare", payload)`；
- `transformer` → `handle("transformer.transform", payload)`；
- `exporter` → `handle("exporter.export", payload)`；
- `hook` → `handle("hook.<event>", payload)`。
- `resource_provider` → `handle("resource.inventory"|"resource.action", payload)`；
- `view` → `handle("view.describe"|"view.action", payload)`，由宿主渲染固定组件。

### `source.seed` 载荷（宿主 → 插件）

宿主构造 `payload` 后调用 `handle("source.seed", payload)`。契约 2 的 `source` 插件据此取
输入文件，**不要自行拼接未经限定的路径**：

| 键 | 类型 | 语义 |
|---|---|---|
| `config` | dict | `source` 配置段的原样副本 |
| `workspace` | str | 本次 run 工作区的**绝对路径** |
| `run_id` | str | **本次 run 的标识**（见下「report 与 state 的作用域」） |
| `file_path` | str（可缺省） | 单文件入口（`source.file` / `source.input_file`）解析后的**工作区内绝对路径** |
| `files` | list[str]（可缺省） | 多文件入口（`source.files`），同样已解析为工作区内绝对路径 |

> 所有**运行期**操作（`source.seed` / `fetcher.fetch` / `parser.*` / `processor.process` /
> `transformer.*` / `exporter.export` / `hook.*`）的载荷都带 `run_id`；宿主生命周期操作
> （`view.*` / `resource.*` / `capability.*`，可能在任何 run 之外发生）不带。

### report 与 state 的作用域（issue #74 §6）

两者**故意不同**，插件必须按此实现：

| | 作用域 | 原因 |
|---|---|---|
| `state`（`state.get` / `state.set`） | **跨 run** | 增量抓取依赖它（已下载集合、去重表）——把它按 run 隔离会破坏增量语义 |
| `report` / `after_run` 汇总 | **按 `run_id` 分桶** | 「本次 run 处理了多少」是运行结果；跨运行累加会把历史算进本次，读者无法判断当次成效 |

宿主交付 `run_id`，**分桶由插件负责**：插件应把本 run 的计数写在以 `run_id` 为键的状态/报告里，
而不是在旧值上继续累加。宿主不替插件裁剪历史，也不隐藏旧数据。

入口的解析与限定由宿主统一执行（唯一实现处 `plugins/plugin_input_paths.py`）：

1. 入口一律按**运行工作区内**解释：相对路径相对工作区，绝对路径也允许，但解析后必须仍落在
   工作区内；解析**跟随符号链接**，因此指向工作区外的链接同样被拒。
2. **越界一律拒绝**（`policy_blocked`），宿主不会把越界改写成「工作区 + 文件名」——静默回落
   会让配置错误看起来像成功。
3. manifest 声明了 `input_files` 时，入口必须命中该白名单（按工作区内相对路径或文件名做
   glob 匹配）；**声明了白名单却一个入口都没配同样直接失败**。
4. 交付入口要求插件**同时声明 `files:read` 权限**：宿主只向声明了该能力的插件交付入口，
   否则市场展示的权限会少报插件实际能读到的东西。
5. 未声明 `input_files` 的插件不受白名单约束，仅受工作区限定；不使用输入文件的插件不受以上
   任何约束（与既有行为一致）。

> `file_path` / `files` 只说明「入口在边界内的位置」，不等于无限制的文件访问授权：读取输入
> 内容仍应经 SDK 的 `files.read` 通道，并由 manifest 的 `input_files` 白名单判定。

`ui` 专指原生 QWidget/QSS/绘制回调，不能跨进程序列化，只允许明确受信任的本地契约 1 插件
使用。公共市场的界面使用契约 2 `view`：插件只返回数据描述，不能提供宿主对象或执行 GUI 代码。
未知运行类型仍会报错；业务分类必须写入 `category/tags`。

本地 UI 插件应优先使用声明式宿主扩展点。`register_background(...)` 只登记 ID、名称和有界默认值；
目录选择、格式白名单、扫描上限、Qt 绘制和播放器生命周期均由应用本体控制，不接受插件提供
QWidget、绘制器或播放器回调。确实需要自定义 QWidget 时才使用 `register_ui_panel`，并维持最高
风险提示。

市场 `view` 当前只允许以下 **9 种**组件：`label`、`button`、`directory_picker`、`slider`、
`select`、`resource_list`、`rich_text`、`text`、`progress`。
（清单的唯一真源是 `plugins/plugin_declarative.py` 的 `COMPONENT_TYPES`；
门禁 `tools/gates/check_view_component_docs.py` 断言本文与代码一致，漏写任一组件即判红。）

面板可在宿主允许的左、右、底部区域移动、浮动和调整尺寸；插件不能覆盖核心菜单、
中央工作区或安全提示。

### `preferred_zone: main` —— 导航页（2026-11-28，W6-A）

`preferred_zone` 的取值从三个扩到**四个**：`left` / `right` / `bottom` 仍是侧栏面板
（`QDockWidget`），新增的 `main` 表示**中央整页**（进左侧导航栏）。

```yaml
view:
  view_id: community-guide
  title: Community Guide
  preferred_zone: main      # 中央整页；宽高字段不适用
```

为什么需要：市场里有插件本质上就是一个完整页面（社区指南、需求清单），
塞进 190px 宽的侧栏装不下 —— 而 GUI 侧此前没有任何通道能让插件贡献中央页。

**四条硬规则**（代码保证）：

| 规则 | 为什么 |
|---|---|
| 只能**追加在末尾**，绝不插到内置条目之前 | `NavIndex` 是行号常量，插前面会让所有内置行号错位 —— 那正是历史「结果与复核错页」的成因 |
| 不能改动内置行 | 卸载只移除自己登记过的 `plugin:` 前缀 key |
| 标签只是文本（≤24 字符、不接受 HTML）| 侧栏固定 190px，长标签必被截断；富文本会让插件以为能用样式 |
| 卸载成对清理：导航行 + 栈页 + 空掉的「插件页面」分组 | 漏任何一项都会留下点了就空的入口 |

页面内容与侧栏面板用**同一套** `COMPONENT_TYPES` —— 「占一整页」不带来新的绘制能力，
只是放置位置不同。

**可选 `foreground` 段**（2026-11-28，W6-B）：在**同一份描述符**里声明浮层初始状态。

```yaml
foreground:
  z: overlay          # underlay / overlay / modal（只有三档）
  scope: workspace    # application / workspace / canvas
  color: "#112233"    # 与 render_handle 二选一
  opacity: 40         # 0-100
```

为什么不只靠 `surface.foreground.*` 能力：浮层与面板是**同一个视图**的两部分，
分两次描述会让「这个浮层属于哪个视图」不可推断，卸载时也容易漏掉一半。
描述符负责**初始声明**（字段更窄），能力负责**运行期改动**（完整词汇）。

浮层初始化失败**不阻断面板**（附加展示做坏不该让插件装不上），失败原因进
`_foreground_error` 并由 `plugin_error_lines` 带出。

**尺寸上限**（2026-11-28 收紧）：`minimum_width` / `minimum_height` ≤ **480**，
且必须 ≤ 对应的 `default_*`。

为什么：`QDockWidget` 的 `minimumWidth` **会撑宽主窗口**（侧栏与中央区共享同一条
水平轴）。实测 1366×768 下，两个声明 `minimum_width=1000` 的面板把窗口强行拉到
**2332px** —— 远超屏幕，用户既看不全也拖不动，而这**由插件声明触发**。
480 是「仍有实际用途」与「两个面板 + 中央区在 1366 下放得下」的交点。

`minimum_* <= default_*` 也是硬要求：否则 Qt 会在 `setMinimumSize` 时把
`resize(default_*)` **静默抬到** `minimum_*`，插件声明的 `default` 成了摆设。

- `rich_text`（P2.1，2026-09-24）是**受限长文本**组件：内容为结构化文本段
  （heading / paragraph / bullet / link），宿主纯文本渲染、绝不解释 HTML；单组件段数 ≤64、
  总字符 ≤4096；link 段仅允许 http(s) URL 且必须经用户确认后才在系统浏览器打开。
- `text`（2026-09-24）是**单行文本输入**：值经 `view.action` 以 `{"value": 文本}` 上送，
  与 `select` 同通道（宿主只挂 `editingFinished`，回车与失焦都触发一次；
  不再挂 `returnPressed`，否则同一次回车会双重派发）。
- `progress`（2026-09-24）是**运行进度占位区**：数值**不由描述符携带**，
  只由 `view.progress` 推送刷新。推送体中宿主只认
  `done` / `total` / `current_doi` / `eta_seconds` / `success` / `failed` 这六个字段，
  其余键忽略（`plugin_broker_host.py` 的 `_PROGRESS_FIELDS`）。
需要该组件的插件在 `required_capabilities` 声明 `"view.richtext": ">=1"`（宿主版本不足时
在启动插件代码前拒载）。

★ **`view.richtext` 是能力声明，不是可调用操作**：它回答「宿主这一版会不会渲染
`rich_text` 组件」，因此出现在 `CAPABILITY_VERSIONS` 而**不在**能力表里、
也没有 `_cap_view_richtext` 处理器。插件去 `call("view.richtext", …)` 会得到
`E_CONTRACT: 未知能力操作` —— **那是正确行为**，不是缺陷。
目录选择返回插件会话专属的不透明句柄。媒体背景由 `surface.background.*` 控制，不暴露 QWidget；
v2 背景表面是语义化底层槽位：插件可以选择 `application/workspace/canvas` 范围、适配方式、
宿主预设、背景可见度、前景面板不透明度、遮罩和有界静态模糊，但不能控制 Qt 层级。宿主强制
输入穿透，菜单、核心操作和安全对话框始终位于不透明前景；同一时刻每个窗口只有一个活动背景。
本地 HTML 默认经 `render.html.snapshot` 在独立 Chromium context 中转为 PNG，断网并禁用脚本。
`render.html.live.start` 可生成宿主轮询的受限 PNG 帧流，但另需 `render:scripted`，且单插件单流、
最高 5 FPS/1920×1080；两种模式都禁止外部网络、下载、服务工作线程和页面交互。
相对 CSS、JS、图片等子资源只能由宿主从同一授权句柄代理，单资源、数量和总字节均有上限；
绝对路径、符号链接、目录联接和授权目录逃逸失败关闭。

### processor / exporter 返回约定

- `processor.process` 接收 `{"result": FetchResult字典, "options": {...}}`，返回
  `{"records": [...], "requests": [...], "artifact_path": null}`。每条 record 使用
  `source_url / record_type / data / evidence`；响应正文使用 `body_b64`。宿主会移除原始请求体，
  并脱敏 Authorization、Cookie、X-Api-Key 等认证头。
  ★ **`requests` 会被宿主真正入队**（2026-12-04 起）：`parser` / `extractor` 用它表达
  「解析这一页后再抓这些地址」（列表页 → 详情页、目录 → 条目）。每一条与 HTML 链接发现
  走**同一套**裁决：`crawl.same_host` / 域名白名单 / `allow_patterns` / `crawl.max_depth`
  全部生效；重复项按 `duplicate` 计数，越界项按 `scope_rejected` 计入 discover 摘要。
  返回非 `CrawlRequest` 项会被当作**契约违反**判错，不会被静默忽略。
- 对明确选择的 extractor/parser，零记录、零派生请求且无产物，不能证明先前记录已删除。旧插件返回空数组时，运行摘要以
  `extraction_no_match.unspecified_empty` 计页。内置列表的显式空列表契约不受影响。
  extractor 输入可带 `extraction_diagnostic_version: 1`；插件可在空结果同时返回
  `{"extraction_diagnostic":{"reason":"below_density_threshold","candidate_blocks":2,"accepted_blocks":0}}`。
  reason 仅允许 `empty_response / no_candidate_blocks / all_candidates_noise / below_density_threshold / unspecified_empty`；
  两个计数可选，不接收任意文字、HTML、地址或候选块详情。输入非法应报错。诊断记到 extract 步骤和运行摘要，而不是写入业务记录。
- `exporter.export` 接收 `{"run_id": "...", "options": {...}}` 并返回 JSON 对象。需要读取记录
  时声明并审批 `records:read`，优先通过 `omnicrawler_sdk.call("records.page", ...)` 分页获取；宿主不会
  把 StateStore 或工作区路径直接传入插件进程。
- `parser.process` / `extractor.process` 与 processor 使用相同返回结构；
  `auth.prepare` 返回 `{"request": CrawlRequest字典}` 或 null；`transformer.transform` 返回
  `{"record": 完整记录}`、`{"data": 新数据}` 或空对象（保持原记录）。
  auth 输入中的既有认证头会被脱敏，原始请求体只提供大小与 SHA-256；宿主合并返回值时会保留
  未被插件替换的原认证头和请求体。

`plugin_types` 只描述运行扩展点，不能由开发者自由命名。自由业务分类使用 `category`，检索词
使用 `tags`，自定义能力使用带命名空间的 `capabilities`。

## 元数据

> **注意**：`PLUGIN_METADATA` 是**静态 dict 字面量**（非 dataclass 实例）。加载器与静态检查器
> 通过 `ast.literal_eval` 解析它，实例形态会被拒。无需 import。**运行期权限 ⊆ 静态审批**的前提
> 就是此处静态可读。

```python
PLUGIN_METADATA = {
    "name": "my-plugin",
    "version": "1.2.7",
    "api_version": 1,
    "description": "...",
    "plugin_types": ("source",),
    "permissions": ("records:read", "network:scoped"),
    "required_capabilities": {"records.page": ">=1"},
    "state_schema_version": 1,
    "domains": ("example.org",),          # network:scoped 权限必填
    "input_files": ("data/seed.json",),   # files:read 权限必填
    "secrets": ("api_key",),              # secrets:read 权限必填；密钥引用名白名单
    "dependencies": [],                   # 必填；没有依赖时使用空列表
    "license": "MIT",                     # 必填，且必须在 SPDX 白名单内
    "execution_mode": "subprocess",       # subprocess（缺省）| in_process（特权申请）
    "min_core_version": "1.2.7",
    "source_url": "https://example.org/source",
}
```

### `secrets` 白名单（2026-12-05 起生效）

`secrets` 声明插件**允许访问的密钥引用名**（不含 `secret://` 前缀）。它同时约束两条通道：

| 通道 | 越界行为 |
|---|---|
| `secrets.get` | `ref` 不在白名单 ⇒ `E_PERMISSION` |
| `network.fetch` 的 `auth.secret_ref` | 不在白名单 ⇒ `E_PERMISSION` |

- **未声明 `secrets`（或空元组）⇒ 白名单为空 ⇒ 上述两条通道一律 `E_PERMISSION`。**
- 引用名只允许字母数字与 `_` / `.` / `-`，首字符为字母数字，长度 ≤128；含 `/`、`\`、`..`
  或控制字符的名字在**加载期**即被拒绝（`ValueError`）—— 能写成路径的引用名会让
  「读密钥」退化成「按路径读密钥库」。
- 宿主解析入口是 `core.credentials.get_secret`（环境变量 `OMNICRAWL_SECRET_*` → keyring
  → secrets_store）；读不到 ⇒ `E_RESOURCE`。
- **值不落日志**：`secrets.get` 的审计 `details` 只含 `ref`；auth 注入只记**头名**。

### `dependencies` 的真实边界（2026-12-05 起 fail-closed）

`dependencies` 声明的每个包，宿主用 `importlib.util.find_spec` 定位后，把**包所在目录**
作为**只读导入根**交给子进程（子进程以 `-I -S` 启动、不含 site-packages，不给根就必然
半途 `ImportError`）。

| 情形 | 行为 |
|---|---|
| 依赖已安装且解析后落在宿主允许目录内 | 正常加载；根只进**读**集合（Landlock/Seatbelt 读根 + 子进程 `sys.path`） |
| 依赖**找不到** | **加载期拒绝**（`RuntimeError`，不是 warning） |
| 依赖名非法（含 `..`、`/`、控制字符） | **加载期拒绝**；该名字连探测都不会做 |
| 包目录解析后**逃逸**允许目录（含符号链接指向外部） | **加载期拒绝** |

- 预检（`pipeline_ops.preflight`）仍把缺依赖报为 **warning + 安装选项**（预检跑在加载之前），
  但文案已写明「未安装时该插件会在加载期被拒绝运行」—— 不再让人以为是可选提示。
- 这些根**永远只加读权限**：写入根是独立的 `OMNICRAWL_PLUGIN_RUNTIME_ROOTS`，依赖根不进那里。
- ★ Windows 上这组根**没有 OS 级强制**（无 Landlock/Seatbelt），只靠 `-I -S` 导入隔离 +
  入口 AST 白名单；Linux/macOS 上才进 Landlock/Seatbelt 的读集合。

### execution_mode 语义

- **subprocess（缺省）**：独立进程 + 能力代理（默认路径，无特权申请；不等于 OS 沙箱）。
- **in_process（特权申请）**：进程内运行，必须经过风险分级、用户确认和限时豁免；
  `in_process_allowlist` 条目必须包含 `expires`。无交互确认时失败关闭并降级为 subprocess。
  契约 1 一律采用最高风险审批档（T3）。

  ★ **契约 1 的真实语义（2026-11-27 更正）**：它没有宿主注册面，**物理上无法
  隔离到子进程**，所以 `route.backend` 对契约 1 只会是 `in_process`。
  这意味着「路由到 subprocess」不等于「拒绝加载」，而是「没有隔离可用」。
  实际生效的约束是：

  | 情形 | 行为 |
  |---|---|
  | MaintainerSigned / CreatorTrusted（显式信任）| 正常放行 |
  | 未显式信任（developer 放行、LOAD_ONCE、Unsigned）| **落 `escape_hatch_events` 台账 + 显著 WARNING**，不是静默执行 |

  加载器不会替你判断插件代码可信 —— 契约 1 拿到 `QMainWindow` 就等于拿到整个界面。

## 契约 2 能力代理（omnicrawler_sdk）

插件进程内只能经 `omnicrawler_sdk.call(operation, payload)` 访问宿主能力：

| 能力 | 所需权限 | 说明 |
|---|---|---|
| `system.info` | 内置 | 宿主版本/后端/平台 |
| `records.read` / `records.write` | `records:read` / `records:write` | 兼容性记录读取（最多 1000 条）/写入 |
| `processor.record_batch` | 无（仅声明，不可调用） | 宿主支持 v1 记录批次；仅在显式选择、已验签、零权限的本地文件处理器入口提供 offer，不改变普通处理流程。 |
| `processor.record_batch.xml` | 无（仅声明，不可调用） | xml-to-records 可同时保留旧 parser 与显式本地文件 XML 批次。只有零权限、经信任签名验证的 processor 收到 xml-rows 协商；parser 与未选中批次的处理器保持原行为。 |
| `records.page` | `records:read` | 当前运行记录的稳定分页；游标不透明、单次使用 |
| `privacy.redact` | 内置 | 对调用方提交的 `data` 和可选 `evidence` 对象应用宿主交付策略，返回处理后的对象和命中计数 |
| `responses.page` | `responses:read` | 响应元数据分页；不暴露数据库 ID 与归档路径 |
| `responses.payload` | `responses:payload` | 通过 `response_ref` 有界读取归档正文；独立高风险权限 |
| `artifacts.read` | `artifacts:read` | 工件清单（`DatasetReader.artifacts()`，只读）。**前置条件**：宿主已绑定工作区；未绑定 ⇒ `E_INTERNAL` |
| `artifact.stream.open/write/commit/abort` | `artifacts:write` | 不透明分块工件流；插件看不到路径，不能覆盖文件 |
| `state.get` | `state:read` | 读取插件私有状态键 |
| `state.set/delete/migrate` | `state:write` | 写入、删除或显式复制迁移私有状态 schema |
| `network.fetch` | `network:scoped` + 非空 `domains` | 网络经宿主代理；默认不向插件暴露密钥（凭据经 `auth` 注入，见下）。**前置条件**：manifest 必须同时声明 `network:scoped` **且** `domains` 非空，宿主才会构造带 egress capability 的客户端；缺任一项 ⇒ `E_PERMISSION`（不是 `E_INTERNAL`）。域名必须是可解析主机形态（`com` 这类宽泛声明在加载期即拒）。每次 fetch 都经宿主 egress 代理签发的 capability + `DailyNetworkQuota`；插件**没有**直连 socket 的路径（宿主内部 API 不属于插件可声明的能力名，故此处刻意不用反引号点名 —— 门禁会把反引号里带点的标识符当成能力名扫描） |
| `temp.open` | `temp:write` | 会话临时文件（配额约束） |
| `files.read` | `files:read` | 仅允许读取 input_files 白名单中的文件，拒绝路径逃逸 |
| `resources.describe/enumerate/read` | `resources:read` | 访问用户明确授予的会话目录句柄；有扫描、深度、数量和读取大小上限 |
| `render.html.snapshot` | `render:local`；脚本模式另需 `render:scripted` | 独立、断网 Chromium 把本地 UTF-8 HTML 转成不透明 PNG 结果 |
| `render.html.live.start/stop` | `render:scripted` | 断网脚本页转为有界 PNG 帧流；单插件单流，停止/卸载时回收 Chromium |
| `surface.background.set/configure/clear` | `surfaces:background` | 控制宿主语义底层背景；仅接受已授权媒体或宿主渲染结果，v2 配置范围/预设/透明前景/遮罩/静态模糊 |
| `surface.background.capabilities` | `surfaces:background` | 查询宿主允许的范围、预设、数值边界和输入穿透保证 |
| `surface.foreground.set/configure/clear` | `surfaces:foreground` | 插件**浮层**（提示条、角标、"正在处理"遮罩）。与背景层对称的两层：背景在中央区**下面**，前景在**上面**。只接受宿主渲染帧或纯色+不透明度，**不接受用户媒体文件**（浮层盖在内容之上，一张媒体图会让界面完全不可读）。z 档位只有 `underlay`/`overlay`/`modal` 三个 |
| `surface.foreground.capabilities` | `surfaces:foreground` | 查询前景层的 z 档位、scope、内容形态，以及**它盖不住什么**（菜单/停靠面板/对话框/状态栏）|
| `secrets.get` | `secrets:read` + manifest `secrets` 白名单 | 明文密钥访问的显式例外。**前置条件**：manifest 必须声明 `secrets`（见上）；`ref` 不在白名单 ⇒ `E_PERMISSION`；宿主读不到该密钥 ⇒ `E_RESOURCE`。调用即审计（`decision=secret_accessed`，只记 `ref`，不记明文）。优先用 auth 注入 |
| `component.ocr.recognize` | `component:ocr` | **请宿主代为调用已验签的 OCR 组件**。插件只交出 PNG 与引擎名，宿主完成验签、租赁与子进程调用，回传文本与置信度。插件看不到组件路径、信任根与注册表 |
| `view.progress` | 内置 | 运行期进度推送（插件 → 宿主 GUI，单向、可丢弃）。宿主合并限速后刷新对应插件面板；面板缺席时静默丢弃 |
| `theme.apply` | `theme:apply` | 运行期切到**宿主已注册**的插件主题。只接受 `theme_id`，不接受色值；未注册的 id ⇒ `E_RESOURCE`。★ 刻意**不**复用 `ui:theme`：那条对本地插件是自动批准的（加载期声明），运行期也自动批准等于「无审批即可随时改整个界面配色」 |

被任务选中的提取器或处理器，应通过其操作结果返回主记录（宿主侧为 `ProcessResult.records`），让结果进入常规提取与交付路径。`records.write` 保留旧有直写语义，并不会补跑质量处理或外部记录镜像。本轮宿主内部汇流不新增公开插件协议；安装组件仍只提供可由实际管线消费者使用的能力。

### 审计与依赖根（2026-12-05）

- **审计不可静默**：每次能力调用经 `audit_hook` 写入 `StateStore.add_audit_event`
  （`actor=plugin:<id>`）。宿主未绑定 StateStore 时**不再静默跳过**，而是 `LOGGER.warning`
  一次（每会话一次）说明「插件能力调用未入审计链」。审计写失败不阻断能力调用，但会留痕。
- 加载期 `run_id` 为空时，审计事件以 `run_id=NULL` 落库（`audit_events.run_id` 可为 NULL）；
  run 生命周期内由适配器绑定真实 `run_id` 后，事件带真实 run_id。
- **依赖根只读**：见上文「`dependencies` 的真实边界」。子进程 `sys.path` 的插入顺序是
  验签入口 → 插件根 → 依赖根（依赖根优先级**低于**插件自身）。

### 前景层的四条硬规则（不是约定，是代码保证）

| 规则 | 为什么 |
|---|---|
| **结构上盖不住菜单 / 停靠面板 / 对话框 / 状态栏** | 浮层的 parent 是 `centralWidget`，而上述控件都不在 `centralWidget` 里 ⇒ `raise_()` 只在中央区的兄弟层级内排序，物理上越不过去 |
| **同一时刻只有一个活跃前景层** | 切换时上一个被 `hide()`，不叠层。叠层会让「谁在响应点击」不可推断 |
| **`reduced_motion` / 高对比下只暂停动画，不隐藏内容** | 把浮层一起藏掉等于「开了减少动画 = 功能消失」，那是缺陷不是无障碍 |
| **卸载必须 `hide()` + 脱离父级** | 只 `hide()` 会让插件重载时叠出第二个浮层 —— 用户看到「关不掉的幽灵」|

★ **没有 `hotspots`**（可点矩形）：坐标要从 overlay 反算回宿主语义，窗口缩放 /
DPI 变化时换算必然出错；而且可点区域无法 Tab 遍历，键盘用户完全够不到。
浮层只做**展示**，交互请用声明式组件（`view.action`）。

- **网络密钥默认零暴露**：`network.fetch` 可用 `auth: {secret_ref, header}`，宿主代理侧
  从密钥库解析注入请求头，插件进程永远看不到明文；注入头值不进审计/日志（仅记**头名**与
  `decision=auth_injected`）。`secret_ref` 必须在该插件 manifest 的 secrets 白名单内，
  否则 `E_PERMISSION`；`header` 缺省为 `Authorization`，且**只允许**
  `Authorization` / `X-Api-Key` / `Api-Key` / `X-Auth-Token`（其余 `E_CONTRACT`，防止
  借任意头名把密钥投递到非标准通道）；密钥值含换行一律拒绝（防请求头注入）。
  **无 `auth` 字段 ⇒ 不注入**（缺省即安全）。
- **secrets.get 为显式例外**：返回明文仅限单次调用，不缓存；调用即审计
  （decision=secret_accessed）。优先使用 auth 注入。
- 未声明权限的越权调用 → `E_PERMISSION`；未知能力 → `E_CONTRACT`。
- `system.info.capability_versions` 返回宿主协议版本表。插件用静态
  `required_capabilities` 声明最低版本（正整数或 `>=正整数`）；不满足时在启动插件代码前拒载。
- 状态命名空间绑定项目、插件 ID、作者指纹与 `state_schema_version`，不绑定插件版本或载荷哈希。
  因此正常升级可延续状态，换作者不会继承；schema 升级需调用 `state.migrate` 明确迁移，目标非空
  时拒绝覆盖。单值最大 64 KiB。普通插件 state 只用于游标、条件请求等业务状态，不能存 Cookie、
  登录会话、Token 或其他凭据；`state.get/set` 对敏感键失败关闭并返回 `E_PERMISSION`。
  `state.migrate` 跳过旧 schema 中的敏感键、继续复制普通业务状态，并返回 `copied`、
  `skipped_sensitive` 与 `schema_version`；源 schema 原样保留，不自动删除历史数据。
  鉴权使用 `network.fetch` 的宿主 auth 注入，确需明文时走显式审批的 `secrets.get`。
- 当前**没有**通用交互浏览器、页面 DOM 或宿主登录会话代理。`render.html.*` 仅断网渲染本地 HTML；
  需要真实浏览器流程的插件尚未适配，不能自行启动 Playwright/Selenium 或读取浏览器 Cookie。
- 发布前 `plugins audit --local .` 对缺省 subprocess 插件包内的 Python 文件做静态边界检查：拒绝
  原始网络客户端/套接字、自建浏览器、读取浏览器凭据、原始文件 I/O 与本地数据库，以及敏感 state 键。
  `in_process` 是受信任特权路径，不能套用该结论。静态门禁是人工审核的必要证据，不识别所有动态
  导入、反射或二进制行为，也不构成 AppContainer/seccomp/Landlock 等 OS 沙箱。
- 工件流单块最大 1 MiB、单会话最多同时打开 8 个；未提交、超限或异常流会由宿主删除。

### 声明式界面**不是**安全边界（2026-11-28）

契约 2 的 `view` 只返回数据描述，宿主用自己的代码渲染它 —— 但**不要**因此认为
「只要用声明式界面就是安全的」。它消除的是**一类**风险，不是全部。

| 声明式界面**确实**消除了什么 | 它**没有**消除什么 |
|---|---|
| 插件不能提供 `QWidget` / 绘制回调 / QSS / HTML | 插件仍能通过 `view.action` 让宿主执行**任意已授权能力** |
| 插件不能直接读文件系统（目录选择返回不透明句柄）| 用户一旦授权某目录，插件对该目录的访问就是**真实的** |
| 外链必须经用户显式确认才打开 | 用户点「是」之后，浏览器里发生什么宿主不再管 |
| 组件词表固定 9 种 + 浮层，未知字段一律拒 | 词表内的组件仍可承载**任意文本**，社工风险由内容决定，不由组件决定 |

更准确的说法：**声明式界面把「插件能在宿主进程里做什么」收窄到「已声明的能力 +
用户显式授权」**，这比让插件直接跑 QWidget 强得多，但它不构成沙箱。
真正的隔离边界在子进程（契约 2 的 `subprocess` 执行模式）与能力白名单上。

具体地，一个声明式视图能触发的**全部**副作用只有四条（`declarative_view_host.py`）：

| 通道 | 边界 |
|---|---|
| `adapter.action(...)` | 走能力 broker，插件只能调**已声明权限**内的能力 |
| `adapter.grant_directory(...)` | 用户在原生目录选择框里**亲手选中**的目录；返回不透明句柄，不是路径；拒绝符号链接/目录联接 |
| `adapter.discover_directory(...)` | 只认 `steam_workshop` 一个发现器，`app_id` 必须纯数字且 ≤16 位 |
| `adapter._require_render_broker()` | 只读宿主**已渲染**的 PNG 帧；插件不能在宿主里执行绘制代码 |

这四条之外没有第五条 —— 视图渲染代码本身不碰网络、不碰文件、不执行插件字符串。

## 错误码（C4 权威清单，I2 比对源）

| 错误码 | 含义 |
|---|---|
| `E_CONTRACT` | 协议违规（payload 非 dict、未知能力、返回值非对象） |
| `E_PERMISSION` | 未声明权限 / 越权能力 / 路径逃逸 |
| `E_QUOTA` | 会话临时文件配额或每日网络配额超限 |
| `E_RESOURCE` | 资源不可用（网络失败、插件超时/崩溃） |
| `E_INTERNAL` | 宿主内部错误（含 keyring 配置问题） |
| `E_EGRESS_BLOCKED` | `egress_policy: block` 下读取记录后又请求网络，被策略阻断 |
| `E_UNSUPPORTED_ENV` | 当前环境不受支持；运行 `plugins audit --report` 生成诊断报告 |

## 生命周期与 hook 事件

事件：`before_run`、`before_fetch`、`after_fetch`、`after_extract`、`before_export`、
`after_export`、`after_run`、`on_error`、`before_reprocess`、`after_reprocess`。

- 契约 2 插件在注册表生命周期内复用隔离会话接收 hook 事件：
  `handle("hook.<event>", payload)`。事件载荷经过宿主序列化，只包含纯 JSON 数据；pipeline 等
  宿主对象不会跨边界，请求认证头会脱敏，响应正文只提供哈希和大小摘要。
- `before_fetch` hook 只能返回建议。目前宿主认可
  `{"fetch_advice":{"action":"conditional_revalidate"|"force_fetch","reason":"..."}}`；
  冲突、未知或畸形建议会被忽略。条件头只能从宿主 StateStore 取得，插件不能跳过请求、注入
  URL/请求头，且 ScopePolicy、robots 与重定向校验仍在建议之后执行。
- `plugins.hook_fail_open: true` 时单个 hook 异常记录到插件错误，不阻止主流程；
  认证、主 exporter 和核心 processor 默认失败关闭。

## 环境诊断报告

`plugins audit --report` 生成脱敏环境诊断报告（零插件明细/零路径/零用户标识）：

- 首行携带 `report_schema: N`；字段集合变化时该版本号单调递增。
- **字段白名单**（越界即报错不生成）：`report_schema / os / os_version / kernel /
  python_version / app_version / sandbox_backend / sandbox_available /
  sandbox_detail / sandbox_supported_range / host_exe_present`。
- 用途：E_UNSUPPORTED_ENV 拒载时粘贴至 GitHub Issue 回传（拒载不是死路）。

## 兼容与安全

- 名称在同类型内唯一并转为小写。
- `api_version` 必须等于 1；核心版本范围必须包含当前 1.2.7。
- 契约 2 插件默认运行于独立子进程，并使用 `-I -S`、环境白名单、能力代理和资源限制。
  当前 OS 级 confinement 仍是未来能力；环境探测只提供诊断，不能把现有边界描述为完整的
  AppContainer、seccomp 或 Landlock 沙箱。契约 1 的 `plugins.paths` 仅适用于受信任的本地
  旧插件，更不能当作操作系统级沙箱。
- 插件不应直接读取配置中的明文密钥；使用 `secret://`、系统 keyring 或 auth 注入。
- 插件 source/fetcher 不得绕过 ScopePolicy、robots、响应上限和资源守卫。
- 输出必须可 JSON 序列化；证据不得包含 Token/Cookie。
- 插件应提供本地 fixture 集成测试和明确 fallback；发布前运行 `plugins audit --local .` 和
  `pytest -m plugin_contract`。本地与 CI 使用同一套契约检查。

### 工作区文件路径搬迁声明

自定义插件配置可在任务 YAML 的 `plugins.workspace_paths` 中声明 JSON Pointer。导入完整工作区包时，只重绑定指向原工作区内部的路径；外部引用或缺失文件进入搬迁报告，导入过程不执行插件代码。声明支持字典键和数组索引（`~0` / `~1` 转义），最多128项，每项必须为非空路径字段。项目根、工作区根和声明自身不可作为目标。工作区外文件不会自动打包，凭据仍使用安全引用。

```yaml
plugins:
  workspace_paths:
    - pointer: /custom_plugin/inputs/0
      kind: file
    - pointer: /custom_plugin/output
      kind: directory
custom_plugin:
  inputs: [work/default/raw/input.json]
  output: work/default/output/plugin
```


### 可选的严格生命周期订阅

支持该字段的宿主可从已签源文件的 `PLUGIN_METADATA` 读取 `hook_events`。例如只在导出前校验：
`{"plugin_types": ["hook"], "hook_events": ["before_export"]}`。列出实际处理的事件，不带 `hook.` 前缀。
宿主拒绝未知名、重复、空列表以及非 hook 角色声明；未声明的旧包维持广播方式。
推荐先在目标宿主版本测试并声明市场兼容区间，不要把新字段加入旧版仍要加载的既有签名包。
此字段不会放宽权限或处理契约。处理既有业务错误时，若另一个 on_error 观察者抛错，宿主分别保留观察者诊断和原始失败，不把后者替换为观察者错误。

### 验收时区分三个入口

- **浏览与安装**：浏览仍展示未满足当前宿主范围的签名条目；安装从新验签的目录同时检查吊销、宿主 `compatible_core` 及代理能力，再获取载荷。旧式目录缺少范围时安装可沿既有规则继续，但不能据此显示“正式可运行”。固定样本试用要求范围可确认。
- **项目实际加载**：现代已装市场插件会在当前主机上重读并复核其已签名包声明。升级、降级或复制项目后，不应由当初的“安装成功”推断本机能用。模板可见不表示能生成可执行任务；渲染会核对模板所声明的最低版本。
- **Python 依赖**：契约 2 的普通依赖按实际导入根的发行元数据及声明范围判断；没有可核对版本元数据时，不推断满足约束。组件私有安装目录、GPU 支持及预下载模型属于其他阶段。依赖齐备后，还须默认隔离环境可用、实际调用和交付产物均符合，才可标成正式通过。

### 用默认严格 worker 检查离线试验环境

在独立 Linux 环境中，从主仓根目录对本地已签名的公开市场快照运行：

```bash
PYTHONPATH=src python -m tools.qa.strict_market_probe --market-dir ../OmniCrawler-market
```

也可从已装好源码依赖的环境运行 `PYTHONPATH=src python tools/qa/strict_market_probe.py --market-dir ../OmniCrawler-market`。
这个只读市场探针不会发起外站请求。它分别报告目录验签、插件安装、严格注册、默认 worker 调用和输出回读，不把注册成功当成可运行。退出 0 表示样例正确；2 是环境无法启动默认 worker；1 是其他核对失败。Linux 的 ABI 探测可用也不等于真实插件调用已通过。

### 显式主记录批次 v1（源码试点）

它只处理任务明确选择的本地非二进制文件，不是所有插件启用后自动汇流。独立契约 2 子进程 processor 的已签名 `PLUGIN_METADATA` 可声明 `"record_batch_v1": ["parts"]`；仅限严格验签且无权限的处理器。在任务中以 `source.kind: file`、明确列出的 `source.local_files`、`extract.mode: parts-reader` 和以下配置选择一个数据集。逐 URL 模板不能加上、移除或改变这个选择。原有 `ProcessResult` 和 `records.write` 保持原义；二者不能与新批次混用。

```yaml
extract:
  mode: parts-reader
  plugin_batch: {version: 1, producer: parts-reader, dataset: parts}
```

宿主只向被选中的处理器发送 `processor.process` 的 `record_batch_offer: {version: 1, dataset: parts}`。有 offer 时，处理器只能返回这一种内联结果：

```json
{"record_batch":{"version":1,"dataset":"parts","rows":[{"key":"part-17","data":{"sku":"0017"}}]}}
```

单批最多 500 个输入行、1 MiB 紧凑 UTF-8 JSON，嵌套最多 12 层；每行的非空来源内键不超过 128 UTF-8 字节。不接收路径、URI 交付、自由证据或身份覆盖。相同键和相同内容只接收一条；同键不同值拒绝整批，不丢弃冲突后继续当成功。宿主从验签的入口绑定生产者 ID、版本和 SHA-256，从当前运行绑定请求指纹、输入摘要、运行 ID。配置的转换可修改业务字段，但不能篡改验证过的来源或槽位。

试点只写主库和宿主默认的本地导出，不把批次传给 PostgreSQL/OpenSearch 或单独的导出插件。默认关闭，安装不是选择。同一次运行的同一来源可以原样重试或补齐缺少的行，不允许悄悄缩短或改写已经接收的批次。任何必需输入失败、有待处理输入或空批未能证明完整时，保留旧导出；其他已接收的行仍可在本次运行的数据库查看。修复来源后重新运行任务，用新运行单独生成完整交付；这不承诺对失败运行原地恢复。正向观测不证明未见的行已删除。无新版协议的市场包不因有此试点而自动支持；未签候选不算正式上架。

XML 双角色试点保留原有解析器入口；只有已验签且无权限的 XML 处理器，在满足 `processor.record_batch.xml` 并被该任务显式选中时，才会收到批次 offer。普通 XML 解析和普通处理均不会收到 offer。

主动取消记录批次时，运行记为 `cancelled`，摘要的 `batch_delivery.status` 为 `not_published`。批次不会封存或发布，旧交付保留。本轮不能补导或接入普通断点续跑，需按原配置完整重跑。

修好失败的本地输入后，可显式运行 `omnicrawler run -c task.yaml --retry-batch-from RUN_ID`，对最近一次符合条件的记录批次仅补跑失败来源。当原配置、选源、生产者或成功来源的内容及记录无法复验时，拒绝增量，需完整重跑。新运行保留原记录来源并标记复用；普通 `resume` 和死信重试仍不得接管这类未封存批次。整组选定来源通过后才发布完整交付。历史运行仍可按运行 ID 重导。
