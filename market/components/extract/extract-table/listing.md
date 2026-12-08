# HTML 表格 DOM 读取（Beautiful Soup）

提供 Beautiful Soup 的 HTML DOM 访问；结构化表格交付使用宿主已有的表格模板。

**能力声明：** `extract.table`。**配方平台：** windows, linux, macos（不代表各架构都已原生实跑）。

## 用法与边界

Beautiful Soup 可读取 tr、td、rowspan 与 colspan；安装这份 wheel-pack 不会自动展开网格，generic worker 不返回记录。要导出结构化行，请使用宿主内置 `generic/html-table` 模板（table 模式），不需要为了该模板重复安装此组件。示例中 Group 的 A 跨两行、N 列为 1 和 2，宿主输出 (A,1) 和 (空,2)，第二行记录覆盖列 Group，不保证在后续行复制 A。

这是隔离的组件库，不会自动加入插件的 Python 环境。库调用示例不代表 generic 组件探针返回同样的业务产物。

## 项目使用

在项目对应的市场入口安装，以项目根目录的 components 回执为准；不要将别处的同名目录视为这个项目的安装。安装、库加载、业务样例与上层工作流是不同的检查。
