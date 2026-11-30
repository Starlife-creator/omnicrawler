# 文本转 URL slug

把标题转成 URL 友好 slug，处理多语言音译（中文→拼音、重音符号去音标）。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `text.slug` |
| 引擎 | `generic` |
| 上游依赖 | python-slugify |
| 构件数 | 2 |
| 构件总大小 | 约 93.1 KB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

做归档目录名、静态站点文件名、去重键时需要一个「稳定且 URL 安全」的字符串。
手写正则把非词字符换成短横线，对中文直接产出空串。

这个组件提供 `text.slug`：走 python-slugify，中文转拼音、去重音、压缩分隔符。

## 判据与边界

转拼音会**丢失声调**，不同汉字的 slug 可能相同（如「是」「事」都是 shi）。
当 slug 用作唯一键时必须加去重后缀，不能假设 slug 唯一。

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
