# 可验证的数据交付

> 适用版本：1.3.0 · 配置协议：v5 · 维护状态：现行

从已结束的指定运行中选择要交付的字段：

    omnicrawler delivery create -c job.yaml --run-id RUN_ID --field id --field price -o results.zip
    omnicrawler delivery verify results.zip

这是数据 ZIP，不是应用安装包。只带所选字段组成的 JSONL 和清单，不带工作区文件、任务配置、日志或原始响应。示例的 id、price 应换成任务实际字段名；字段名按原始 JSON 对象的顶层键匹配。显式选入的对象会带上内部所有值，分享之前请核对字段和内容。内容从一个只读数据库快照得到，不覆盖现有目标文件。

收件人可将 ZIP 移到其他目录离线验证：核对成员、SHA-256、行数、字段类型，并区分缺失与 JSON null。运行已失败、取消，或可见信息表明范围未跑完时标为 partial；其余标为 not_asserted，并未声称覆盖全部来源。验证通过只表示文件与清单一致，不是发行者认证，也不能防止整份 ZIP 与清单一并被替换。当前版本每包仅一个表，最多 256 MiB；单行最多 4 MiB。

## 命名视图

在 JSON 文件中保存字段顺序及可选质量状态，例如：

    {"version":1,"name":"review-small","fields":["price","id"],"quality":["review"]}

    omnicrawler delivery view-save view.json --view-dir work/delivery_views
    omnicrawler delivery view-preview -c job.yaml --run-id RUN_ID --view review-small --view-dir work/delivery_views
    omnicrawler delivery create -c job.yaml --run-id RUN_ID --view review-small --view-dir work/delivery_views -o results.zip

预览和交付使用同一投影及过滤逻辑。预览遇到扫描或显示限额会明确标注截断。字段缺失不会补成 null。超过输入或输出限额的正式交付会报错，不留下一个看似完成的 ZIP。

## 交付研究复现包或备份

`research-package` 和 `backup create` 不是字段交付：它们也会纳入工作区输出、已有状态数据库等内容。只需分享选定字段时请用上面的 `delivery create`。

复现包和备份可在同一路径重新生成，即使目标在工作区的 `output/` 中，也不会把目标 ZIP 本身收进去。新包关闭且算出整包摘要后才替换旧包；创建失败不会覆盖上次的副本。收件人可用 `omnicrawler backup restore 包路径 --target 空目录` 校验并恢复。清单核对的是每个文件实际写入的字节，不表示所有源文件都来自同一时刻；如果各文件必须属于同一批次，请先等写入任务结束。
