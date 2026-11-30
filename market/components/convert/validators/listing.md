# 格式校验

URL / IP / 域名 / 信用卡号 / UUID 等常见格式校验。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `validate.format` |
| 引擎 | `generic` |
| 上游依赖 | validators |
| 构件数 | 1 |
| 构件总大小 | 约 45.0 KB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

清洗阶段要把「看起来像 URL 其实是备注」的值挑出来，手写正则容易漏边界情况。

## 判据与边界

**只做格式校验，不做可达性检查**（不发请求）；
信用卡号校验用 Luhn 算法，通过不代表卡有效；
各校验器的「宽松/严格」默认值不同，需要时显式传参。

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
