# SEC Company Concept 离线时序样例

从一份已保存的公开 SEC Company Concept JSON，整理**一家公司、一个分类标准下的一个概念、一个单位**的申报历史。内置夹具全部为合成数据。脚本和 OmniCrawler 任务都从本地文件读入，不发出网络请求，也不提供投资建议。

## 运行

在仓库根目录、已安装 OmniCrawler 的 Python 环境中运行。生成的 `observations.json` 不会覆盖同名文件；再次运行请用新的演示目录。

```powershell
$demo = Join-Path ([IO.Path]::GetTempPath()) ("omni-sec-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $demo | Out-Null
Copy-Item examples/sec_company_concept/task.yaml $demo
python examples/sec_company_concept/normalize.py examples/sec_company_concept/sample.json (Join-Path $demo observations.json) --cik 0000000123 --taxonomy us-gaap --tag RevenueFromContractWithCustomerExcludingAssessedTax --unit USD
omnicrawler validate -c (Join-Path $demo task.yaml)
omnicrawler run -c (Join-Path $demo task.yaml)
```

`task.yaml` 是原生任务配置：`source.kind: file` 只读配置旁边的 `observations.json`，JSON 提取器逐条导入 `observations`。结果在演示目录的 `work/output/records.jsonl` 和 `work/output/records.csv`。可以换成本地保存的 Company Concept 文件，并传入对应的 `--cik`、`--taxonomy`、`--tag`、`--unit`。没有请求单位或公司／概念不匹配时停止，不混用其他单位。

## 字段和比较口径

- 每条记录保留 CIK、分类标准、概念、单位、报告期起止、申报日期、表单和 accession。按精确的 `start + end` 分组，年报和同日结束的季度不混在一起；时点事实的 `start` 为 `null`。
- `original_value` 指**输入中**最早申报日的值，不保证是历史上首次申报。最早日含缺失时，不用后来值代填。每条记录保留 `reported_value`；缺字段和空值为 JSON `null`，真实的零保留。已知金额使用无精度损失的十进制字符串，计算时可转为 `Decimal`；CSV 中空单元格表示缺失。
- 数值与同报告期上一个有已知值的申报日不同，才写入 `restatement_candidate_value`。它是**待核查的变动**，不代表公司确认重述，也不能据此判断变动原因；复核请根据表单和 accession 查原申报。同日同值观测都保留；若同一报告期同日有不同已知值则停止，避免用 accession 猜测日内先后。
- 夹具的 5 条 USD 观测中，2023 年度原值为 `100.50`，后续变动候选为 `98.25`；再报同值不重复标记，季度零值和另一年度的缺失分别保留。EUR 不导入。

仅验证离线处理和原生导入；这不是市场插件，也没有联机验收。

```sh
python -B -m pytest -q examples/sec_company_concept/test_normalize.py
```

分享注意：原生 CSV/JSONL 的来源字段用于本地追溯，会包含输入文件的绝对路径。不要直接对外转交含该字段的原生导出。用项目的命名视图或显式字段制作数据交付包，可只保留所选指标与申报字段，排除来源路径和原始证据。
