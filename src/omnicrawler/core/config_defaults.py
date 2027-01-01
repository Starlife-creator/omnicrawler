"""OmniCrawler 核心配置默认值字典与支持的数据源类型。"""

from __future__ import annotations

from typing import Any

from .builtin_references import DEFAULT_PDF_TEMPLATE
from .migrations import CURRENT_CONFIG_VERSION
from .utils import user_agent

SOURCE_KINDS = {
    "static_html", "crawl", "focused", "incremental", "url_list", "rest",
    "graphql", "form", "sitemap", "feed", "browser", "file", "media",
    "websocket", "sse", "long_poll", "redis", "scrapy",
    "site_wordpress", "site_drupal", "site_mediawiki", "site_discourse", "site_oai_pmh",
}

# AI defaults merged from former standalone AI_CONFIG_DEFAULTS
DEFAULTS: dict[str, Any] = {
    "ai": {
    "mode": "disabled", "default_provider": "", "providers": {},
    "routing": {}, "fallback": ["deterministic"],
    "privacy": {
        "allow_page_text": False,
        "allow_pdf_content": False,
        "allow_screenshots": False,
        "allow_cookies": False,
    },
    "budget": {
        "max_cost": 0.0,
        "max_tokens_per_request": 4096,
        "log_calls": True,
        "maximum_requests": 0, "maximum_input_characters": 0,
    },
},
    "config_version": CURRENT_CONFIG_VERSION,
    "project": {"name": "omnicrawler_project", "workspace": "work/default"},
    "source": {
        "kind": "static_html", "seeds": [], "auth_check": {},
        # ---- 以下 7 个键：运行时真实读取，2026-12-05 才补进 schema ----
        # 同 browser 段那 9 个键的成因：被读取、被文档写、被随包示例写，
        # 却不在 DEFAULTS ⇒ 不在 section_whitelist ⇒ validate/preflight 报「未知字段」。
        #
        # 插件源（契约 2）的输入文件入口。**一律按运行工作区内解释**，解析后必须仍落在
        # 工作区内、且命中插件 manifest 的 input_files 白名单；越界一律拒绝、不静默回落
        # （判定唯一真源：plugins/plugin_input_paths.resolve_input_entries）。
        # 空串/None = 未声明入口。docs/PLUGIN_CONTRACT.md 的「source.seed 载荷」一节。
        "file": "",
        "input_file": "",
        "files": None,
        # Scrapy 桥接（sources/frameworks.run_scrapy）专用。
        # ★ execution_contract 必须显式写 trusted_external 才会放行 —— 它运行的是
        #   **不受宿主出网策略约束的**第三方 Python spider，默认值刻意不是它。
        # ★ 空串/缺省都走「不等于 trusted_external ⇒ 拒绝」，所以默认值不改变行为。
        "execution_contract": "",
        # Scrapy 子进程的总超时秒数（必须落在 (0, 300]）与产出字节上限（[1, 1e8]）。
        # 两个都是**硬边界**：超时杀掉本轮拥有的进程树，超限判结果无效。
        "timeout_seconds": 60,
        "max_output_bytes": 50_000_000,
        # Scrapy 产出 0 条记录时是否放行。默认 False = 「一条都没采到」必须报错，
        # 而不是把空结果当成功（那会让下游把「没采到」读成「这个源没有内容」）。
        "allow_empty": False,
        # WebSocket 握手超时秒数（fetching/streams.py），实际取值被夹在 [0.1, 30]。
        # 只约束**握手**阶段；recv 的等待由 duration_seconds 兜底。
        "open_timeout_seconds": 30.0,
    },
    "crawl": {
        "strategy": "bfs", "max_pages": 100, "max_depth": 3,
        "same_host": True, "allow_domains": [], "deny_patterns": [],
        "allow_patterns": [], "focus_keywords": [], "concurrency": 4,
        # Optional bounded scheduling of already-eligible, explicitly marked next pages.
        "priority_pagination": {},
        # Optional reserved submission slots per coordinator role; unused/empty-role reserves are borrowable.
        "role_request_reserves": {},
        # Literal path-segment prefixes: rank existing HTML page links, never authorize new ones.
        "priority_detail_paths": [],
        # Run-local online ranker using only pre-visit URL and anchor features.
        "priority_learning": False,
        # ★ 内置写操作语义 URL 拦截的**显式放行**表（正则）。留空＝完全启用内置保护
        #   （见 security/policy.py 的 _BUILTIN_WRITE_GUARD_PATTERNS）：带「加入购物车 / 下单 /
        #   登出 / 删除」语义的 URL 默认不跟随，避免对第三方产生真实副作用（2026-09-18 走查 R1.4）。
        "allow_write_patterns": [],
        # ★ 2026-12-04：链接发现时剥离**纯归因类**查询参数再入队。
        #   实测：一篇 `/article/1?utm_source=newsletter` 与 `/article/1?utm_source=twitter`
        #   会被当成两条不同请求 **各抓一次**（同一篇正文抓三遍），既浪费预算，
        #   也对站点产生无谓负载。而 `quality.dupe_filter` 早就有剥离逻辑 ——
        #   它只用在**取值归一**，没接到采集入口。
        #
        #   名单**刻意只含纯归因参数**（utm_* / gclid / fbclid / msclkid / yclid …）。
        #   `ref` / `from` / `source` / `spm` 虽然也常见，但在部分站点上确实参与内容
        #   选择（如 `?source=archive`），**不纳入**：宁可多抓一次，不可抓错页面。
        "dedupe_tracking_params": True,
        # ★ 2026-12-04：**按站点**补充"纯追踪"参数（小写），默认空。
        #   内置名单只收纯归因的那几个（utm_* / gclid / fbclid …）；
        #   `ref` / `from` / `source` / `spm` 刻意**不**内置 —— 它们在部分站点上
        #   确实参与内容选择，剥错会抓到**另一个页面**且不报错。
        #   遇到"这个站点的 X 参数确实只是追踪"的情况，在这里显式加，
        #   让那条判断成为有记录的站点知识，而不是散落在源码里的特例。
        "strip_extra_params": [],
        # 单个域名上的并发上限（双层限速的第二层，第一层是 crawl.concurrency）。
        # 0 = 不设域名级上限（只看全局）。读取点：fetching/async_fetcher.py 与
        # runtime/live_concurrency.py（自适应准入按它构造 DomainAdmission）。
        "per_domain_concurrency": 0,
        # 退出路径 drain 的总超时秒数（实测下限 1.0）：超时后取消在途 future 并安全收尾，
        # 而不是让一次收尾无限等下去。读取点：pipeline/_run.py。
        "drain_timeout_seconds": 30,
        # Opt-in coordination: promote completed fetch results out of the fetch
        # slots, refill those slots, then process results (slow parse/OCR overlaps
        # with the next fetches). Sequential/paginated modes stay on the old loop.
        "overlap_processing": False,
        "overlap_export": False,
        "overlap_ready_bytes": 32 * 1024 * 1024,
    },
    "http": {
        "engine": "urllib",
        "user_agent": user_agent("+contact: change-me@example.com"),
        "timeout_seconds": 25, "retries": 3, "delay_seconds": 1.0,
        "retry_base_seconds": 1.0, "retry_max_seconds": 30.0,
        "retry_jitter": 0.25,
        "retry_on_status": [408, 425, 429, 500, 502, 503, 504],
        "max_redirects": 10,
        "auto_browser_fallback": True,
        "respect_robots": True, "robots_fail_closed": True,
        "robots_cache_ttl_seconds": 3600, "robots_max_bytes": 2_000_000,
        # ★ 2026-12-04：robots `Crawl-delay` 的上限（秒）。默认 60；**设为 0 表示不设上限**
        #   （完全照抄站点声明）。存在的理由：站点偶有把 `Crawl-delay` 写成 3600 的
        #   （多数是配置错误），照抄会让一次采集停摆一小时；但它必须**可调**，
        #   因为"要多保守"是策略决定，不该写死在代码里。
        "crawl_delay_cap_seconds": 60,
        "verify_tls": True, "max_response_bytes": 50_000_000,
        # P2-5：关闭 TLS 校验时必须点名的免校验主机（作用域收紧，见 security/tls_scope.py）。
        "tls_insecure_domains": [],
        "allow_private_network": False, "resolve_dns": True,
        "dns_fail_closed": True, "dns_cache_ttl_seconds": 60,
        "headers": {}, "proxy": "",
        # ★ 2026-11-27：连接复用（keep-alive）。**默认关闭** ——
        #   开启后走自建连接（仍固定到已批准 IP），每页省一次 DNS+TCP+TLS 建连。
        #   实测 10 页 14.0s → 3.7s（3.7x）。只对幂等 GET/HEAD 生效。
        "keep_alive": False,
        # Retry-After 响应头的封顶秒数（同步与异步两条路径同源，见
        # http_client.py 与 async_fetcher.py）。默认 60：恶意/误配的 Retry-After
        # 会让一次采集无限长睡，封顶把「等多久」变回可预期。
        "retry_after_cap_seconds": 60,
        # Selenium 路径的看门狗秒数：超过它仍未完成（含 BiDi 拦截事件流挂起）
        # 就停掉本驱动拥有的进程树并报错，而不是留一堆孤儿进程。默认 90。
        "selenium_watchdog_seconds": 90,
        # UA 档位名（services/doctor.py 的合规预检读它）。空串 = 不指定档位，
        # 由 http.user_agent 单独决定。doctor 会按 UA_PROFILES 核对档位名，
        # 并对含 random/fake/spoof/canvas 等**指纹伪造**语义的档位告警。
        "user_agent_profile": "",
    },
    "egress": {
        "enabled": True,
        "allowed_schemes": ["http", "https", "ws", "wss"],
        "allowed_ports": [],
        "allowed_domains": [],
        "credential_domains": [],
        "credential_purposes": [
            "fetch", "login", "redirect", "robots", "browser", "stream", "ai", "storage", "plugin"
        ],
        "maximum_requests": 0,
        "maximum_bytes": 0,
        "maximum_concurrency": 0,
        "maximum_runtime_seconds": 0,
        "maximum_cost": 0,
        "circuit_failure_threshold": 5,
        "circuit_recovery_seconds": 30,
        "audit": True,
        "allow_unintercepted_selenium": False,
        # S2.5.12：Selenium BiDi 逐请求拦截默认开启（安全默认），
        # 引擎不支持或拦截不可用时给出清晰指引而非静默直连
        "experimental_selenium_bidi_guard": True,
    },
    # A-P2-2：审计哈希链配置。strict_chain=True 时重放校验失败 fail-closed 抛错；
    # chain_path 相对项目工作区解析，默认落 logs/audit-chain.jsonl。
    "audit": {
        "chain_enabled": True,
        "strict_chain": False,
        "chain_path": "logs/audit-chain.jsonl",
    },
    # A-P3-5：自适应 / 限流 / 复核权重等阈值集中口径（默认值 + 校验区间见 validate_config）。
    "tuning": {
        # 复核风险评分权重（review/review_workbench.py risk_score），均为非负数值。
        "review_weights": {
            "missing_required": 30, "rule_conflict": 20, "ai_conflict": 15,
            "structure_drift": 20, "ocr_quality": 20, "duplicate": 10, "pending_deletion": 25,
        },
        "adaptive_window": 30,
        "adaptive_audit_limit": 200,
        "adaptive_cooldown_seconds": 10,
        "live_history_window": 16,
        "live_audit_limit": 200,
        "live_domain_capacity": 1000,
        "run_control_poll_min_seconds": 0.05,
        "run_control_poll_max_seconds": 1.0,
    },
    "browser": {
        "engine": "playwright", "headless": True, "pool_size": 2, "actions": [],
        # Scheduled pool (opt-in for old/new comparison). Zero disables a bound.
        "pool_scheduler": "legacy", "pool_idle_seconds": 0,
        "pool_max_tasks": 0, "pool_max_rss_mb": 0,
        # **内核族**（不是驱动名）：用户选的「当前内核」持久化在这里。
        # 空串 = auto（按 `capability_slots` 的优先级自动选）。
        #
        # 与 `engine` 的区别：`engine` 是驱动（playwright / selenium），
        # `kernel_family` 是同一驱动下的引擎（chromium / firefox / webkit）。
        # 混用会让「换内核」变成「换驱动」，那是两件事。
        #
        # A concrete provider selects driver+family; family/engine remain valid for older projects.
        "kernel_family": "",
        "selenium_fallback_engine": "none",
        "capture_api_responses": True, "max_api_response_bytes": 1_000_000,
        "max_api_capture_bytes": 10_000_000,
        "auto_generate_api_templates": True,
        "api_capture_origins": [],
        # 呈现层修正开关（2026-12-05 收敛）：off=不注入任何脚本（默认）；
        # low/medium/high=注入 stealth.min.js + navigator.webdriver 覆盖（三个值等价）。
        # 它只让无头浏览器呈现为正常有头浏览器，**不做**指纹伪造、不做行为模拟。
        # 默认 off：注入脚本会让「我们是什么」对用户不透明，显式开启才是知情同意。
        # UA 恒取 http.user_agent（诚实自报铁则不因这个开关放宽）。
        "stealth_level": "off",
        # ---- 以下 9 个键：运行时真实读取，2026-12-05 才补进 schema ----
        #
        # ★ 为什么补：它们**一直**被 fetch 路径读取（browser_pool / browser_fetcher /
        #   browser_launch），却既不在 DEFAULTS、也不在 validate_config 的
        #   `section_whitelist`（白名单来自 `set(DEFAULTS["browser"])`）。
        #   于是 `wait_until` —— 一个**随包示例就带**（examples/configs/browser.yaml:8）、
        #   **文档里写着**（docs/CONFIG_REFERENCE.md:122）的正式键 —— 会被
        #   `validate --strict` / `preflight` 报成「未知字段」，与真拼写错误同级。
        #   假警告比没警告更糟：它教用户忽略这一类提醒。
        #
        #   另一面同样坏：`readiness` / `collection` 是虚拟列表采集的**唯一**入口，
        #   却被判成拼写错误 —— 用户照文档写完，工具告诉他「没有这个字段」。
        #
        # ★ 每个默认值取**代码里的字面量**，不是另编一个：
        #   改默认值会改变行为，声明必须与实现一致。
        #
        # 导航等待条件（Playwright `page.goto(wait_until=...)` 的同名词）。
        # networkidle 在轮询/埋点/长连接页面上永不静默；超时**不等于**导航失败，
        # browser_pool 会降级为「用已加载 DOM 继续」（见其 _render 的超时分支）。
        "wait_until": "networkidle",
        # 数据就绪判据（虚拟列表/异步渲染）。空映射 = 不声明 ⇒ 抓完即走。
        # 非空时必须给 selector；字段契约见 fetching/browser_data.wait_for_data
        # （timeout_ms/stable_ms/min_count/response_url/text_not）。
        "readiness": {},
        # 虚拟列表采集判据。空映射 = 不采集（走 page.content()）。
        # 非空时 item_selector **必须等于** extract.item_selector，否则直接抛错。
        # 字段契约见 fetching/browser_data.collect_virtual_items。
        "collection": {},
        # 视口尺寸。**None = 不声明**，交由 Playwright 默认（不是「没有这个键」）。
        # 非 None 时必须恰好含 width/height 两个 int（1..16384），否则 _new_context 抛错。
        "viewport": None,
        # 附加浏览器启动参数（Chromium 专属的无头保真参数由
        # fetching/browser_launch.build_launch_args 统一追加，这里只放用户自己的）。
        # **禁止**用它在 launch_args 里关闭 TLS 校验（--ignore-certificate-errors）：
        # 唯一的 TLS 放松点是 http.verify_tls + http.tls_insecure_domains（可审计），
        # 走 launch_args 属于绕过审计的 MITM 面，build_launch_args 会直接抛错。
        "launch_args": [],
        # 是否为 Selenium 路径启用持久化 Chromium profile（按 host+account 分配目录）。
        # 默认 false：开启会在工作区留下 browser_profiles/ 状态，属于跨运行残留。
        # 它同时是「Selenium 不可用时不得静默回退 Playwright」的三个阻断条件之一。
        "persist_profile": False,
        # Playwright 的 channel（如 chrome-for-testing）。空串 = 用内置默认
        # （browser_launch.PLAYWRIGHT_CHROMIUM_CHANNEL）。**仅在** Playwright+Chromium
        # 且未指定 executable_path 时生效；其它组合一律为 None。
        "channel": "",
        # 自带浏览器可执行文件路径。空串 = 用 Playwright 自带那套 Chromium。
        # 指定它时**不再套 channel** —— channel 指向的是 Playwright 自带二进制，
        # 套上去会指向错误的可执行文件（见 browser_launch 的 executable_path 分支）。
        "executable_path": "",
        # 显式指定浏览器内核提供者 id（优先于 kernel_family 与 engine）。
        # 空串 = auto。用于「换内核不换驱动」：playwright-firefox / selenium / system-browser …
        "provider_id": "",
    },
    # U1/U3（§11.1）：storage_state 快照与 HTTP cookie jar 的路径规则见
    # fetching/session_state.py。bridge_to_http 默认开启（用户手动登录一次后
    # 应当被 HTTP 引擎直接复用），关闭只影响之后的同步、不删除已存会话。
    "session": {"persist_cookies": False, "name": "default", "bridge_to_http": True},
    "auth": {"provider": "", "options": {}},
    "extract": {
        "mode": "auto", "parser": "", "extractor": "", "item_selector": "", "fields": {},
        "json_columnar": False,
        "quality_threshold": 0.8, "review_low_confidence": True, "review_policy": "recall",
        # table 模式的表格 CSS 选择器（extraction/extractors.TableProcessor）。
        # 随包示例 examples/configs/table.yaml 就写着它，却此前不在 schema ⇒ 报未知字段。
        "table_selector": "table",
    },
    "data_quality": {
        "entity_fields": [],
        "entity_resolution": {"aliases": {}, "csv": ""},
        # ★ 空列表 = 「用记录里实际存在的非空文本字段」（见 data_intelligence._effective_dedup_fields）。
        #   旧默认是英文硬编码 ["title", "text"]，而本项目分析器产出的字段名是中文（标题 / 正文 / …）
        #   ⇒ 取不到任何值 ⇒ 一条记录都不进入 simhash ⇒ near_duplicates 恒为 0，
        #   而质量报告照样给 average_quality_score: 1.0（2026-09-18 走查 R1.1。
        #   即「判据从未被调用」被误读成「没有重复」——度量失败伪装成业务结论）。
        "near_duplicate_fields": [],
        "near_duplicate_hamming": 3,
        "near_duplicate_max_records": 5000,
    },
    "transformers": [],
    "download": {
        "enabled": False,
        "verified_pdf_manifest": False,
        "extensions": [".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".zip"],
        "media": False,
    },
    "selection": {
        "topic": {
            "enabled": False,
            "include_any": [], "include_all": [], "exclude": [],
            "match_on": ["url", "anchor", "title", "heading", "text"],
            "keep_uncertain": True, "filter_records": True,
        }
    },
    "updates": {
        "enabled": False, "revisit_completed": False,
        "identity_fields": [],
        "coverage": "snapshot",
        "notifications": {"enabled": False, "include_removed": False, "webhook_url": "", "webhook_token_ref": ""},
        "ignored_fields": ["fetched_at", "updated_at", "crawl_time", "timestamp"],
        "detect_same_url_changes": True, "keep_versions": True,
        # 是否用条件请求（If-None-Match / If-Modified-Since）做增量重验。
        # 默认 True：只对 GET、且本次**不需要响应体**的请求生效（pipeline/_fetch.py）。
        # 关掉它会让每次重访都完整重抓 —— 那是「更保险」还是「更费预算」由用户决定。
        "use_conditional_requests": True,
        # ★★ `confirm_missing_runs` 已**删除**（2026-09-30 用户拍板）。
        #   它从 v1.1.0（初始历史）起就**只有默认值与校验、零消费点** —— 连它引用的测试文件
        #   (`test_v110_features.py`) 都全仓不存在 ⇒ "删除需连续 N 次确认"这条不变量**从未实现**。
        #   实际保护走另一条路：`review/run_compare.compare_runs`（后一次运行**完成**才确认
        #   `removed`，未完成则降级 `possibly_removed`）。
        #   ★ 删除而不是保留的理由：**一个不生效的开关会误导**（把它 2→5 会让人以为更保守）。
        #   本仓已把"定义但零调用点"当明确缺陷类型（`yaml_editor` 的 `REQUIRED_TOP_KEYS` 即先例）。
        #   若你的配置里仍有它，会收到一条**未知字段警告**（不是错误）——删掉即可。
    },
    # 应用自更新（issue #88）：检查新版本 + 应用**已签名**升级包（stage/apply/回滚）。
    # ★ 与上面的 `updates` 段**无关**（那是网站变更监控），故另立一段，别混。
    # ★ 两条红线：**不设默认信任根**、**不设「跳过验签」开关**——缺任一配置即视为禁用，
    #   不会"降级为不校验"（§10.7 安全不降级）。
    "self_update": {
        # 更新源基址：远程目录（https://…）或本地目录，内含 update.json 与各平台资产。
        # 留空 = 禁用。**不指向任何特定托管方**（§10.7 不做「core 硬编码 GitHub API 调用」），
        # 本地目录形态同时让离线/内网镜像开箱可用。
        "feed_url": "",
        # ed25519 信任根公钥（base64 编码的 32 字节；也接受 "hex:" 前缀的十六进制）。留空 = 禁用。
        # 与 `services/updater.UpgradeManager` / `services/component_manager` 同一信任根语义。
        "trusted_public_key": "",
        # 资产键的版本后缀：Standard / Full（对齐发布资产命名
        # `OmniCrawler-<ver>-<OS>-Portable`（2026-12-04 起不带 edition 段），
        # 键的完整形态仍为 `<platform>-<edition>`）。
        "edition": "Standard",
    },
    # AutoDataCleaner 值清洗：L1 幂等 + L2 规则默认开，L3（LLM）槽位默认关
    "quality": {
        "normalize": {
            "enabled": True,
            "l1_enabled": True,
            "l2_enabled": True,
            "l3_enabled": False,
            "money_unit": "元",
            "date_format": "iso",
            "strip_tracking": True,
            "types": {},
        }
    },
    "incremental": {"skip_unchanged": True, "archive_raw": True},
    "regression": {"enabled": True, "max_fixtures": 50},
    "processors": {
        "pdf": {
            "enabled": False,
            "config": DEFAULT_PDF_TEMPLATE,
            "project_config": "",
            "skip_ocr": False,
            "main_records": "none",
            "ocr_backend": "none",
            "ocr_component": "",
        }
    },
    "outputs": {
        "jsonl": True, "csv": True, "xlsx": True, "parquet": False, "duckdb": False,
        "exporter": "default", "plugin_exporters": [], "optional_plugin_exporters": [],
        "ai_act_summary": False, "privacy": None,
    },
    "storage": {
        "records_fts_enabled": False,
        "working_records_enabled": False,
        "objects": {"backend": "local", "local_directory": "."},
        "records": {
            "backends": [], "fail_open": False, "max_errors": 200, "include_pdf_projections": False,
            "write_batch_size": "adaptive",
        },
        "retention": {"raw_days": None, "artifacts_days": None, "diagnostics_days": None},
    },
    "plugins": {
        "workspace_paths": [],
        "paths": ["plugins/", "plugins_installed/"], "allow_external_paths": False, "fail_open": False,
        "hook_fail_open": False, "hook_options": {},
        # 旧版全局权限池仅用于单插件迁移兼容；新授权必须绑定插件与载荷哈希。
        "approved_permissions": [],
        "permission_grants": {},
        # None 保持旧项目“已安装即启用”；GUI 首次管理市场插件后写入显式 ID 列表。
        "enabled_market_plugins": None,
        "trust_public_key": "",
        # 签名策略：strict（默认）= 未签名拒载、本地创作者签名经信任询问确认；
        # developer = 未验签/未信任作者时警告放行（仅测试与本地开发）。
        # 市场目录（plugins_installed/）的插件始终要求维护者签名（信任根）。
        "signature_policy": "strict",
        # AST 静态检查豁免列表（加载前拦截 subprocess/ctypes/eval/os.system 等危险模式）。
        # 与插件文件内 "# omnicrawler: allow-ast <名称>" 注释等效；豁免必须显式、可审计。
        "ast_allowed_patterns": [],
        # OmniCrawler 市场 catalog 基址（单一可迁移配置）。所有 catalog 内部路径均为相对此基址
        # 的相对路径；迁移到独立仓库或自托管 HTTP 服务时，只需改这一项。
        # 默认连在线独立市场仓（GitHub raw 基址）；插件/模板上架即时可见、无需重新发版。
        # 联网失败自动回退 bundled_catalog_dir 内置离线快照。迁移/自托管改这一项即可。
        "catalog_url": "https://raw.githubusercontent.com/Starlife-creator/OmniCrawler-market/main",
        # 离线/便携构建内置的 catalog 快照目录（相对或绝对路径，相对应用根解析）。
        # 默认 "market"：仓库根 market/ 为内置快照（出包时打入 catalog.json + 信任根公钥 + 首发模板），
        # 用户开箱即可离线浏览/安装市场；找不到时回退 local_fallback（../OmniCrawler-market）或 catalog_url。
        "bundled_catalog_dir": "market",
        # ---- Phase 2a B5：子进程运行时配置键 ----
        # 三态：auto（按路由裁决）/ force_subprocess（总闸）/ legacy_in_process（逃生开关）。
        "runtime_backend": "auto",
        # 豁免表：[{plugin_id, version_range, reason, expires（必填，ISO8601）}]；
        # 显式强制进程内（绕过批准矩阵）；解析损坏 → fail-closed 视为空表。
        "in_process_allowlist": [],
        # 逃生开关（另可用环境变量 OMNICRAWL_ALLOW_UNSANDBOXED_PLUGIN=1 双通道）；
        # 每次启用写审计。
        "sandbox_escape": False,
        # ★ 2026-12-05：**显式降级档开关**（Windows 必需）。
        #
        # 为什么需要它：``resolve_sandbox_mode`` 在 Windows 上不再返回 ``os`` 档
        # （AppContainer 只探测导出、未接线；受限令牌/Low IL 零实现）。未开本键
        # 时 Windows 一律 ``refuse``（fail-closed）；开了才走 ``degraded``。
        #
        # degraded 的实际边界 = 子进程 + ``-I -S`` 导入隔离 + Job Object 内存上限
        # （``subprocess_memory_mb``，与 mode 无关）。**它不是 OS 沙箱**，只表示
        # 「用户显式接受没有 OS 级隔离」。
        #
        # ★ 此前这个键**未在 DEFAULTS 声明**，只在适配器里被
        #   ``plugins_cfg.get("allow_degraded_sandbox", False)`` 读 —— 于是用户
        #   按 refuse 文案手写它之后，``validate_config`` 会把一个**正式功能键**
        #   报成「未知字段」warning（``config.py`` 的 plugins 白名单来自
        #   ``set(DEFAULTS["plugins"])``）。这正是该文件里反复出现的那类
        #   「假警告比没警告更糟」。
        "allow_degraded_sandbox": False,
        # 额外信任根公钥列表（企业私有市场/自建根场景，G1 联动 catalog 签名）。
        "trust_roots": [],
        # 启动期对已装市场插件的回扫（K56）：services.offline_dependency_resolution
        # 在运行预检时用**本机已保存的签名目录缓存**比对已装版本与墓碑；不改安装/更新时
        # 的拒装裁决。缓存缺失/损坏只算未知，明确报告不声称知道离线期间的新撤销。
        "revocation_check": True,
        # 会话调用超时；冻结冷启动握手单独放宽 60s（onefile 自解压，C1）。
        "subprocess_timeout_seconds": 30,
        # 插件子进程内存上限（MB）：Windows 走 Job Object（JOB_OBJECT_LIMIT_PROCESS_MEMORY），
        # Unix 走 resource.setrlimit(RLIMIT_AS)。
        #
        # ★ 2026-11-29 接线：此前这个键**零读取点**，而 Windows 侧的
        # _apply_windows_job_object() 只返回骨架状态串 —— 等于 Windows 上插件
        # 子进程**没有任何内存上限**，一个失控插件可以把宿主机器吃光。
        # 现在宿主经 OMNICRAWL_PLUGIN_MEMORY_MB 传进子进程，由它施加。
        # 超限的表现是子进程 OOM / 分配失败（而不是宿主杀会话）—— 这一点与
        # 「会话内多次调用复用同一进程」的确定性约定一致。
        #
        # ⚠ **512 对重型插件可能偏小**：一个在子进程里解码大图并跑推理的插件
        #   （OCR / 模型类）峰值可达数百 MB 到 1 GB+。若某插件因 OOM 反复失败，
        #   先把它调大再排查 —— 这不是「插件有 bug」，是限额按默认值生效了。
        #   调大的方式：本键（对全部插件生效）。按插件单独限额尚未实现。
        "subprocess_memory_mb": 512,
        # 全局并发会话上限（N×512MB 资源总和控制；作用于会话）。
        "subprocess_max_concurrent": 4,
        # 会话崩溃后是否自动重 spawn（默认否，保持确定性）。
        #
        # ★ 2026-11-29 接线：此前这个键**零读取点** —— 适配器从不重启，
        #   于是它在实现上其实**无法开启**（注释与行为不一致）。
        #   现在显式配 true 时会真的重启**一次**：只对「会话已死」的
        #   E_RESOURCE 重试；协议错 / 插件内部异常重来一次结果一样，
        #   重试只会掩盖根因。
        "session_restart_on_error": False,
        # 插件每日请求/字节配额（E_QUOTA 来源；与 maximum_requests 构成双层量约束）。
        "network_daily_quota": {},
        # 数据外传关联检测策略：prompt（个人默认，共现提示）/ block（企业档，共现阻断）。
        "egress_policy": "prompt",
    },
    "resources": {
        "profile": "balanced",
        "adaptive_concurrency": True,
        "maximum_process_tree_bytes": 0,
        "minimum_free_disk_bytes": 536_870_912,
        "maximum_runtime_seconds": 0,
        "maximum_workspace_bytes": 0,
        "check_interval_seconds": 5,
    },
    "diagnostics": {
        "retention_days": 30,
        "max_files": 500,
        "max_bytes": 500 * 1024 * 1024,
    },
}
