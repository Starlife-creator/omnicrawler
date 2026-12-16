# SDK 使用指南

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行（历史状态见归档；功能验证以验收账本为准）

`omnicrawler.sdk` 包提供公共编程接口，可用于自动化采集任务。

## 快速入门

```python
from omnicrawler import sdk

# 1. 校验并编译执行计划
report = sdk.validate(config_path)
if not report["ok"]:
    raise ValueError(report["errors"])
plan = sdk.compile(config_path)
print(plan)

# 2. 运行采集任务
result = sdk.run(config_path)
print(f"采集完成: {result['status']}, 记录数: {result.get('records', 0)}")
```

## 查询运行状态与数据统计

```python
from omnicrawler import sdk

status = sdk.query(config_path)
run = status["run"]
if run.get("status") == "not_started":
    print("任务尚未运行")
else:
    print(f"最新运行: {run['latest_run']}")
    print(f"统计: {run['totals']}")
```

## 从 TaskSpec 直接构建

```python
from omnicrawler.sdk import TaskSpec, TaskIR
from omnicrawler.pipeline_ops.plan_compiler import compile_task_plan

# 根据结构化输入创建 TaskSpec
spec = TaskSpec.from_mapping({"name": "示例任务", "seeds": ["https://example.org/"]})

# 编译为 TaskIR（中间表示）
ir = TaskIR.from_task_spec(spec)
print(f"数据入口: {ir.source['seeds']}")

# 编译为可执行计划
plan = compile_task_plan(ir)
print(f"资源估计: {plan.estimates}")
```

编辑已有配置时，可用 `ir = TaskIR.from_config(raw_config)`，再从 `ir.fields` 删除字段或替换整条抽取规则。编译后的 `plan.config["extract"]["fields"]` 以编辑结果为准，不会从原配置补回已删的列或旧选择器。`merge_fragment(...)` 仍是增量合并；如果显式调用 `ir.to_config(base=...)`，另行传入的基底字段仍会参与合并。

分页请编辑 `ir.pagination`。替换该字典时不会合并旧分页参数；调用 `ir.pagination.clear()` 会清掉原配置的分页，不再请求后续页。如果明确通过 `ir.to_config(base=...)` 提供了新的基底分页，清除原配置后仍可继承该基底。

## 插件协议扩展

新插件使用契约 2，不继承或导入宿主内部类型。入口、元数据和返回值保持为静态可审查的
纯 Python/JSON 数据：

```python
PLUGIN_METADATA = {
    "name": "my-source",
    "version": "1.0.0",
    "api_version": 1,
    "description": "生成公开数据源的抓取请求",
    "plugin_types": ("source",),
    "permissions": (),
    "domains": (),
    "input_files": (),
    "dependencies": [],
    "license": "MIT",
    "execution_mode": "subprocess",
    "min_core_version": "0.11.2",
    "source_url": "https://example.org/api-docs",
}

def handle(operation, payload):
    if operation == "source.seed":
        return {"requests": [{"url": "https://example.org/items", "method": "GET"}]}
    return {"error": "unsupported_operation", "operation": operation}
```

插件需要读取记录、访问网络、使用临时文件、用户资源或宿主媒体表面时，只能通过
`omnicrawler_sdk.call(...)` 请求 `PLUGIN_METADATA` 已声明的能力。契约 2 已接入全部正式数据类型，
以及 `resource_provider` 和宿主渲染的声明式 `view`；原生 `ui` 仍只属于本地高信任契约 1。
视觉类契约 2 插件使用 `surface.background` v2 请求语义底层背景：插件提交不透明资源句柄和有界
显示偏好，宿主负责层级、输入穿透、透明主题、最小化暂停与清理。插件不能获得 QWidget、真实
资源路径或任意 z-index。未安装插件时，用户仍可通过“设置 → 工作台背景”使用同一宿主能力。
完整约束见 `PLUGIN_CONTRACT.md`。

## SDK 公共 API

| 函数 | 稳定性 | 说明 |
|---|---|---|
| `validate(path)` | stable | 返回 `ok`、`errors`、`warnings` 和 `plan_hash` |
| `compile(path, capabilities=None)` | stable | 返回计划映射，含 `ir`、`estimates`、`conflicts` 和 `plan_hash` |
| `run(path, resume=False)` | preview | 运行或恢复采集 |
| `query(path)` | preview | 查询运行状态与统计 |
| `replay_repair(path, *, evidence_path, preview_path, candidate_id)` | preview | 用原标注只读复跑指定的 AI 修复候选 |

`compile` 不会启动任务或检测组件是否已安装。默认 `capabilities=None` 不比对目标环境的能力；传入列表才比对，`[]` 表示没有可用能力。缺少必需能力时会返回计划并在 `conflicts` 中列出原因，而不是抛异常。配置文件本身读不出或不合法则另行报错。

```python
from omnicrawler import sdk

# 假设目标环境没有额外能力；实际使用时传入已有能力，例如 ["browser"]。
plan = sdk.compile(config_path, capabilities=[])
if plan["conflicts"]:
    print("计划不能运行：", "；".join(plan["conflicts"]))
else:
    print("计划未发现冲突：", plan["plan_hash"])
```

