# AGENTS.md — 给 AI / 自动化维护者的开发时指引

> 适用版本：**1.2.6** · 配置协议：v5 · 维护状态：现行
> 骨架来自 `docs/archive/OmniCrawler-0.5.0-Agent-Prompt.md` 的 7 条原则（0.5.0 时期），按当前 1.2.6 维护。
> ★ 调用面（命令 / 参数 / 退出码 / stdout 形态）请看 [`docs/AGENT_GUIDE.md`](docs/AGENT_GUIDE.md)；
> 本文件是**开发时**的原则与纪律，两者不重复。
>
> ★★ **如果你是刚接手的新会话，先读工作区根的 [`../README.md`](../README.md)**：
> 那里按「手上有什么活 → 用哪个工具」组织，比这份文件更容易上手。
> 本文件管的是「不能做什么」与判据纪律，那份管的是「该怎么做」。
>
> ★★ **动手之前还要读工作区根的 [`../memory/`](../memory/MEMORY.md)**：
> `RULED_OUT.md` 记着**已排除的假设 + 证据** —— 不读它会把同一个假设
> 重新排除一遍（本会话真实发生过：某条测试排除了两遍才找到真因）。
> 排查完一个假设就追加一行进去，格式 `假设 → 证据 → 结论`。

## 一、开发时原则（7 条）

1. **先理解目标与边界**：用户目标、允许的域名/范围、输出形态、预算；不确定的内容**显式展示为待确认项**，不替用户拍板。
2. **不得为「更快完成」绕过安全边界**：采集网络路径一律经 `EgressBroker`，且 `EgressBroker` / config 缺省时必须 **fail-closed**（拒绝出网并显式报错），不得以「直连 / 默认 opener」降级；robots、范围、凭据作用域、预算、审计都是硬边界。
3. **站点与格式差异配置化**：放进 source / template / fetcher / extractor，**不要把站点特例写进 Pipeline 编排层**。
4. **GUI 的可阻断信息前置**：首屏就要呈现；自然语言只生成**可编辑草案**；无障碍、键盘操作、减少动画不得回退。
5. **Qt 改动必配生命周期路径**：任何异步 / 动画 / 计时器 / 线程改动，都要设计析构、取消、幂等关闭，并补回归测试。
6. **发布用新的版本化构建目录**：离线构建只复用本地已验证的依赖与缓存，不下载、不覆盖保留版本。
7. **改版本要同步检查**：`pyproject.toml`、`src/omnicrawler/_version.py`、当前文档、User-Agent、构建说明、发布完整性检查。

## 二、本仓库的既有纪律（动手前先看）

**锚文件（路径与指引）**：锚的**唯一真源**是项目根 `../优化方案.md`（相对本文件在上一级目录，不在 `OmniCrawler/` git 仓内）——**动手前先读**：锚实体在 §一「最终目标」/ §1.1「不变的现实条件」/ §1.2「最终应达到的产品效果」，判据层级与原则治理规则在 §1.3；本 AGENTS.md 只是**开发时**纪律，与锚冲突时一律以锚为准。锚段由 `tools/gates/check_anchor_integrity.py`（在 `static` 集合内）按摘要守卫：改锚必须同时跑 `--update` 重算 `tools/anchor_digest.json`，那次摘要变更就是根目录无版本控制下唯一可审的 diff。

**修改边界（维护者 2026-11-08 裁定）**：① **锚允许修改**，但只能**主动提议升级**、经维护者**确定并同意后生效**，不得擅动（对应 §1.3）；② 在**符合锚**（判据是「是否仍在服务锚」）的前提下，`../优化方案.md` 中**锚以外的行**与**本 AGENTS.md 均可修改**，属可动层、随优化演进、不需逐条请示；③ 以上**包括但不限于**这些条目：原则 / 度量 / 门禁 / baseline / 豁免 / 兼容策略，以及 `../优化方案.md` 的 §三 执行原则、§3.2 实施收敛规则、各「已拍板决定」与登记段落等锚外内容均在可改范围内；任何改动仍须跑 `python tools/self_verify.py --set static`、按判据纪律做反向断言，全绿后再本地提交。

