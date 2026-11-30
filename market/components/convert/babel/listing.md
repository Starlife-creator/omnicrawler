# 语言环境格式化

按 locale 格式化/解析数字、货币、日期与百分比。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `convert.locale` |
| 引擎 | `generic` |
| 上游依赖 | Babel |
| 构件数 | 1 |
| 构件总大小 | 约 10.5 MB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

同一个 `1234567.89` 在中国是「1,234,567.89」，在德国是「1.234.567,89」。
跨国采集时按当地习惯解析才不会把千分位当成小数点。

## 判据与边界

**必须显式给 locale**，不做「按内容猜」—— 猜错会把数字解析错且不报错；
货币换算需要汇率，本组件只做格式化不做换算。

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
