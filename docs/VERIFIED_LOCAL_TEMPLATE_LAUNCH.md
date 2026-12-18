# 由已验的官方本地模板启动

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行

在已用 `templates install` 安装完整模板包的项目目录，执行一次新任务：

```text
omnicrawler templates run-local-verified geodata/market/local-geojson --catalog ./signed-market --expect-version 1.0.1 --set geojson_file=./sample.geojson --output task.yaml
```

此入口只接受本地签名目录、已安装的完整官方模板包和原生本地文件处理配置。它沿用应用的官方市场公钥、
目录防回退、撤销和兼容性检查，不会安装或启用插件、开启网络访问权限，也不读取旧任务 YAML、安装回执或凭据变量来证明来源。
任务 YAML 与工作区必须是新的；普通本地文件的范围、存在性和 16 MiB 上限均在创建它们前检查。
已通过验签及防回退的目录可以独立更新项目现有的目录缓存，即使随后拒绝启动；目录缓存不能证明发生过运行。

同一次启动先验证目录和包，以包清单绑定实际渲染的模板字节，并用一次正常配置加载得到供管线使用的内存配置。
可编辑任务 YAML 不是证据入口。启动前如任务文件或已准备的配置有变，不会写已验启动回执。
启动回执在原 SQLite `run_state_events` 的 `pending → running`、`reason=start` 行的
`details_json.verified_template_launch` 中，与同一 `run_id` 同事务生成。它绑定目录内容、条目、包清单、
模板字节、运行配置和渲染 YAML 的 SHA-256。目录签名不是运行成功证明；成功和交付仍由现有终态和交付回执核对。

随后用生成的编辑文件执行普通 `run`、`resume` 或 `export` 不复用、不回填这条证明。
启动观察由受信任的宿主进程写入，不是防止本机代码直接修改其本地数据库的签名。
此功能也不证明旧安装动作来自同一目录、不替代市场端的试用验收，不扩展到插件、组件、在线模板运行或历史记录。
