# Markdown 转 HTML

Markdown 转 HTML（标准语法 + 常用扩展）。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `convert.markdown-html` |
| 引擎 | `generic` |
| 上游依赖 | Markdown |
| 构件数 | 1 |
| 构件总大小 | 约 116.7 KB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

归档的 Markdown 要在网页上呈现，自己写转换器会在嵌套列表、表格、代码块上出错。

## 判据与边界

**默认不转义内联 HTML**（Markdown 允许内联 HTML）—— 处理不可信输入时必须开 `safe_mode`
或先用 bleach 清洗；
扩展语法（脚注、任务列表）需显式开启。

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
