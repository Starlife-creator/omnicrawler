# 表格渲染

把结构化记录渲染成对齐的纯文本表格或 Markdown 表格。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `convert.table` |
| 引擎 | `generic` |
| 上游依赖 | tabulate |
| 构件数 | 1 |
| 构件总大小 | 约 38.9 KB |
| 平台 | windows, linux, macos |
| 包类型 | `wheel-pack` |

调试和交付时经常要把几条记录「打印成人能看的表格」。手写对齐逻辑（算列宽、
处理中英文宽度差异、超长值截断）很琐碎。

这个组件提供 `convert.table`：走 tabulate 渲染，支持 plain / github / grid 等风格。

## 判据与边界

中文全角字符的**显示宽度**与字符数不等，tabulate 默认按字符数算，中文表格可能错位。
需要严格对齐时用 Markdown 输出而不是纯文本。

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
