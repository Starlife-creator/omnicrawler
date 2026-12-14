# 已知公告只补一份更正

[collect_missing_notice.py](collect_missing_notice.py) 是一个独立的本地示例。它回答“我已经确认的这两件，是否只缺第二份原件？”，**不检查站点是否出现了更新的公告**。它不扫描站点，不从公告内容拼接请求地址，不证明发布方身份，不发布、合并或替换交付文件。

只用本人有权采集的资料。选择一个本机私有目录，在核验和采集时不要让其他程序改动该目录。原件需要由普通匿名无自定义请求头的 GET 页面任务取得：一次成功运行、一个 200 响应、请求和最终地址相同，且保留 XML 原始归档、运行摘要及 fetch 检查点。须关闭写入端；不要通过手工改库、复制单个 XML 或重新计算原件摘要来代替上次回执。

## 准备

在两个工作区的公共上级目录保存一份 UTF-8 的 `fixed.json`。明确指定项目、两件公告各自的 IDWEB、版本与完整来源。清单只接受同一类法国 DILA BOAMP 历史或日档地址。以下为结构示意，尖括号是必须替换的占位符：

```json
{
  "version": 1,
  "procedure": "<小写项目 UUID>",
  "notices": [
    {
      "idweb": "<原公告 IDWEB>",
      "source": "<经批准的原公告 HTTPS XML 地址>",
      "revision": "<小写公告 UUID-两位版本>",
      "receipt": {
        "workspace": "prior/work",
        "run_id": "<此前成功运行的 32 位小写十六进制编号>",
        "sha256": "<原始 XML 的既有 64 位小写十六进制摘要>"
      }
    },
    {
      "idweb": "<后件 IDWEB>",
      "source": "<经批准的后件 HTTPS XML 地址>",
      "revision": "<小写公告 UUID-两位版本>"
    }
  ]
}
```

路径相对清单目录，最多六级，目录名限字母、数字、下划线和短横线。若后件已取得，**也必须为它写入对应的 receipt**。本示例不查找未声明的目录；只有明确知道后件未采过时，才省略它的 receipt。缺损、冲突或无法回读的旧回执会阻止补采，不按缺件自动重试。

## 执行

使用已安装项目依赖的 Python。先逐项确认清单和原始回执；将批准的清单字节 SHA-256 单独保存。摘要只绑定这次输入，不证明其可信或最新。在项目根目录：

```text
python examples/announcement_changes/collect_missing_notice.py <清单路径> --manifest-sha256 <已核对的小写摘要>
```

- 默认只读。仅后件无回执时返回 `would_collect_one` 和所选 IDWEB。两件均核实后返回 `complete_for_manifest`，即使指定采集也不启动运行时，主请求、robots 和总请求均为零。
- 确认只缺后件、已获来源授权并遵守站点政策后，才在同一命令末尾追加 `--collect-one`。这会在清单旁新建 `notice-<后件IDWEB>`，通过 ApplicationService 最多提交一件，不跟随跳转、不重试，不降低 robots、域、DNS 或 TLS 校验。已有同名目录（包括中断残留）则拒绝，不覆盖、重抓或删除。
- 仅当新原件及原件回读匹配，才返回 `collected_one`。请求数按新工作区出网授权与相应响应逐条对照，主请求含跳转（本例禁止跳转），robots 单列。未核实返回非零退出码；请求数未知不等于零，要检查留存工作区。
- 核实 `new_receipt` 后，作为第二件的 `receipt` 保存到**另一份**清单中，重新核对新摘要。再次核验应得到 `complete_for_manifest`。可将 `review_input` 对象单独存成同目录新文件，交给 [delivery tender-review](../../docs/DATA_DELIVERY.md)；这一步另行校验跨标关系、投标截止及人工确认。

离线回归：`python -m pytest -q tests/integration/test_tender_collect_missing.py`。使用进程内合成解析与传输应答、真实服务和文件回读，禁止真实连接。这不是对公网来源重新抓取的证据。
