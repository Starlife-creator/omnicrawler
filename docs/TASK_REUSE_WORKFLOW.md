# 公开任务的参数化复用

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行

复用现有草案、配置历史、TemplateCatalog 和 CLI，不增加任务协议。捕获支持内置 HTTP HTML、JSON/API分页、浏览器动作、已有会话引用、附件下载和PDF处理；插件与未支持扩展任务保留本地原配置和历史。历史验收不能批准新目标。

先审阅任务和样本交付，再显式 capture：

```bash
omnicrawler validate -c task.yaml
omnicrawler plan -c task.yaml
omnicrawler sample -c task.yaml --pages 3
omnicrawler templates capture user/my-list -c task.yaml --acceptance work/task/preflight_acceptance.json -o templates/my-list.yaml
omnicrawler templates render user/my-list --set seed_url_1=https://example.org/new -o new-task.yaml
omnicrawler validate -c new-task.yaml
omnicrawler plan -c new-task.yaml
omnicrawler sample -c new-task.yaml --pages 3
omnicrawler run -c new-task.yaml
```

sample 生成绑定加载配置摘要、当前运行响应哈希/请求指纹、时间、结果与版本的 preflight_acceptance.json；旧摘要、失败或空样本不能 capture。capture 是维护者审阅后的显式保存操作，试跑成功不等于字段语义已人工验收。所有摘要只作历史参考，导入、换参数及跨工作区不会恢复“试跑通过”。版本或内容修改仍需重新试跑。

同一工作区连续试跑多个候选时，`sample` 的 CLI / SDK 结果另带 `candidate_receipt`。用原计划的 `plan_hash` 对照不同候选，用 `run_id` 区分同一计划的多次观测。收据只记录来源类型、实际页数上限、处理数、响应存档条数、记录数、试跑结论和两个文件的 SHA256 等摘要，不保留字段值或网址。响应条数不等于全部网络请求，试跑结论也不代表最佳路线。

`candidate_history` 指向工作区的 `preflight_candidates.json`，按完成顺序保留最近 16 份收据。文件损坏或不可写时返回 `null`，不影响试跑判断。固定的 `preflight_sample.json` 和 `preflight_acceptance.json` 仍只用于当前试跑；可用收据中的 `report_sha256` 和 `acceptance_sha256` 检查手头文件是否对应当次结果。历史收据不能作为 capture 或正式运行的验收文件，也不能恢复已失效的试跑。

每个 seeds 网址转换为无默认值的必填参数，避免 URL 查询签名泄露。只保留支持的工作流字段；API正文、动作值和认证请求头转为无默认值的必填输入，会话只保留待选引用。移除AI配置、代理、登录快照、数据库和未知扩展设置，保留出口域范围与预算。PDF内置模板保留，外部PDF配置路径必须重新填写。原配置不改。

可用 --parameters 指定额外 JSON 参数声明，例如：

```json
{"pages":{"path":"crawl.max_pages","type":"integer","required":true,"minimum":1,"maximum":10,"default":3},"title_selector":{"path":"extract.fields.title.selector","type":"string","required":true}}
```

支持范围为 seeds、页数/深度/并发、HTTP 时延/超时和既有字段 CSS/XPath 选择器。保留 attr、all、正则分组和 join 的提取语义；HTML字符串规则转为selector，JSON字符串规则转为path。自定义提取扩展和未支持的规则属性明确拒绝，不静默丢失语义。每项必须声明类型；路径不能指向请求头或凭据。使用现有参数校验和健康门禁，参数越界或缺失时拒绝。--force 覆盖前保留 ConfigHistory；已有任务 render 也先验证再原子替换。

修改使用现有 templates diff/merge 与配置历史。自然语言只提出可编辑草案，继续沿用已有范围、权限、预算守卫与 GUI crawl_fingerprint；试跑过程中改输入，旧结果只保留为历史。输出/调度由既有独立验证处理。

离线分享使用 templates export-pack/import-pack 的哈希包；公开发布继续走既有签名市场流程。普通导入不等于受信市场发布，不自动批准网络执行。Agent 根据结构化 validate/plan/sample 返回值识别待补项，登录与缺组件按现有预检解释处理；执行、恢复和交付契约见 AGENT_GUIDE.md。

examples/task_reuse/templates/public_list.yaml 包含自建合成 HTML 与完整 expected，模板 metadata 内保存样例、许可、兼容版本与适用限制，正常 render 去除 metadata，不自动执行样例。可在 examples/task_reuse 目录执行 `templates export-pack examples/public-list -o scene.zip`，再在独立目录 import-pack；离线验收复用实际 HTMLProcessor 核对完整记录。包导入限制条目/解压体积、拒绝重复/未列文件、别名 YAML 和空集合；哈希验证成功不代表签名或真实网页验收。

## 2026-10-04 复杂工作流捕获

捕获支持内置 HTML、分页、REST/GraphQL/表单、浏览器动作和附件下载。保留 item_path/path 与分页发现语义；网址、API 正文/查询/变量、动作输入值、认证请求头及会话名生成无默认值必填参数，凭据和登录快照不进入分享模板。下载目录、插件和转换器扩展仍应保留原本地配置；不支持的动作/下载属性明确拒绝。新任务必须 render、validate、plan、sample，不继承历史批准。

## 正式交付的 REST 游标方法（源码版）

当一次无凭据的公开 REST GET / JSON 游标采集已完成并封存，可用
`omnicrawler templates capture user/cursor -c task.yaml --run-id RUN_ID -o templates/cursor.yaml`
从这次交付保存可复用方法。`--run-id` 与上文基于试跑的 `--acceptance` 互斥。
这个入口目前不支持登录会话、任意分页、浏览器动作或写入请求。

桌面端在「任务工具 → 流程与诊断」核对目标运行 ID，再到「保存为模板」填写该 ID、
模板标识和原工作区外的新 YAML 文件（本机已有目录的绝对路径），留空试跑摘要，点「从正式交付另存为专用爬虫」。
另存依据本次检查时的交付回执，不覆盖旧文件，不启动采集。结果列出接收方待绑定的参数，不沿用原访问授权。
要保存普通试跑模板，请清空正式运行 ID，填写成功试跑摘要，再点「保存为模板」。

接收方在模板库选择该方法时，用「另存为新任务」，而不是合并到当前任务。
重新填写原始接口、获准访问的域名及声明的参数，选择尚不存在的 YAML，再核对所示接口和页数上限。
取消确认不会创建任务；确认另存不发送请求，不会改动原任务或原方法。
是否打开新文件另行选择；打开时仍保留当前文档未保存改动的提示。

新任务必须先用自己的实际参数成功试跑。原任务的试跑、已经交付的结果和方法摘要都不能代替这一步。
完整运行将自动检查试跑绑定，重绑后试跑才能运行；未标记的普通模板仍按原有流程使用。
