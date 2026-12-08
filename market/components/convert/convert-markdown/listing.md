# HTML 转 Markdown 的库（markdownify）

提供 markdownify 依赖；不是自动启用的主程序导出格式。

**能力声明：** `convert.markdown`。**配方平台：** windows, linux, macos（不代表各架构都已原生实跑）。

## 用法与边界

对本地 HTML 的标题、粗体、链接，markdownify 可按调用参数保留对应 Markdown 结构。这个版本与市场的 markdownify 组件锁定同一份 markdownify 1.2.4 wheel；不同 ID 和能力标签不是两种不同的转换算法。不要仅为比较两种算法而重复安装。此组件不做自动正文识别，也不让现有任务默认多导出一份 Markdown。需要该输出的任务应先选定消费者，并按最终文件验收。

这是隔离的组件库，不会自动加入插件的 Python 环境。库调用示例不代表 generic 组件探针返回同样的业务产物。

## 项目使用

在项目对应的市场入口安装，以项目根目录的 components 回执为准；不要将别处的同名目录视为这个项目的安装。安装、库加载、业务样例与上层工作流是不同的检查。
