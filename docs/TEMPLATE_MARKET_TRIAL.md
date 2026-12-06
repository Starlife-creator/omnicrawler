# 模板市场：固定样本试用

> 适用版本：1.3.0 · 配置协议：v5 · 维护状态：现行

已签名的市场模板可在整包清单中携带三个文件：

- sample/fixture.json：对象，含 url（样本来源标签，不会被访问）和可选 parameters（样本专用参数对象）。
- sample/body.txt：静态 HTML 或 JSON 原始样本。只使用允许再分发的固定数据，且不得包含凭据、个人信息或本机路径。
- sample/expected.json：非空记录对象数组，内容是内置处理器应从样本提取的结果。

市场先复核整包签名和所选目录条目的 ID、版本及清单摘要，再复用现有离线验证器。样本通过只说明固定样本在当前宿主上吻合，不代表实时网站可用。无样本、不兼容和结果不匹配各自显示提示。用户可以看样例、填写自己的参数，再另存一个不会覆盖已有文件的新草稿；当前任务、现有项目配置和复验历史保持不变。草稿不会自动运行。

## 作者本地黄金样本

已有命令可复验尚未上架的模板：

    omnicrawler templates verify-fixture TEMPLATE_ID --url https://example.invalid/sample --body-file sample/body.txt --expected sample/expected.json

先用同一组固定样本连续验证两次，再修改预期文件的副本验证负例。失败时返回非零退出码，并给出第一处不匹配的字段路径、类型或数量。回执不保存原始字段值。
