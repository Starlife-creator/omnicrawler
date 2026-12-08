# RSS 与 Atom 解析（feedparser 库）

读取 RSS/Atom 的源字段；JSON Feed 使用宿主 JSON 提取，不由 feedparser 解析。

**能力声明：** `parse.feed`。**配方平台：** windows, linux, macos（不代表各架构都已原生实跑）。

## 用法与边界

**输入为 XML 字节时**，feedparser 6.0.14 能读取 RSS 和 Atom。请将已取得的字节交给库，不要把 URL 传给解析函数。对同一条内容，RSS 的 `published` 可以是 RFC 822 原文，Atom 的 `updated` 可以是带偏移的 ISO 8601。保留原文字段；如需 UTC，可从对应的 `published_parsed` / `updated_parsed` 按 UTC 转换，返回 None 时保留缺值，不补运行时钟。该库不会把所有源时间字符串原地改成 ISO 8601。

**JSON Feed 1.1 是 JSON，不要交给 feedparser。** 将其作为 JSON 输入给宿主已有 JSON 提取器；若来源类型未知，先检查版本和 items 数组，否则按格式不符诊断，不将零条当成有效解析。每条保留 id、title、date_published 的原值。配置片段：

```yaml
extract:
  mode: json
  item_path: "$.items[*]"
  fields:
    id: "$.id"
    title: "$.title"
    published_raw: "$.date_published"
```

真正的空 items 是合法的零条；RSS/Atom 的合法空订阅同理。市场的 `components run` 是库加载探针，不是统一的三格式订阅处理器。

这是隔离的组件库，不会自动加入插件的 Python 环境。库调用示例不代表 generic 组件探针返回同样的业务产物。

## 项目使用

在项目对应的市场入口安装，以项目根目录的 components 回执为准；不要将别处的同名目录视为这个项目的安装。安装、库加载、业务样例与上层工作流是不同的检查。
