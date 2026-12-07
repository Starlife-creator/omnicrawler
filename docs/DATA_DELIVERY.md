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

需要从对象中只交付部分子字段时，使用版本 2 的命名视图。

    {"version":2,"name":"monthly","fields":["id"],"field_paths":[["amounts","net"],["amounts","tax"]]}

路径的每一段匹配一个 JSON 对象键。上例保留 `amounts` 下选中的两项及原有层级。选择 `fields` 中的 `"amounts.net"` 则匹配名为 `amounts.net` 的顶层键。对象与它的子字段不能同时选中。路径可以穿过对象，数组作为整体选取；选中对象或数组字段会包含其完整内容。版本 2 交付包在清单中对选中的子字段分别记录路径、类型及缺失计数，接收端需要支持该版本。

## 交付研究复现包或备份

`research-package` 和 `backup create` 不是字段交付：它们也会纳入工作区输出、已有状态数据库等内容。只需分享选定字段时请用上面的 `delivery create`。

复现包和备份可在同一路径重新生成，即使目标在工作区的 `output/` 中，也不会把目标 ZIP 本身收进去。新包关闭且算出整包摘要后才替换旧包；创建失败不会覆盖上次的副本。收件人可用 `omnicrawler backup restore 包路径 --target 空目录` 校验并恢复。清单核对的是每个文件实际写入的字节，不表示所有源文件都来自同一时刻；如果各文件必须属于同一批次，请先等写入任务结束。

恢复后，先进入接收目录，用 `omnicrawler status -c project/config.redacted.yaml` 查看归档的运行。有状态库且任务配置可在本机加载时，即使原工作区已移走，也可以用相同配置和归档的 run ID 执行 `delivery create`，不必重抓。新包的这份配置把项目根和工作区都指定为配置所在目录；`project/config.source.redacted.yaml` 仅保留发送端的脱敏设置供对照，不要用它定位恢复的数据库。旧包如果没有这份对照文件，请先复制其脱敏配置，在同目录的副本里把 `project.root` 与 `project.workspace` 都改成 `.` 再查看。

查看已存结果不等于可以原样续跑。原始输入、自定义目录、外部依赖、插件和凭据可能不在包内；历史记录中的路径也不会被重写。确需续跑时，先逐项检查，在恢复目录的副本中用 `omnicrawler resume -c project/config.redacted.yaml`。如果创建包时没有状态库，就没有可恢复的历史运行。
