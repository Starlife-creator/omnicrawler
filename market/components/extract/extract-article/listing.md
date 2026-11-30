# 正文抽取

从整页 HTML 里剥出正文（去导航、广告、侧栏、评论区）。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `extract.article` |
| 引擎 | `generic` |
| 上游依赖 | trafilatura |
| 构件数 | 19 |
| 构件总大小 | 约 12.7 MB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

这是爬虫最核心的痛点之一：抓到的 HTML 里真正想要的正文可能只占 5%，
其余是导航、推荐、广告。自己写 `div.content` 选择器对每个站点都要改一次。

这个组件提供 `extract.article`：走 trafilatura 的通用正文识别。

## 判据与边界

对**强模板化**的页面（老式企业站、iframe 嵌正文）效果一般。
不做 PDF 正文抽取（那是 pdf 组件的职责）。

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
