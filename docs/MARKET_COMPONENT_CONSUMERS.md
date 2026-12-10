# 24 个历史“未参与管线”组件：现在谁在用，证据到哪一步？

> 适用版本：1.3.2 + 当前源码 · 配置协议：v5 · 维护状态：现行

**结论（2026-12-09，源码 1.3.1）：**“一次对照没有观察到”不是“产品没有这个功能”，更不是“24 个组件都应在每次任务中执行”。按**当前正式市场包是否经宿主消费而影响业务产物**这一口径，本清单有 1 项已证实（显式正文预设）；10 项有独立库级业务用例但未证实接入主任务；12 项只有声明、同类能力或另外的普通库路径，尚未证实正式包被主任务消费；1 项（RapidOCR）须区分独立像素识别与工作台运行时协议。**不将这些数字当作本次执行了 24 个组件，或认为余下 23 个都坏了。**

范围为原对照点名的 24 个 ID，不是全部 36 个组件。原对照另列的 Paddle 不占这 24 行。主仓接口以 `36010764` 附近 1.3.1 源码及本轮新增 `recipes/article-markdown` 为依据；市场以 `a07aa13c` 活动目录为准，包含 38 个插件、40 个模板和 36 个组件。后续版本可按文末步骤刷新。这里只记录与分级，不改签名、目录或安装策略。

## 判据和证据

