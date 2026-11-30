# Cron 表达式调度

解析 cron 表达式并计算下次触发时刻，用于定时抓取。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `schedule.cron` |
| 引擎 | `generic` |
| 上游依赖 | croniter |
| 构件数 | 3 |
| 构件总大小 | 约 492.5 KB |
| 平台 | windows, linux, macos |
| 包类型 | `wheel-pack` |

宿主的定时任务是间隔式的（每 N 秒）。但很多场景要的是「工作日早 9 点」
这类**日历语义**，用固定间隔表达不了。

这个组件提供 `schedule.cron`：解析标准 5 段 cron，返回下次触发时间。

## 判据与边界

只做**时间计算**，不自己常驻调度（常驻由宿主负责）。
时区按调用方给的 tz 解析；不给时用 UTC —— 「早 9 点」在哪个时区必须明确，
否则跨时区部署会错 8 小时。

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
