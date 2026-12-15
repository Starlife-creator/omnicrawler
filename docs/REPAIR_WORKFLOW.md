# 本地证据驱动的提取修复

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行

生产入口为 `omnicrawler repair preview/replay/apply/observe/rollback/close`，继续使用 LLMCandidateGenerator、生产 HTMLProcessor、L0–L3、ObservationStore 与 ConfigHistory。页面不会触发无限模型重试，默认无网络；命令明确选择 --generate 时才使用配置的 AI，并检查 allow_page_text。只向模型发送训练快照和用户选中的训练标注；小样本可附与标注值匹配的标签和简短类名，不附其他 HTML 属性。留出和历史样本留在本地确定性比较。

证据 JSON 为格式 1，含 training 对象、current 留出列表、historical 已验收历史列表。每个样本含 sample_id、url、html、expected；expected 为生产提取器完整记录列表。训练样本可以没有 expected。身份和正文不得在三组中重复；列表必须非空。标注须由人工/已核验交付提供，不能取模型自评分。

本地候选 JSON 仅需 `{"field":"title","rule_type":"css","new_rule":".new-title"}`。旧规则从配置读取，置信度和观察轮次不能由该文件自报。只有完整留出结果改善、无额外误匹配且旧新历史结果都符合标注时才可应用；无证据只生成预览。LLM 支持强度依据留出标注完整匹配的记录身份，用原有 candidate_rule 公式计算，不提高既有置信阈值。

```bash
omnicrawler repair preview -c task.yaml --evidence evidence.json --candidate candidate.json
omnicrawler repair apply -c task.yaml --evidence evidence.json --candidate candidate.json
omnicrawler repair observe -c task.yaml --evidence next-evidence.json
omnicrawler repair rollback -c task.yaml
omnicrawler repair close -c task.yaml
```

`--generate --max-rounds 1` 代替 --candidate，显式启用模型候选；max-rounds 是本次请求上限，限 1–3，并受原配置更小的请求/字符/费用预算约束，单次输出不超过 4096 token。低置信 LLM 草案停留 L0，不能走 L1 免审通道；用户可以审阅后提供明确的本地规则。禁用 AI 后，既有稳定 LLM 候选也不能自动晋级。

每次只应用一个候选。已稳定且无待处理退化的修复，可用 close 保留配置原字节、存档观察和原回滚点，再开始下一项；运行中的候选须先观察、退化候选应回滚。结案后 rollback 不会自动撤销已接纳的旧规则，后续新修复的回滚点以结案后的正确配置为准。L2 的后续观察复用同一数据库；本次应用的新证据须连续通过才可晋级 L3。一次退化就重算连续轮次，连续退化达到阈值时回滚。累计历史与旧库照常保留为审计记录，但不当成新一轮稳定观察。已有正文、标注与分组的证据不会再次累计稳定/退化轮次；改样本 ID 或顺序不能绕过去重，去重与观察更新在同一 SQLite 事务中。正文和候选对比保留在本地预览，不重复采集。应用期间持有工作区会话锁，活动任务需先退出。写入保留原 YAML 中未知字段和未解析凭据引用，不把 AppConfig 展开的秘密写回。

应用前保留 ConfigHistory 快照及其哈希，并写持久准备记录；进程中断后明确要求 rollback。回滚校验历史范围和哈希，活跃配置被手工修改时拒绝覆盖，原修改保留供审阅。无守护进程、没有第二套质量账本。本轮本地离线回归不代表外部模型可用性、实际费用或公网站点支持已经验收。

成功执行 `repair rollback` 只恢复本次修复前的任务配置，不会撤回既有采集记录或替换已生成的交付文件。需要按恢复后的规则生成新交付时，请先核对配置，再重新运行任务。 已应用修复的回滚若中断后配置字节恰与已核对的历史快照相同、记录却仍为已应用，重跑回滚命令只报出这项不一致，仍以非成功退出；它不会再次写配置、改观察或补回执，也不证明配置是怎么恢复的。其他编辑程序不持有本应用的会话锁，执行回滚时请暂停外部编辑。

## 不调用模型，复跑原预览中的同一条规则

先使用 `repair preview --generate` 生成并人工核对预览，记下预览文件路径和所选的
`candidate_id`。随后用原任务和同一组标注证据执行：

```bash
omnicrawler repair replay -c task.yaml --evidence evidence.json --from-preview work/repair-preview.json --candidate-id CANDIDATE_ID
```

复跑用正式 HTML 提取器重新比较留出与历史样本，并核对候选规则、任务和证据是否仍与原预览一致。
它不调用 AI、不应用规则、不改变 L0–L3 门槛，也不会把该预览当成审批。
没有复跑绑定的旧预览需重新生成；变更任务、规则或标注后须重新核对。
`replayed` 仅表示可复现，是否改善必须另外看 `comparison.improves_safely`。

在桌面端保存任务后，打开「任务 → 模板、交付分析与恢复... → 规则修复」。
选择本机的「独立快照证据」和「原 AI 预览文件」（各不超过 2 MiB），
从该预览复制所选规则的 `candidate_id` 到「候选编号」，点击「只读复跑所选规则」。
这里不使用「本地候选规则」，也不会默认选择第一条。结果会列出候选编号、新旧规则及是否改善且兼容历史。
任务或输入已变时请重新核对。复跑不会授予应用权限；如要应用本地候选，须另行预览确认。
