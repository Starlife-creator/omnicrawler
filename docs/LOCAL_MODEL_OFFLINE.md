# 完全离线运行（本地模型）

> 适用版本：1.3.0 · 配置协议：v5 · 维护状态：现行

本文说明如何让 OmniCrawler 的 **AI 增强能力**在**数据不出本机**的前提下运行：
用 Ollama 之类的本机推理服务充当 OpenAI 兼容端点，OmniCrawler 只把请求发到
`127.0.0.1`，不经过任何云端。

**边界先说清楚**（详见第 6 节）：本项目**不内嵌推理栈、不做量化/微调、不托管模型**。
推理由你本机安装的 Ollama 负责；OmniCrawler 只是把它当作一个 OpenAI 兼容端点来调用。

## 1. 采集本身不需要 AI

抓取、去重、字节/语义变更检测**从不依赖 AI**（见 `services/ai_providers.py` 模块
docstring：「The crawler never needs AI to fetch, deduplicate or detect byte/semantic
changes」）。所以「完全离线」分两层：

| 层 | 离线是否可行 | 说明 |
|---|---|---|
| 采集 + 规则提取（CSS/XPath/JSONPath） | **可行** | 目标站点可达即可，AI 全程不参与 |
| AI 增强（字段推荐、选择器修复、内容分析） | **可行，需本机推理服务** | 本机端点 + 无 API Key |

## 2. 装一个本机推理服务

Ollama 是最省事的一个，它提供 OpenAI 兼容的 `/v1/chat/completions` 与 `/v1/models`，
正好是 OmniCrawler 期望的形状。任何同类服务（LM Studio、llama.cpp server、vLLM
的 OpenAI 兼容模式）都能替代 —— 本项目只认「OpenAI 兼容 HTTP 端点」这一个契约。

拉一个能在消费级显卡上跑的小模型。以 Qwen3-4B 的 Q4_K_M 量化为例：

```bash
ollama pull qwen3:4b          # 上游 registry 标 2.5GB，量化 Q4_K_M
ollama serve                  # 默认监听 11434
```

实测口径（2026-12-05 查 Ollama 官方 registry）：`qwen3:4b` = **2.5GB、Q4_K_M**、
上下文 256K；`qwen3:8b` = 5.2GB。体积与显存需求**以上游 registry 当前标注为准**，
本项目不镜像、不校验模型字节（见第 6 节）。

> 显存：4B 级 Q4 量化通常在 8GB 显存内即可常驻；具体占用取决于上下文长度与
> 并发数，**以你本机实测为准** —— 本项目不做也不宣称任何显存基准。

## 3. 在 OmniCrawler 里指向它

「AI 服务中心」→ 服务类型选「**Ollama 本地模型**」，然后：

| 字段 | 值 |
|---|---|
| API 地址 | `http://127.0.0.1:11434/v1` |
| 模型名称 | `qwen3:4b`（与你 `ollama pull` 的 tag 一致） |
| API Key | **留空** |

★ **地址请写 `127.0.0.1`，不要写 `localhost`。** 实测（2026-12-05）：
`extraction/ai_graph.Provider.permits_keyless_local()` 只认**字面回环 IP**
（`ipaddress.ip_address(host).is_loopback`），`localhost` 这个主机名会被判为
**非**回环 ⇒ 无 Key 的本地提取在**发起任何请求之前**就被 fail-closed 拒绝
（守卫 `tests/unit/ai/test_graph_keyless_local.py`）。而 `services/ai_providers`
那一侧对 `localhost` 与 `127.0.0.1` 一视同仁（两者都是私有目标）。**两条路径判据
不同，只有字面回环 IP 同时满足两者。**

保存时：GUI 把 provider 类型写成 `local`，`build_provider` 接受
`{"openai_compatible", "openai", "local"}` 三种类型，`local` 走与 OpenAI 兼容
端点完全相同的 HTTP 适配器（无 Key 时不发 `Authorization` 头）。

### 出口策略：内网端点要显式放行

`EgressBroker` 默认拒绝私有目标。两条路径都会放行本机端点，但**方式不同**：

* `services/ai_providers.provider_from_env()`：`is_private_target(base_url)` 为真时
  自动置 `http.allow_private_network = True`（守卫
  `tests/unit/ai/test_ai_provider_from_env.py::test_private_endpoint_allows_private_network`）。
* GUI「测试连接 / 获取模型列表」：走 `services/ai_diagnostics`，需勾选
  「**允许所选本地或内网模型地址（仍限定端点域与端口）**」——
  该开关只放行**你填的那个端点**，默认出口限制保留。

## 4. 隐私开关不会因为「本地」而自动打开

内容外发闸门与「端点在哪」**无关**。`ai.privacy.allow_page_text` /
`allow_pdf_content` / `allow_screenshots` / `allow_cookies` 未显式开启时，
`check_content_allowed()` 一律拒发（fail-closed）。本地端点同样适用 ——
「数据不出本机」是**端点选择**的结果，不是隐私开关的替代品。

