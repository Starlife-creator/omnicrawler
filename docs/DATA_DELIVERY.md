# 可验证的数据交付

从已结束的指定运行中选择要交付的字段：

    omnicrawler delivery create -c job.yaml --run-id RUN_ID --field id --field price -o results.zip
    omnicrawler delivery verify results.zip

这是数据 ZIP，不是应用安装包。只带所选字段组成的 JSONL 和清单，不带工作区文件、任务配置、日志或原始响应。示例的 id、price 应换成任务实际字段名；字段名按原始 JSON 对象的顶层键匹配。显式选入的对象会带上内部所有值，分享之前请核对字段和内容。内容从一个只读数据库快照得到，不覆盖现有目标文件。

收件人可将 ZIP 移到其他目录离线验证：核对成员、SHA-256、行数、字段类型，并区分缺失与 JSON null。运行已失败、取消，或可见信息表明范围未跑完时标为 partial；其余标为 not_asserted，并未声称覆盖全部来源。验证通过只表示文件与清单一致，不是发行者认证，也不能防止整份 ZIP 与清单一并被替换。当前版本每包仅一个表，最多 256 MiB；单行最多 4 MiB。