**成效表述**：**禁用**工作量、文件行数、文件个数、测试数量、抽象层数量。
改用：用户影响 / 证据强度 / 发生场景 / 改动风险 / 维护成本；结构性工作用「定位与改动成本」。

**agent 面（2026-11-23 调研 clig.dev / GitHub CLI / tooli 后重构）**：
- **`--json` 全局可用且位置无关**：`omnicrawler --json <cmd>` 与 `omnicrawler <cmd> --json`
  等价。输出统一 envelope：

  ```json
  {"ok": false, "command": "status", "exit_code": 1, "output": "...",
   "error": {"type": "FileNotFoundError", "message": "...",
             "suggestion": "确认路径存在，或运行 omnicrawler init 创建配置",
             "is_retryable": false}}
  ```

  **`is_retryable` 是给 agent 的关键字段**：`false` = 原样重试不会成功（改输入）；
  `true` = 可重试（网络/超时）。实现见 `cli/_json_envelope.py`。

  **stdout 上是「一个完整的 JSON 文档」**，日志一律走 stderr。守卫
  `tests/unit/cli/test_json_envelope.py`。

  ★ 2026-11-24 更正：原文写的是「**单行**纯净 JSON」，**不准确**。实际有两种：

  | 情形 | stdout 形态 |
  |---|---|
  | 失败 / envelope 包装 | **单行**（`json.dumps` 默认无缩进）|
  | 命令自己输出结构化结果（`validate` / `plan` / `status` / `doctor`…）| **多行**（`indent=2`，原样透传）|

  两种都是**合法 JSON 文档**，对 agent 同样友好（`json.loads(stdout)` 都成立）。
  「单行」那条只针对 envelope，是为「一行一条记录」的日志式消费；命令自身的结构化
  输出保留缩进更好读。**解析方请整体 `json.loads`，不要取首行**——
  取首行对多行 JSON 只会得到 `{`。
- **`--help` 现在含三段**：常用示例（clig.dev 要求 "lead with examples"）、
  退出码契约（0 成功 / 1 运行期失败 / 2 用法校验失败）、
  按「我要干什么」分组的全部命令（不是按代码文件归属；总数以 `build_parser()` 为准，
  不在文档里手抄，否则每加一个命令就要改一遍 —— 见 §二「成效表述」的计数纪律）。
  守卫 `tests/unit/cli/test_cli_help_surface.py` 保证「每个命令都在某个分组里」。

**门禁**：
- 本地轻量自证：`python tools/self_verify.py --set static`（清单真源 `tools/gate_registry.py`）。
- **改代码时的秒级自检**：`python tools/fast_check.py`（本机约 0.5 秒，只查改动的文件）。
  它是「提交前第一道闸」，**不替代** static：只做 `ast.parse` + `ruff` + 单文件 `mypy`，
  不查锚完整性、不查跨文件架构约束。用它可以在**最便宜的时机**发现语法/导入错误。
- 三平台构建与便携冒烟留在 CI；需要本机实机验收时，证据统一写入工作区 user-test-runs，不以本地结果替代 CI 产物验收。
- 每批改动**本地提交**；红绿全绿再进下一批。

**辅助工具（2026-11-22 补，来自一次「工具存在却没人用」的失误）**：
- **反向断言**：`python tools/qa/reverse_assert.py --file <源文件> --find <原文> --replace <缺口> --test <测试>`
  一条命令完成「确认绿 → 破坏 → 确认红 → 字节级还原 → 确认绿」五步。
  `--find` 必须恰好出现一次；还原后强制校验 sha256。它还能识别**假守卫**：
  装了缺口仍绿时报「这条守卫没有真正守住该守的东西」。
- **测试洁净度**：`python tools/qa/check_test_cleanliness.py`（CI 已接入，在跑完测试之后）。
  判据是「跑完测试后主仓不许多出文件」——能一次抓住所有「测试往仓库写东西」的问题
  （本会话 37 条「单独跑能过、整目录跑就失败」全属此类）。
  本地开发用 `--baseline <文件>` 记基线、`--diff-baseline <文件>` 只报增量。
