# ISO 8601 时长与日期解析

解析 ISO 8601 的时长（P1Y2M3DT4H5M6S）与日期格式，转成可计算的值。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `parse.isodate` |
| 引擎 | `generic` |
| 上游依赖 | isodate |
| 构件数 | 1 |
| 构件总大小 | 约 21.8 KB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

标准里有一套独立的**时长**表示法（`P1Y2M3D`、`PT15M`），Python 的 datetime
不直接支持。视频时长、保固期、订阅周期常用这种写法。

这个组件提供 `parse.isodate`：解析 ISO 8601 时长与日期，返回可计算的秒数/日期。

## 判据与边界

`P1M` 里的 M 是**月**，`PT1M` 里的是**分钟** —— 差一个 `T` 含义完全不同。
月/年的长度不固定，转成秒数时按 ISO 8601 的约定近似（1 年 = 365 天），
需要精确时必须明确口径。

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
