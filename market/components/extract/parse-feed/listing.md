# RSS/Atom/JSON Feed 解析

统一点解析 RSS 2.0、Atom 与 JSON Feed 三种订阅格式。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `parse.feed` |
| 引擎 | `generic` |
| 上游依赖 | feedparser |
| 构件数 | 2 |
| 构件总大小 | 约 90.2 KB |
| 平台 | windows, linux, macos |
| 包类型 | `wheel-pack` |

订阅源有三种主流格式，字段名各不相同（RSS 的 `pubDate` vs Atom 的 `updated`）。
自己写分支判断容易漏。

这个组件提供 `parse.feed`：统一产出 {title, link, published, summary, author}，
调用方不用关心原始格式。

## 判据与边界

只解析标准格式；「伪 RSS」（返回 HTML 的接口）会被当成 HTML，需要先用
html 类抽取器。时间字段统一转成 ISO 8601，时区按源里声明的处理。

## 安装

```bash
# 只读预览：拉到哪些 URL、多大、什么哈希（不下载）
omnicrawler components inspect-recipe --recipe recipe.json

# 真正下载并装配
omnicrawler components install-recipe --recipe recipe.json --download
```

不带 `--download` 时**一个字节都不下载**，只做声明校验并打印计划。

## 安全说明

- recipe 是**数据，不是程序**：含 `post_install` 之类可执行钩子会被直接拒绝；
- 所有路径经规范化，`..` 穿越会被拒；
- 每个构件必须带 sha256，缺一条就拒绝整份 recipe（不做部分信任）；
- 装配两阶段：先全部校验，再原子替换 —— 失败不留半成品。
