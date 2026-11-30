# 人可读的量

文件大小、时长、相对时间、大数字转人可读文本。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `convert.humanize` |
| 引擎 | `generic` |
| 上游依赖 | humanize |
| 构件数 | 1 |
| 构件总大小 | 约 130.6 KB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

报告里写「1597231 字节」「3600 秒」读者没法立刻理解，业务方会反复问。

## 判据与边界

**相对时间需要基准**（`now`），否则同一份数据不同时刻跑结果不同；
`humanize` 的英文单复数规则是内置的，中文需自己映射 —— 本组件不内置中文词表。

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