- **CLI `--json` 覆盖度体检**：`python tools/qa/cli_json_audit.py [--table]`
  **真跑每个命令一次**，看 stdout 能不能 `json.loads` —— 不做静态推断。
  需要 `--config` 的命令用「不存在的配置」测**错误路径**（那才是 agent
  最常遇到、也最容易绕过 `_json()` 输出裸文本的地方）。
  它自己会打印「自动跑了几个 / 解析成功几个 / 跳过几个」——**以那次输出为准，不在文档里手抄**
  （手抄的比率必然漂，见 `check_doc_numbers.py` 的同一条纪律）。
  **2026-11-24 更正**：此前记的是「47/55（85%）、8 个跳过」（当时的命令总数）——那 8 条
  （`serve` / `wizard` / `workbench` / `visual-select` / `record-actions` /
  `self-update` / `pdf` / `worker`）**实测全都能输出合法 JSON**：本工具测的是
  `<cmd> --json` 的**参数校验/前置检查**路径，不是真把命令跑起来，
  长驻命令在缺 `--config` 时同样走 argparse 错误路径、照样出 envelope。
  `pdf` 当时确实为空，那是**真缺陷**（已修）。
  现只剩 2 条跳过（`visual-select` / `workbench`），依据是**实测 30s 超时**
  （真去开 GUI/浏览器），不是凭直觉列的。
  **教训**：保守的跳过名单会让指标系统性失真 —— 对外报 85%，实际 96%。
  **为什么需要**：我在同一天里两次判断错这个指标 —— 先按「有没有 `--json`
  flag」统计得 3/55，再按「handler 有没有调 `_json()`」得 43/54。
  两次都是看代码，不是看运行。这个工具把口径固定成可执行事实。
- **待签条目就绪检查**：`python tools/market/pending_signature.py --check`
  逐条验证 `OmniCrawler-market/pending-signature/` 里的条目是否**真的就绪**：
  配方可解析、`deps.lock.json` 新鲜（摘要与配方一致）、插件自包含（AST 扫描
  无 `import omnicrawler`）、`plugin.yaml` 字段与样板一致。加 `--e2e` 才跑
  真实下载装配运行（慢、需联网）。
  `--plan` 打印入库步骤与精确命令，`--adopt <id>` 把条目移回正式目录
  （**刻意不做签名** —— 那要创作者密码，必须由人显式执行）。
  **为什么需要**：2026-11-23 我把 10 个条目写好了却停在「没签」，而「就绪」
  只存在于我的口头断言里。这个工具把它变成可复现的判据（当时 12/12 就绪）。
- **组件端到端验证**：`python tools/market/verify_component_e2e.py --recipe <配方>`
  **真下载 → 真装配 → 真运行**，约 1 分钟（纯 Python 组件）。
  这是「配方到底能不能用」的**本地判据** —— 此前只能等 CI 的 portable-smoke
  （约 25 分钟且验的是便携包而非源码环境），于是不验证、把问题留给 CI。
  `--all` 验全部；`--max-mb` 控制体积上限（torch 系列数百 MB 需显式放宽）。
  **不做签名校验**：签名是 catalog 层的事，本工具只管「能装能跑」。
- **新增组件一条龙**：`python tools/market/new_component.py --package <包> --id <id> --module <模块> --also-platforms linux`
  自动串「配方 → 闭包快照 → 校验」，跑完打印签名与提交的精确命令
  （签名需创作者密码，**刻意不自动化**）。
- **源码接线反向索引**：`python tools/gates/check_source_wiring.py`
  要求 `src/omnicrawler` 下每个模块至少有一个生产调用者 —— 静态 import、
  可解析的动态 import、`__init__.py` 兼容别名表、打包 hiddenimports，
  四者任一即可；都没有就必须登记进 `_FRAMEWORK_PRECEDENT` 并写清「缺的是
  哪一步接线」。

  **为什么需要**：2026-11-29 一次找出 **7 个**「有实现、有单测、生产零调用」
  的模块（`plugin_defense` / `security_metrics` / `audit_chain` /
  `download_channels` / `form_feedback` / `proxy_pool` / `plugin_keepalive`）。
  它们的单测全绿，因为测试问的是「这个函数算得对不对」，不是「有没有人用它」；
  而 `docs` 与 `CHANGELOG` 已经把能力当承诺写给用户了。**只绿不调用是最贵的一种幻觉。**

