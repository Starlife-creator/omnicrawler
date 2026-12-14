# 限定预算下优先覆盖已知成员

[run_seed_order.py](run_seed_order.py) 是新工作区示例，不改变普通任务、调度器或续跑。适合已有同一快照种子→成员清单、每页提交成本均为 1、且必须照顾小组的任务。它先按声明选页，再调用普通 run；成员来自最终交付回读，不把声明数当结果，不推断站点覆盖率。并发时请求完成和到达顺序不受保证。

## 输入和授权

在本机私有目录准备 `job.yaml` 与 `roster.json`，执行期间不要让其他程序改动它们或新目录。以下仅为保留示例域名下的合成说明，不向该地址发请求。真实执行前只能换成逐项获准的公开 HTTPS 页面；成员、权重、分组、最低数和当时允许的范围由操作者确认，不从 URL 猜测。下例 user_agent 字段必须使用本机 `python -c "from omnicrawler.core.utils import user_agent; print(user_agent(profile='polite_bot'))"` 的实际输出。

```yaml
project: {root: ".", workspace: work, name: SeedReview}
source: {kind: crawl, seeds: ["https://example.org/a", "https://example.org/b", "https://example.org/c"]}
crawl: {strategy: priority, max_depth: 0, max_requests: 2, max_pages: 2}
http: {user_agent: "<替换为实际输出>", retries: 0, max_redirects: 0, auto_browser_fallback: false}
egress: {allowed_domains: [example.org], allowed_schemes: [https], allowed_ports: [443], maximum_requests: 3}
plugins: {paths: [], enabled_market_plugins: []}
incremental: {skip_unchanged: false}
outputs: {jsonl: true, csv: true, xlsx: false}
extract:
  mode: html
  item_selector: article
  fields: {sku: {selector: ".sku", required: true}}
  deduplicate_by: [sku]
```

```json
{
  "version": 1, "snapshot": "sample-A", "field": "sku", "units": "coordinator_submission",
  "weights": {"1": 1, "2": 1, "3": 1},
  "roster": {"main": ["1", "2"], "small": ["3"]},
  "floors": {"main": 1, "small": 1},
  "candidates": [
    {"seed": "https://example.org/a", "members": ["1", "2"], "cost": 1},
    {"seed": "https://example.org/b", "members": ["1", "2"], "cost": 1},
    {"seed": "https://example.org/c", "members": ["3"], "cost": 1}
  ]
}
```

只用一个已许可域、匿名 GET、无发现的静态等分种子，不将 robots.txt 列为业务种子。原任务须明确项目根、工作区、输出、UA 及出口上限；这是本示例额外要求，现有纯离线预估命令不读取这些扩展设置。页数和主调度提交数均设为 K，不能超过种子数。出口总数单独限制为 K+1（包括 robots），不放宽域名、DNS、TLS、robots 或其他策略。

2–96 个种子，每页 1–64 名，全集最多 1024 名，由 1–8 个非重叠小组完整划分，每组声明正数下限。先满足所有组下限，再按去重权重考虑增益。小题最多枚举 4096 种选择；大题只支持集合互不相交、每页只含一组且成员权重均为 1 的特例。其余情形、无解或输入不完整均在运行前拒绝，不退回默认选择。保证小组下限有时会降低总数。

## 运行

在安装项目依赖及源码的环境中，从仓库根目录执行。先只读，不创建目录，不启动运行时：

```text
python examples/seed_coverage/run_seed_order.py <任务> <清单> <同级新目录名>
```

核对任务与清单摘要、许可来源、出口及费用限制、原序和拟选组数。仅在全部确认后，用相同参数加 `--confirm <confirm_sha256>`。确认绑定原任务和清单字节、本机位置、派生任务与有效选项；不能沿用其他目录的确认。目录名只用 1 到 48 个英文字母、数字、下划线或短横线，不能用设备保留名或原工作区名。

- 所有种子均保留，按原任务从 1 起编号。选中的 K 个按原相对顺序排到前面，其他种子按原顺序留在后面。任务以相同指纹和优先级入队，调度与出网走原服务。失败不追加配额、也不另取后备页。
- 新目录内 `plan.json` 是事前方案，`task.json` 是本次普通运行配置，`work` 保存实际文件。示例不接受旧目录、重试、续跑或预算覆盖。中断保留现场；不要用普通续跑命令把未选种子当作这次预算的一部分。需要新一轮时先复核已产生的成本并选择新目录。
- `receipt.json` 的 observed 来自本次成功来源、SQLite、JSONL 及 CSV 的一致回读。只计清单内已交付的不同成员，清单外另计。主提交、出网授权和已记录响应是不同口径；响应日志可能不含 HTTP 错误。实际低于下限返回 below_floor；部分完成、异常、取消或无法复核均返回非零，未核实不表示零覆盖。没有回执时检查保留下来的运行目录，不要自动补发。
- 离线回归：`python -m pytest -q tests/integration/test_seed_order_run.py`。测试用受控内存应答和正式执行链，不做公网采集。
