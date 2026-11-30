# 自然语言日期解析

把「2026年11月30日」「3 小时前」「昨天」这类文本解析成结构化日期。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `parse.datetime` |
| 引擎 | `generic` |
| 上游依赖 | dateparser |
| 构件数 | 10 |
| 构件总大小 | 约 3.7 MB |
| 平台 | windows, linux, macos |
| 包类型 | `wheel-pack` |

多来源采集时时间列格式五花八门。字符串排序是错的（`2026/11/30` 与 `2026-1-5`
比较结果违反直觉）。

这个组件提供 `parse.datetime`：走 dateutil，识别多种自然语言格式。

## 判据与边界

**相对时间需要基准**：「3 小时前」只有在给定 now 时才成立，
否则不同时刻跑同一份数据会得到不同结果 —— 那会让增量对比失真。
缺年份时（如「11月30日」）不猜年份。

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
