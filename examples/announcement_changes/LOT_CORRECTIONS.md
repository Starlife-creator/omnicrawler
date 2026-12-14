# 采购更正示例：只补采截止时间变化的标段

在主仓根目录运行 [lot_corrections.py](lot_corrections.py)。脚本启动仅绑定 `127.0.0.1` 的临时 HTTP 服务，生成一份合成原公告和一份更正公告。输出目录必须是新目录。需要已安装项目依赖的 Python 环境。

Windows PowerShell

```powershell
$env:PYTHONPATH = (Resolve-Path .\src).Path
$result = Join-Path $env:TEMP ('omni-lots-' + [guid]::NewGuid())
& .\.venv\Scripts\python.exe .\examples\announcement_changes\lot_corrections.py $result
Get-Content -Encoding utf8 (Join-Path $result report.json)
```

Linux 或 macOS

```bash
result="$(mktemp -d)/lots"
PYTHONPATH=src .venv/bin/python examples/announcement_changes/lot_corrections.py "$result"
cat "$result/report.json"
```

## 核对结果

| 阶段 | 应有结果 | 证据 |
| --- | --- | --- |
| 首次采集 | 取索引一次，取三个独立标段各一次 | `initial.jsonl`、`baseline.jsonl`、对应 CSV |
| 发现更正 | 索引顺序变化，按项目和标段找出唯一改变截止时间的记录，并检查前件编号 | `comparison.json` |
| 取消 | 尚未发出详情请求，待处理 1 条，原 JSONL 和 CSV 摘要保持不变 | `report.json` 中的 `cancellation`、`requests.json` |
| 恢复 | 从同一队列只取选中标段的材料 | `resumed.jsonl` 和 `resumed.csv` |
| 交付 | 复核两份 JSONL 摘要，导出包含三个标段的快照，回读字段、版本与材料摘要 | `preview.json`、`snapshot.json`、`report.json` |
| 再次查询 | 再取索引一次，无新增变更，无详情请求，完整快照摘要不变 | `repeat-comparison.json`、`requests.json` |

示例使用 `ApplicationService`、`compare_runs`、`RunControl` 和修订快照导出服务。补采路径由已确认变更的业务键和新公告编号计算。脚本要求三条标段、明确前驱、仅一条截止时间变化；出现其他变化或未确认状态会停止。修改示例数据时，可将更正移到任意一个标段重新验证。也可以在 Python 中调用 `run(新目录, 原公告行列表, 更正行列表)`，输入行结构见 `example()`，仅用允许本机公开读取的非敏感样本。

## 范围

索引和详情接口由示例模拟。测试配置仅允许本机临时端口、禁止重定向并检查 robots。示例中的内网访问选项只供本机回环测试，不要复制到公网任务。索引须提供可比的截止时间，业务范围仅覆盖该字段。示例固定了演示用的确认条件；正式处理时须核对材料、选择范围、日期和来源。快照的凭据指向本次采集交付的 JSONL，不能替代对公告原件或发布方的真实性验证。
