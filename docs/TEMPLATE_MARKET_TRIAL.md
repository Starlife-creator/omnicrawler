# 模板市场：固定样本试用

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行

已签名的市场模板可在整包清单中携带三个文件：

- sample/fixture.json：对象，含 url（样本来源标签，不会被访问）和可选 parameters（样本专用参数对象）。
- sample/body.txt：静态 HTML 或 JSON 原始样本。只使用允许再分发的固定数据，且不得包含凭据、个人信息或本机路径。
- sample/expected.json：非空记录对象数组，内容是内置处理器应从样本提取的结果。

市场先复核整包签名和所选目录条目的 ID、版本及清单摘要，再复用现有离线验证器。样本通过只说明固定样本在当前宿主上吻合，不代表实时网站可用。无样本、不兼容和结果不匹配各自显示提示。用户可以看样例、填写自己的参数，再另存一个不会覆盖已有文件的新草稿；当前任务、现有项目配置和复验历史保持不变。草稿不会自动运行。

## 作者本地黄金样本

已有命令可复验尚未上架的模板：

    omnicrawler templates verify-fixture TEMPLATE_ID --url https://example.invalid/sample --body-file sample/body.txt --expected sample/expected.json

先用同一组固定样本连续验证两次，再修改预期文件的副本验证负例。失败时返回非零退出码，并给出第一处不匹配的字段路径、类型或数量。回执不保存原始字段值。

## 从 CLI 安装市场模板

`templates install` 与 GUI 模板市场使用同一个验签安装服务。运行目录是项目根；若传入 `--config`，则使用该配置解析的项目根、市场信任设置、代理与出口策略。模板落在该项目的 `templates_installed/`，之后从项目根执行 `templates list`、`templates render`。这不是导入普通 YAML 或模板包的命令。

```text
omnicrawler templates install cms/market/wordpress-rest --config configs/task.yaml
omnicrawler templates install cms/market/wordpress-rest --catalog /path/to/signed-market --expect-version 1.1.0
```

默认选择唯一已启用的配置源；多源请明确选择一个已启用的来源。显式本地目录可离线读取，但其签名必须由已配置或随程序附带的公钥验证，不从所给目录自动信任公钥。指定版本不符、校验失败或项目已存在同名模板时拒绝安装。CLI 不会覆盖现有模板，也不会改信任设置；请在模板市场核对后更新。运行成功只证明模板安装并复验，不代表样本或业务交付验收完成。


本次签名目录的确切原始字节已验证时，新模板安装回执 .omnicrawler-install.json 会另记 catalog_content_sha256。
旧 market_origin.catalog_sha256 仍表示市场定位符的摘要，不是目录内容；旧回执不回填。新字段只描述此次安装所验证的目录，
不是宿主运行、组件加载或实际采集的证明。

### 新旧宿主的版本边界

1.3.1 从已签市场目录检查 `compatible_core`，模板渲染还检查包内 `template.min_core_version`。两处需一致。已发布的 1.3.0 客户端不是这个新安装器：它在 GUI 展示兼容范围，但其安装、渲染入口不会据此硬性拒绝。目录更新无法向后修复旧客户端；需要 1.3.1 列表契约的任务请先升级主程序，无法升级时保留旧模板。不能用修改版本号的新源码代替旧发行树作验收。