- **A · 主流程产物已证实**：明确选用该市场组件，消费真实输入，其结果可由记录/文件回读，并能核对组件身份、输入和运行。**B · 仅库级用例**：市场 [`tools/component_examples.py`](https://github.com/Starlife-creator/OmniCrawler-market/blob/a07aa13cb4d1758f779e3c2458ec50a85ae5dacd/tools/component_examples.py) 登记了 ID 对应的具体验证函数；除非另外实跑说明，表中函数名是可复核的样本源，不是本轮新取得的运行回执。
- **C · 主流程消费未证实**：查了签名目录、正式版本插件、宿主 worker 和实际调用点，没有看到该市场包到产物的可核验链路；不排除私有插件、用户自配环境或未来版本。**O · OCR 分层**：引擎注册、wheel import、像素识别、工作台逐页识别各自结论不同。
- [通用组件 worker](../src/omnicrawler/services/component_worker.py) 的普通入口导入模块，返回模块、版本、payload 键等。它不自动将 wheel 注入宿主或任意插件解释器。`provides`、能力槽匹配、安装回执、相同 Python 库名都不足以证明消费。[正文操作](../src/omnicrawler/services/article_operation.py) 有专门的封闭数据契约，是有据的例外。
- 下表版本为 **宿主内置 recipe 版本 / 活动市场 recipe 版本**（相同时只写一个）。本组 19/24 的 `recipe_digest` 相同；其余 5 项分别列双版本。这不等于安装状态；主仓快照不同也不意味着应手改签名目录。

## 逐项（严格按历史 ID）

| # | 组件（版本） | 能力 / 证据分级 | 现有消费者、避免误判的细节与有价值的下一步 |
|---:|---|---|---|
| 1 | `extract-article` 1.0.1 | `extract.article` · **A** | [正文提取器](../src/omnicrawler/extraction/article_component.py) → [验配方、安装回执和原始 wheel](../src/omnicrawler/services/article_component.py) → `extract.article/v1`。显式选 [正文 + Markdown 预设](../src/omnicrawler/templates/recipes/article_markdown.yaml) 时，合成中英文文章产生 1 条正文、0 错误；SQLite 与 JSONL 的正文相同，剔除导航/侧栏/页脚，原始输入摘要可核。Markdown 另有自己的生成器和回执，不能替正文组件报成功。 |
| 2 | `convert-markdown` 1.0.1 | `convert.markdown` · **B** | `html_markdown` 样本覆盖标题、强调、链接。它与下一项的底层库都是 markdownify，但能力名、包身份不同；宿主页面交付用[归档页转换器](../src/omnicrawler/extraction/page_markdown.py)。若开放该组件，应显式选后端并对照链接与脱敏，不第二次转换同一页。 |
| 3 | `markdownify` 1.0.1 | `convert.html-to-markdown` · **B** | 同一 `html_markdown` 库级样本；不能把预设实际交付的 Markdown 算作这个包的调用。先比较清单、表格和相对链接输出；与上一项只选一条路径。 |
| 4 | `pypdf` 1.0.1 | `extract.pdf-text` · **B** | `pdf_metadata` 用例是有页数/元数据的 PDF。当前[论文下载器 0.9.2](https://github.com/Starlife-creator/OmniCrawler-market/blob/a07aa13cb4d1758f779e3c2458ec50a85ae5dacd/plugins/academic-paper-downloader/versions/0.9.2/plugin.yaml) 则声明普通 Python 依赖 `pypdf>=6.18.0,<6.19`，工作台也直接导入库；安装市场包不等于满足插件解释器版本。区分数字页文本与扫描图像，不给纯数字页强开 OCR。 |
| 5 | `babel` 1.0.0 | `convert.locale` · **C** | 尚无市场包业务调用证据。金额/日期展示可在明确 locale 时受益；验收须保留原文与小数精度，不据 `$` 猜国家。 |
| 6 | `bleach` 1.0.0 | `sanitize.html` · **C** | 尚无此包消费证明，HTML 安全处理也不等于分享脱敏。若接，放在显式 HTML 交付边界，比较允许的格式和已有隐私策略，不替换正文提取。 |
| 7 | `chardet` 1.0.1 | `text.detect-encoding` · **C** | [宿主编码处理](../src/omnicrawler/core/encoding.py)与工作台兼容层已有普通库路径，不证明装配了目录里的 wheel。必要时做歧义字节的显式诊断，不覆盖已声明编码。 |
| 8 | `dedup-simhash` 2.0.0 / 2.0.1 | `dedupe.minhash` · **B** | `minhash` 样本，实际模块是 datasketch；不要按历史 ID 宣称运行 SimHash。可输出近似候选供 review，记录阈值，不将近似结果默认为同一主键。 |
| 9 | `email-validator` 1.0.0 | `parse.email` · **C** | 适合显式 email 字段质量校验，正常/无效/缺失分开。不为验证格式而发网络请求，不把格式校验与脱敏混在一起。 |
| 10 | `export-docx` 1.0.0 / 1.0.1 | `doc.docx` · **C** | 正式工作台 Office 读写模块普通导入 `docx`，并非目录 wheel 运行回执。只有在明确选择额外 Word 交付时才考虑接线，以段落/表格回读为准。 |
| 11 | `export-xlsx-stream` 1.0.1 | `doc.xlsx` · **B** | `xlsx_roundtrip` 样本是 xlsxwriter；宿主[表格 I/O](../src/omnicrawler/services/table_io/_excel.py) 有 openpyxl 路径。收到一个 XLSX 不证明调用了市场包。只在大表流式交付需要时对照编号、空值、金额和内存。 |
| 12 | `extract-table` 1.0.1 | `extract.table` · **B** | `table_dom` 覆盖原始 DOM 行，不等于展开跨行/列后的业务表。宿主 [HTML 工具](../src/omnicrawler/extraction/html_tools.py) 亦可普通导入 BS4；用跨行列样本比较，不重复解析全部页面。 |
| 13 | `filetype` 1.0.0 | `detect.filetype` · **C** | 适合作为附件内容类型提示，不凭声明替下载安全或授权校验。若接，应区分文件名后缀、响应类型和探测结果；保留未知。 |
| 14 | `fix-text-encoding` 1.0.1 | `text.fix-encoding` · **B** | `text_encoding` 是 ftfy 样本，不是抓取器的字节解码步骤。可选修复需保留原字串及实际变更，不默认覆盖或静默替换。 |
| 15 | `format-table` 1.0.0 | `convert.table` · **C** | 可用于展示已结构化的行列，不应重写原记录。若接用含换行与空格子的样本对比展示，同时核原表不变。 |
| 16 | `isodate` 1.0.1 | `parse.isodate` · **B** | `calendar_durations` 区分日历时长；可给显式 ISO 时间/时长字段使用，不猜月份折合秒数或不明时区。 |
| 17 | `jsonpath-ng` 1.0.0 | `extract.jsonpath` · **C** | [现有 JSONPath 路径语义](../src/omnicrawler/core/jsonpath.py)不等于调用市场 jsonpath-ng。新增方言必须显式区分，并测空列表、null、缺字段；不静默替换旧模板。 |
| 18 | `markdown` 1.0.0 | `convert.markdown-html` · **C** | 方向是 Markdown → HTML，与 #2/#3 及正文预设的最终交付相反。只有 HTML 展示/导出任务才适用，不加入 HTML → Markdown 的往返链。 |
| 19 | `parse-datetime` 1.0.1 / 1.0.2 | `parse.datetime` · **B** | `natural_dates` 使用给定基准日期；“昨天”、不完整年月、歧义日期须在时间、时区或语种规则确定后才可规范化。不能将宿主日期处理算作 dateparser 市场包已执行。 |
| 20 | `parse-feed` 1.0.1 | `parse.feed` · **B** | `parse_feed` 使用 RSS/Atom 字节。解析与生成 Feed 是不同方向；消费验收应从实际输入格式到条目标识、日期、记录数，不能用导出一个 Feed 代替。 |
| 21 | `phonenumbers` 1.0.1 | `parse.phone` · **C** | 只宜用于明确的电话字段。无国家/地区上下文不捏造区号；保留源值，分享脱敏仍独立生效。 |
| 22 | `rapidfuzz` 1.0.0 / 1.0.1 | `dedupe.fuzzy` · **C** | 字符串相似度并非实体相同；现有相似度/去重功能不构成该包的执行证据。先作为可解释的候选排序，不能仅凭分数自动合并。 |
| 23 | `xmltodict` 1.0.0 | `parse.xml` · **C** | 市场已有 XML → 记录插件，不等于采用该 wheel。若确有缺口，先用带命名空间、同名属性、重复/单个子节点的样本比较，不重复实现整条插件。 |
| 24 | `ocr-rapidocr` 1.0.3 / 1.0.4 | `ocr.rapidocr` · **O** | 当前市场是独立 wheel-pack。市场[离线像素验收](https://github.com/Starlife-creator/OmniCrawler-market/blob/a07aa13cb4d1758f779e3c2458ec50a85ae5dacd/validation/components/README.md)、选 OCR 引擎、工作台交付可回读文字是三种证据；历史 1.0.3 识出 OMNI42 不能外推到 1.0.4 或工作台已消费。新实跑应固定配方、扫描页和引擎，核对逐页输出。 |

## OCR、工作台与版本间隙

工作台 `document-workbench@1.0.2` 的 [`create_backend`](https://github.com/Starlife-creator/OmniCrawler-market/blob/a07aa13cb4d1758f779e3c2458ec50a85ae5dacd/plugins/document-workbench/versions/1.0.2/omnicrawler_docs/pdfx/ocr.py) 在显式配置 `ocr.component` 时确实选择组件后端；宿主的 [OCR 调用](../src/omnicrawler/services/component_ocr_execution.py) 与[运行时选择/租约](../src/omnicrawler/services/component_runtime.py)另行核验受信原生入口、引擎、输入 PNG 与结果。仅有 wheel-pack 或语言数据回执不能代替这个入口。`ocr-paddle`（**24 项外**）在两份目录均为 1.0.1、提供 `ocr.paddle`；可选后端/能力声明不说明该 wheel 此次被执行。数字页本有文本时没增益不是坏包；空模型缓存不能报识别已完成，也不能借自动下载模型伪造离线通过。

## 怎样更新这份表

1. 在两个现有仓库分别记录 HEAD。按宿主 `market/catalog.json` 与市场 `catalog.json` 的活动条目比较 `id/version/recipe_digest/provides`；只从目录指向的版本化插件文件判断依赖，不能拿插件目录根的草案当线上版本。
2. 新增 A 级前，留下“真实入口与配置 → 当前正式包和输入摘要 → 业务结果 → SQLite/文件/回执回读”，另测不选择、缺包/模型、空或无效结果。普通 Python 依赖、独立开库样本和手工直调各自单列。
3. 可复查 [正文预设端到端](../tests/integration/template/test_article_markdown_preset.py)、[原有正文消费者](../tests/integration/test_market_article_consumer.py)、[独立 Markdown 交付](../tests/integration/test_automatic_page_markdown.py)及 [OCR 运行时协议](../tests/unit/services/test_component_ocr_execution.py)。正式正文正例需提供与当前平台配方匹配的 `OMNI_TEST_ARTICLE_WHEEL_CACHE`；缺缓存时该用例明确跳过，不算复验成功。
4. 下一批优先针对存在实际交付缺口的显式入口；其余 B/C 按用户场景逐项评估，不设“全部自动绑定”指标。相同结果的两个实现必须有能辨别来源的证据，不能把同一份产物重复算给两个组件。