- **组件发现的唯一真源**：`tools/market/component_discovery.py`。
  需要遍历组件配方时**必须**用 `iter_component_recipes()`，不要自己写 `glob`/`iterdir` ——
  目录形状是 `components/<分类>/<id>/`，一层 glob 会扫到空且报错伪装成「未找到任何组件配方」。
  有反向索引门禁 `tools/gates/check_component_discovery.py` 守着这一点。
- **诊断探针**：`python tools/qa/probe.py --target <模块>:<类.方法> --test <测试>`
  **不改源码**就观察某函数每次调用的参数/返回/异常。
  用于「测试红了但不知道为什么」——本会话有一条测试卡了很久，
  用探针一次看清了「信任根解析到了随包路径而不是测试注入的路径」。
  模板在 `tools/qa/probe_template.py`（独立文件，避免嵌套 f-string 的转义地狱）。
- **memory 快照**：`python tools/qa/backup_memory.py [--list|--restore <名>]`
  `memory/` **不在任何 git 仓库里**（跨会话私有工作记忆），代价是**零回滚能力**。
  2026-11-27 一天内我两次用「读出全文 → 拼字符串 → 整个写回」改它，
  `RULED_OUT.md` 949→47 行、`PAIN_POINTS.md` 100 739→52 806 字节，**均不可恢复**
  （其中一次的根因是 `read` 对大文件有返回上限，拿 `lines` 拼回全文会静默丢弃超限部分）。
  快照用 `copytree` 做**完整拷贝**、带 UTC 时间戳永不覆盖；`--restore` 前会先把当前
  状态也备份一份（否则「恢复」本身又是一次不可逆操作）。

- **安全替换**：`python tools/qa/safe_edit.py --file <文件> --find <原文> --replace <新文>`
  **先验证语法，再写盘**。本会话我用批量正则改结构化代码改坏 4 次
  （元组粘连、import 插进括号、`_()` 位置错、变量作用域错），全部是写盘后才发现。
  这个工具在写盘前做三件事：断言锚点出现次数、替换、`ast.parse` 验证。
  失败时**文件保持原样**。
- **分层门禁**：`python tools/self_verify.py --set syntax`（本机实测约 4 秒，随改动文件数变化）
  只查改动的 `.py`：`ast.parse` + ruff + 单文件 mypy。
  `static` 要一分钟上下 —— 改一行等一分钟的实际后果是「先写下去、等门禁再说」。
  完整判据仍是 `--set static`；`syntax` 只是「最便宜的时机」那一层。
- **慢测试扫描**：`python tools/qa/slow_tests.py [--path tests/unit/core] [--threshold 1.0]`
  跑一遍全量，按**用例**与**目录**两个维度汇总耗时。
  用于「CI 比本地慢很多」这类排查 —— 2026-11-22 我在这上面
  逐个假设逐个推翻，浪费了十几轮，因为**手上根本没有数据**。
  它是测量工具，不是判据：机器差异大，不设「必须多快」的门槛。
- **CI 日志**：`python tools/qa/ci_log.py [--run <id>] [--errors-only] [--raw]`
  把 `gh` 的原始日志变成可读摘要：自动剥掉 ANSI 转义与 ISO 时间戳，
  按 job 列出失败步骤与关键错误行。缺省自动找最近一次失败的 run。
  不自己发 HTTP 请求 —— `gh` 处理了认证与 API 版本，重写一遍只会更脆弱。

**写新工具时的两个高频陷阱（本项目已踩过多次）**：
- **直接运行找不到 `tools` 包**：`python tools/xxx/yyy.py` 的 `sys.path[0]` 是脚本目录，
  不是仓库根。每个 `tools/` 下的可执行脚本都要在导入项目内模块**之前**加：
  ```python
  _ROOT = Path(__file__).resolve().parents[N]   # 指到仓库根
  if str(_ROOT) not in sys.path:
      sys.path.insert(0, str(_ROOT))
  ```
- **子进程编码**：`subprocess.run(..., encoding="utf-8")` 必须同时传 `env=utf8_env()`
  （`from tools.child_env import utf8_env`）。否则 Windows 下子进程按 cp936 写，
  中文变 `U+FFFD`。`tools/gates/check_subprocess_encoding.py` 会判红。

**本地工具链同步（维护者 2026-11-23 指出）**：