## 5. 诚实的能力边界：本地小模型 ≠ 云端

**本地小模型在复杂 schema 上的准确率明显低于云端大模型。** 这不是配置问题，
是参数量的物理限制。请按下面的口径使用：

| 场景 | 建议 |
|---|---|
| 简单字段抽取（标题、价格、日期等少量扁平字段） | 本地模型够用 |
| 复杂契约（多层嵌套、枚举约束、跨字段比较、`strict_json`） | **用云端模型，或对本地结果做人工复核** |
| 需要可审计的准确率承诺 | **人工复核**，不要把本地模型的输出直接当交付 |

本项目在归档的探针里已经实测过这条边界（`docs/archive/2026-12-04-consolidation/
DEPENDENCY_DEPTH_IMPLEMENTATION.md`）：真实 Qwen3-0.6B Q8_0 CPU 跑合成发票，
「所有场景均未通过完整真值判据」。**不要把那个探针当成能力背书** ——
它记录的是「本地小模型不够」的证据。

### 让两条质量闸门真的接住它

`extract.quality_threshold` 与 `extract.review_low_confidence` 是把低置信结果
拦进人工复核的两个开关，**两者都已接线**（不是「声明了没人读」）：

* `quality_threshold`（默认 `0.8`）→ `pipeline/_extract._stage_quality` 读出并传给
  `assess_records(threshold=...)`；`review_low_confidence` 同处读取。
* 语义边界（刻意保守）：`review_low_confidence: false` **只**关掉「分数不够」这一支；
  **缺必填字段、校验错误、证据不足仍然一律进复核** —— 那些是「数据不对」，
  不是「置信度不高」，不该被一个阈值开关静默放行。

守卫：`tests/unit/quality/test_review_low_confidence_wiring.py`、
`tests/unit/services/test_local_model_quality_wiring.py`。

**给本地模型配一个更高的 `quality_threshold`**（例如 `0.9`）意味着更多记录进复核
—— 这是**预期行为**，不是缺陷：本地模型的错误率本来就更高，
复核队列变长是「如实反映」，不是「变慢了」。

## 6. 明确不做（责任边界）

| 不做 | 为什么 |
|---|---|
| **不内嵌 llama.cpp / onnxruntime 推理栈** | 一个人维护不了第二个推理栈；推理交给 Ollama 等成熟服务 |
| **不做模型量化 / 微调** | 同上：量化与微调是模型工程，不在本项目范围内 |
| **不托管、不镜像、不校验模型字节** | `services/model_download.py` 已声明：「本项目不托管、不镜像、不校验模型字节」，模型内容完整性由上游负责 |

## 7. 装模型前先核它的许可

本仓对**依赖**已有许可白名单纪律：方向 B（收紧），不含 AGPL / GPL 系
（唯一真源 `src/omnicrawler/plugins/plugin_audit.py::LICENSE_ALLOWLIST`，
口径 = 不含强互惠 copyleft 的宽松许可集）。**模型许可按同一纪律对待**：
OmniCrawler 自己不随包分发任何模型，但**你装哪个模型、合不合你的分发场景，
是你的责任** —— 装之前先看它的 LICENSE。

| 模型系列 | 许可形态（2026-12-05 查上游） | 与本仓纪律的关系 |
|---|---|---|
| **Qwen3**（含 `qwen3:4b`） | **Apache-2.0**（Ollama registry 的 `qwen3:4b` 页面 `license` 字段即 Apache License 2.0 全文） | 宽松，**在**白名单口径内 |
| **Phi**（Phi-3 / Phi-4） | 各模型卡标 **MIT** | 宽松，**在**白名单口径内 |
| **Gemma** | **自定义条款**（Gemma Terms of Use，非 OSI 许可；含分发与使用限制） | **不是**标准 SPDX 宽松许可 ⇒ 装之前**逐条读条款** |
| **Llama**（含 `llama3`） | **Meta Llama Community License**（自定义、非 OSI-open；含可接受使用政策、署名与命名规则） | 同上，**不是**标准 SPDX 宽松许可 |

★ 注意：GUI 的本地预设模型名是 `llama3`，而 Llama 是**自定义许可**。
本项目**不推荐也不背书**任何特定模型；上表只陈述许可形态，不构成合规意见。

**判据纪律**：许可以**上游 LICENSE 原文**为准，不以本文档为准 —— 上游条款会改。
本文表格是「装之前该去看哪里的索引」，不是许可真源。

## 8. 相关文档

* [配置参考](CONFIG_REFERENCE.md)：`extract.quality_threshold` / `review_low_confidence` /
  `review_policy` 的完整语义。
* [隐私政策与数据留存说明](PRIVACY.md)：本地数据清单与「无遥测」承诺。
* [安全与合规](SECURITY_AND_COMPLIANCE.md)：网络边界与出口策略。
* [成熟项目研究、融合映射与许可边界](RESEARCH_AND_FUSION.md)：依赖许可白名单的拍板记录。
