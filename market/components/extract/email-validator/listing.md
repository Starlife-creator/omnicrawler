# 邮箱地址校验

邮箱语法校验 + 域名 DNS 可投递性检查（可选）。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `parse.email` |
| 引擎 | `generic` |
| 上游依赖 | email-validator |
| 构件数 | 3 |
| 构件总大小 | 约 455.9 KB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

采集到的联系邮箱常含 「＠ 全角符号」「.con 拼错」「空格」。只做正则匹配会放过大量坏数据。

## 判据与边界

**DNS 检查是可选的且需要网络** —— 离线环境只有语法校验；
不做 SMTP 探测（那会被当成垃圾邮件来源），也不判断邮箱是否真实存在。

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
