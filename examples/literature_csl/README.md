# 离线文献引文导出样例（草案）

把已保存的文献元数据转换成可供引用工具导入的 CSL-JSON，另存一份冲突报告供人复核。示例数据均为虚构。纯 Python 标准库，不抓取网页、不解析 DOI、不下载 PDF，也不改原记录。

在仓库根目录运行（第二个参数必须是**尚不存在**的目录，其父目录须已存在）：

```sh
python examples/literature_csl/export_csl.py examples/literature_csl/sample.records.jsonl csl-demo
python -B -m unittest discover -s examples/literature_csl -p test_export_csl.py -v
```

真实输入可把第一个参数换成任务导出的 `output/records.jsonl`。每行必须是含非空且唯一的字符串 `record_id` 和对象 `data` 的 JSON；不需要提供抓取凭据或数据库。这个外层结构复用主程序的 JSONL 导出，也与 `records.page` 单条记录的结构一致。内层采用 Europe PMC 文献模板的 `title`（必需）、`doi`、`authors`、`journal`、`year` 字段。其他字段不导出；不复制整条来源 URL、抓取证据或原始正文。

- `references.csl.json`：按 ID 排序。只按标准化 DOI 合并；支持裸 DOI、`doi:`、doi.org 和 dx.doi.org 前缀，不擅删可能属于 DOI 的标点。缺 DOI 时按记录 ID 保留，哪怕标题完全相同。缺年份不补猜；有期刊导为 journal article，否则导为一般 article。本例仅针对文章，不推断书籍、章节或学位论文。
- `conflicts.json`：把每条引文映射回全部输入记录 ID。同一 DOI 的每个字段取记录 ID 按字典序最小的非空值；不同值全部列出并标明选用哪条。**这是为保证可复现而设的优先顺序，不是对来源可信度的评定。** 请先复核再导入。夹具的 4 条记录生成 3 条引文，标题、年份各有一处冲突。
- 作者若为结构化列表，保留作者顺序与 Unicode 姓名；未拆分的作者字符串作为一个 `literal` 原样保留，不把逗号误判为人名边界。这种字符串在引用工具中无法按个人精确排序，如需此功能，请输入结构化名字。
- 非法 JSON、必填字段缺失、重复记录 ID、格式不支持的 DOI/年份等会在输出前报错。样例在内存中归组，适合小批量，不是超大库的流式导出器。

这是**独立可评审样例**，不是已签名或已上架的插件。没有注册宿主 `exporter.export`、声明权限或执行市场安装。将来若接入宿主，需要分页读完整个当前运行、通过受控宿主接口输出文件，并分别验证安装和导入；此样例只验证本地文件转换，不声称已在 Zotero 等工具里联调。