> 「有时候你代码里升级了，但本地也要同步升级。」

`python tools/gates/check_local_toolchain_sync.py` 检查本地 `ruff` / `mypy` /
`coverage` / `pytest` 是否与 `constraints/quality.txt` **逐字相等**。

**为什么必须逐字相等，而不是「装最新版」**：CI 就是按 constraints 装的。
本地版本比 constraints 旧 ⇒ 「本地绿、CI 红」（一轮 40 分钟才发现）；
本地比 constraints 新 ⇒ 「本地红、CI 绿」（同样误导）。
两个方向都是自找的浪费。

它已进 `static` 集合。CI 里必然通过（CI 正是按 constraints 装的），
**价值在本地**：跑 `--set static` 时立刻告诉你版本漂了，并打印可照抄的
升级命令。

实证：2026-11-23 一次检查就发现 ruff 0.16.4≠0.17.6、mypy 2.3.1≠2.4.1、
coverage 7.15.4≠7.17.3、pytest 9.1.1≠9.2.0 —— **四个全漂了**。

**判据纪律（最容易翻车）**：
- 判据必须**确定性**：「看起来正常」≠「运行时正确」；偶然正确 ≠ 正确。
- 新守卫**必须做反向断言**（装回缺口 ⇒ 必须红 ⇒ 字节级还原）；只绿不红等于没装护栏。
- 「选中 0 个用例 / 命令数为 0」必须判红 —— 空集合会让所有断言恒真。
- 行尾**按字节实测**：换行规则以 `.gitattributes` 为唯一准据——文本默认 LF，仅 `*.bat` / `*.cmd` 检出转 CRLF，`*.ps1` / `*.sh` / `*.command` 钉死 LF；注入式改动的锚点写 `\n` 前先按字节确认目标文件实际行尾，避免在 CRLF 文件上静默不匹配。
- **CI 看到的源码 ≠ 本机看到的源码**：跨仓守卫要留意 `constraints/market-ref.txt` 的固定快照。

**归档纪律（2026-11-20 补，来自一次真实失误）**：
- **归档 = 移走原文，不是复制、不是重写**。根 `../archive/` 放已完成内容与锚文件的旧章节；
  `docs/archive/` 放仓内受治理的历史快照。两处都不改写既有正文。
- **移出章节前必须先固化原件**：把待移出的原文块**先写入临时文件并记下 sha256**，
  归档内容**从那个文件原样搬过去**，不得在搬运途中重打、重排或「顺手修正」。
  搬完再用同一算法重算摘要比对。
- **为什么**：原文往往只存在于正在被反复编辑的工作区里，没有中间版本。
  边改边搬会让「切片摘要」与实际归档文本**对不上**，而摘要又是唯一可审的凭据 ——
  2026-11-20 归档 §14.11 时就因此丢了 4 行空行、还把表格改了一处，
  只能事后声明瑕疵。**宁可多一次落盘，也不要让摘要失真。**
- 归档文件若确实无法保持逐字节（例如源已被覆盖），**必须在文件开头显式标注**
  「重建版 / 摘要不一致」及原因，`《优化方案.md》` 的索引块同步标注 —— 不掩盖。

**git 红线**：绝不用 `git rm`；绝不用 `git stash`；不在 worktree 里跑会触发 `git gc` 的操作；
远端真值只用 `gh api` 核实（本地 `origin/*` 可能被沙箱回滚而失真）。

**凭据**：冷私钥只在维护者指定的桌面档案目录（**不入仓、不读取其内容**，只按路径交给签名工具）；
绝不 echo / 复述任何 token。

## 三、当前仍然有效的决策（详见 `../优化方案.md` §10.1 / §12；不属于锚，随优化演进需重新评估）

- **不引入 MCP**：CLI 即 agent 面（`python tools/gates/check_agent_surface.py --json` 导出契约）。
- **许可白名单＝方向 B（收紧）**：插件与插件依赖的许可白名单**不含 AGPL / GPL 系**。
- **不融合 stealth-browser-mcp**：其价值主张落在「规避风控 / 隐匿身份」，属明确不融合范畴。

## 四、改完要报告什么

已验证的内容、未验证的外部条件、以及任何保留的历史构件 —— 分开写清楚，不要把「什么都没变」当成绩。
