# 可读量与相对日期（humanize）

格式化文件大小、间隔和相对日期；自带简体中文本地化。

**能力声明：** `convert.humanize`。**配方平台：** linux, macos, windows（不代表各架构都已原生实跑）。

## 用法与边界

相对时间取决于参考时刻，导出的长期证据应同时保存绝对日期或原始数值。二进制格式 `naturalsize(2048, binary=True)` 显示 2.0 KiB。需要中文的调用者可在自己的进程中用 `humanize.i18n.activate("zh_CN")` 再调用 `humanize.naturalday(date.today())`，结果为「今天」；完成后用 deactivate() 或恢复原语言。无需手写中文词表。

这是隔离的组件库，不会自动加入插件的 Python 环境。库调用示例不代表 generic 组件探针返回同样的业务产物。

## 项目使用

在项目对应的市场入口安装，以项目根目录的 components 回执为准；不要将别处的同名目录视为这个项目的安装。安装、库加载、业务样例与上层工作流是不同的检查。
