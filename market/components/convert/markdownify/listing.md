# HTML 转 Markdown（markdownify 库）

与 convert-markdown 同一用途，走 Markdownify 这个实现，两者可互为对照。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `convert.html-to-markdown` |
| 引擎 | `generic` |
| 上游依赖 | Markdownify |
| 构件数 | 4 |
| 构件总大小 | 约 225.7 KB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

HTML→Markdown 有两个主流实现（markdownify / html2text），对同一段 HTML 的**输出
会有差异**（尤其嵌套列表与表格）。

保留两个组件是为了让用户能按实际输出挑选，而不是被锁死在一个实现上。
这个提供 `convert.html-to-markdown`。

## 判据与边界

不做 CSS 隐藏元素判断。两个实现的输出**不完全兼容** —— 换实现会让既有归档的
格式轻微变化，切换前先小样本对比。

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
