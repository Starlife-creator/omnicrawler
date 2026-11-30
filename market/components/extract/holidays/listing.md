# 法定节假日日历

多国法定节假日判断，用于区分工作日/休息日。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `schedule.holidays` |
| 引擎 | `generic` |
| 上游依赖 | holidays |
| 构件数 | 3 |
| 构件总大小 | 约 2.1 MB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

「这条公告是工作日发的还是假期发的」在数据质量分析里很常用，手写节假日表每年都要更新。

## 判据与边界

**法定节假日 ≠ 该日所有人都不上班**（调休、地区差异、行业差异）；
各国覆盖年份有限（库自带），超出范围会返回空 —— 不要当成「没有节假日」。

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
