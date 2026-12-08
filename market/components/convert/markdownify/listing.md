# HTML 转 Markdown 的库（markdownify）

提供 markdownify 依赖；与 convert-markdown 的当前配方使用同一实现。

**能力声明：** `convert.html-to-markdown`。**配方平台：** linux, macos, windows（不代表各架构都已原生实跑）。

## 用法与边界

markdownify 1.2.4 将 HTML 的粗体、标题与链接映射为 Markdown。与市场的 convert-markdown 组件锁定同一份 markdownify wheel，不能把两者当成不同的算法基准。能力标签、安装平台和依赖闭包仍以各自配方为准；不要无条件替换已有任务的组件。不会判断浏览器计算后的可见性，不负责抽取正文，也不会自动修改任务的落盘格式。

这是隔离的组件库，不会自动加入插件的 Python 环境。库调用示例不代表 generic 组件探针返回同样的业务产物。

## 项目使用

在项目对应的市场入口安装，以项目根目录的 components 回执为准；不要将别处的同名目录视为这个项目的安装。安装、库加载、业务样例与上层工作流是不同的检查。