## 只读复跑提取规则

使用[规则修复预览](REPAIR_WORKFLOW.md)中的原任务、原标注证据和预览文件。
从该预览中选定一条规则，把它的 `candidate_id` 明确传入，不默认选第一条。

```python
from omnicrawler import sdk

replay = sdk.replay_repair(
    config_path, evidence_path=evidence_path, preview_path=preview_path, candidate_id=candidate_id,
)
print(replay["status"], replay["comparison"]["improves_safely"])
```

与 `repair replay` 一样，复跑不调用模型，不审批或应用规则。`replayed` 只表示结果可复现；
即使复跑成功，历史样本退化时 `improves_safely` 仍为 `False`。
任务、标注、规则或比较结果与原预览不一致，或候选编号不唯一时，会抛出 `ValueError`。

## 数据契约

```python
from omnicrawler.sdk.data import DatasetReader
from itertools import islice

reader = DatasetReader(workspace)
records = islice(reader.records(), 50)
for rec in records:
    print(rec)

# 查询附件清单
attachments = (artifact for artifact in reader.iter_artifacts() if artifact.kind == "attachment")
for att in attachments:
    print(f"  附件: {att.path} ({att.size_bytes} bytes)")
```

`records()` 读取最近一次已完成导出的记录：以 `output/summary.json` 的 `files` 为准，本次同时交付 JSONL 和 CSV 时优先 JSONL。切换为只导出 CSV 后，即使目录还留着上次的 JSONL，也只读本次 CSV。JSONL 保留嵌套的 `data`；CSV 返回展平的字符串列。

两种格式都未交付时返回空迭代器，不代表其他格式里没有记录。没有摘要的旧目录仍按文件名识别；摘要损坏或已声明的记录文件全都缺失则报错，不拿旧文件顶替。请等导出结束再读，读取过程不是并发导出的快照。

`iter_artifacts()` 列出工作区里现有的文件，而不是某次运行的交付清单。它按附件（`artifacts/`）、证据（`raw/`）、输出（`output/`）依次扫描，每类按路径排序。只取前几个附件时，不必先扫描证据和输出目录。文件在轮到它前消失或变成目录会被跳过，其余文件照常返回。这不是文件系统快照；需要一次取得元组时仍可用 `artifacts()`。

## 按运行回执核验本机交付（预览）

`reader.verified_preview(run_id, fmt="jsonl", limit=20)` 只读预览明确指定的本机运行；
命令行等价入口为 `omnicrawler delivery read-verified --workspace WORKSPACE --run-id RUN_ID`。
默认优先 JSONL，可用 `--format csv` 选择已交付 CSV，CSV 值仍是字符串。
返回记录总数、预览记录、格式、匹配的产物数，以及产物来自滚动目录还是使用了上一次替换留下的回滚材料。
记录数为 0 且凭据完整时返回空预览，而不是改读旧成品。

只支持产物位置仍是原工作区绝对路径、已成功结束的单一内置默认交付，且终态及数据库回执必须互相吻合。
状态库以只读查询打开（SQLite WAL 可能使用共享内存读锁），不改业务数据或回执。
该命令行预览也不初始化运行时缓存或应用文件日志。
按同一运行回执核实全部产物大小与 SHA-256，再读已核过的记录字节，不读取可变摘要来推断运行归属。
如果滚动目录正在更新，也可从一个现存回滚目录补读缺失的同一回执字节；未集齐整份则明确拒绝，
不会猜测代次、读取未确认成品、启动恢复或把齐套记录写回原处。
不校验发布者、原始来源或附件内容，不适于迁移路径、未确认的手动导出或超过本地预览范围的交付。
预览最多 100 行；记录文件上限 8 MiB，核验产物的合计上限 64 MiB。
不改变 `records()`、`artifacts()` 或 GUI 的普通滚动读取行为。

## 稳定性保证

- **stable**：按语义化版本维护，删除前至少一个小版本弃用期
- **preview**：可在小版本演进但会给出迁移说明
- 未在 `__all__` 中导出的名称不构成兼容承诺

## 版本口径：SDK 契约版本与应用版本

`sdk-public-api.json` 登记两个相互独立的版本字段，不要混用：

- `sdk_version`：**SDK 契约版本**，对应 `omnicrawler.sdk.SDK_VERSION`，表达对外接口的稳定度档位（如 `1.0-preview`）；契约演进时才变更。
- `application_version`：**应用发布版本**，与 `src/omnicrawler/_version.py` 的 `__version__`（及 `pyproject.toml` 的 `version`）同源；应用每次发版随之更新。

`tools/gates/check_sdk_api.py` 同时校验两个字段：契约版本对照 `SDK_VERSION`，应用版本对照版本叶子模块；任一漂移即判红。SDK 消费者按 `sdk_version` 判断接口兼容，按 `application_version` 识别发行包版本。

详见 `docs/PLUGIN_CONTRACT.md` 和 `docs/SECURITY_AND_COMPLIANCE.md`。
