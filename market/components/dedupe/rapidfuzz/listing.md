# 模糊字符串匹配

编辑距离/相似度/最佳匹配（rapidfuzz，C++ 加速）。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `dedupe.fuzzy` |
| 引擎 | `generic` |
| 上游依赖 | rapidfuzz |
| 构件数 | 3 |
| 构件总大小 | 约 6.0 MB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

「张三」与「张 三」、「Apple Inc.」与「Apple, Inc」是同一实体，精确匹配抓不到。

## 判据与边界

**相似度高不等于同一实体**（「北京市」与「北京市朝阳区」相似度也高）；
阈值必须按业务定，本组件只给分数不替你判定；
不同算法（ratio/token_sort/partial）对中英文表现差异大，需实测选择。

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

## 平台与架构

windows：x86_64；linux：x86_64 / aarch64。CPython 3.13 未提供 Windows ARM64 所需的全部构件，不能安装。此处是配方兼容性，不代表各平台已原生实跑。
