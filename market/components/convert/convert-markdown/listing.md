# HTML 转 Markdown（转换器本体）

把 HTML 片段转成 Markdown，保留标题层级、列表、链接与代码块。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `convert.markdown` |
| 引擎 | `generic` |
| 上游依赖 | markdownify |
| 构件数 | 4 |
| 构件总大小 | 约 225.7 KB |
| 平台 | windows, linux, macos |
| 包类型 | `wheel-pack` |

下载下来的正文常带整段 HTML。要归档成可读文档、或喂给只吃 Markdown 的下游时，
需要一次结构化转换。

这个组件提供 `convert.markdown`：走 markdownify 的转换器本体。
**保留结构**（h1-h6 / ul / ol / a / pre-code），而不是把标签一去了事。

## 判据与边界

不做 CSS 隐藏元素判断（`display:none` 的文字仍会保留）—— 那需要 CSS 引擎。
表格转成 Markdown 表格，复杂合并单元格会退化。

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
