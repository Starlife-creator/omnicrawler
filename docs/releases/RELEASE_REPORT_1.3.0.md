# OmniCrawler 1.3.0 发布报告

> 2026-12-06 正式发布。标签 `v1.3.0` 指向 `c6d0e3293b0d42c45910b1cfabad11356a9d3889`。[GitHub Release](https://github.com/Starlife-creator/omnicrawler/releases/tag/v1.3.0)

## 发布结论

本版更新采集恢复、结果检索与质量复核，并加强插件运行边界、市场配方验签和便携交付。

## 已交付改进

- 请求认领沿用入队时的记录身份。分数 Crawl-delay、robots 声明和运行阻断原因更易追踪。
- FTS5 全文检索默认关闭。需要在任务配置中启用后建立旧库索引。开启会增加写入耗时与索引体积。
- 显式表格抽取保留跨度对齐证据。AI 契约违规保留原响应供复核，语义漂移输出到质量报告。
- CLI 提供结构化退出原因。应用设置可选择界面语言，重启后生效。
- 组件安装在装配前核验配方摘要。三个 OCR 配方用 `provides` 声明实际引擎，并保留兼容 1.2.7 的运行协议和适配器值。新客户端在装配时识别真实引擎。
- 六个旧市场插件通过新的签名版本接入处理器或转换器。旧版本仍保留在市场仓。

## 验证与交付

- 发布提交通过 Linux、Windows、macOS 的质量检查和端到端验证。[质量检查](https://github.com/Starlife-creator/omnicrawler/actions/runs/47602921373) · [端到端验证](https://github.com/Starlife-creator/omnicrawler/actions/runs/47602921350)
- Linux 构建从干净检出在隔离网络中装配，使用预置锁定依赖和浏览器缓存。
- 三平台便携包均通过来源验证和冒烟。首轮汇总使用了带旧后缀的文件名匹配，修正后重新核验原构件并完成发布。[标签构建](https://github.com/Starlife-creator/omnicrawler/actions/runs/47602926942) · [发布汇总](https://github.com/Starlife-creator/omnicrawler/actions/runs/47605207642)
- 使用仓库信任根复验了默认更新入口返回的三份清单。发布资产的 SHA-256 摘要与 GPG 签署的校验清单一致。[发布资产](https://github.com/Starlife-creator/omnicrawler/releases/tag/v1.3.0)
- 市场 CI 使用 1.2.7 完成三个 OCR 配方的装配和导入探测。探测验证组件运行环境，实际识别效果需用具体模型和样本评估。[组件兼容检查](https://github.com/Starlife-creator/OmniCrawler-market/actions/runs/47598474464)

## 升级与回滚

- 无头浏览器的兼容性呈现设置默认关闭。
- Windows 契约 2 插件默认要求 OS 沙箱。采用既有子进程隔离的项目需显式配置 `plugins.allow_degraded_sandbox`。
- 回滚使用既有版本目录与启动器指针。修改任务配置前保留旧配置和工作区备份。
