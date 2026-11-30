# 结构化差异

深度对比两个结构化对象，给出路径级增删改。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `diff.structured` |
| 引擎 | `generic` |
| 上游依赖 | deepdiff |
| 构件数 | 5 |
| 构件总大小 | 约 1.5 MB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

「上次抓的和这次抓的哪里变了」用字符串比较只能得到「变了」，无法定位到字段。

## 判据与边界

**大对象会产生海量路径**，需要 `max_depth` 限深；
列表按位置比较（不是按 key），顺序变动会被报成多处修改 —— 需要按 key 对齐时先用 sort 或转 dict。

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
