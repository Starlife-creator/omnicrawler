# 汉字转拼音

汉字与拼音互转（声调标注、首字母、多音字策略），用于生成拼音 slug 或检索键。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `text.pinyin` |
| 引擎 | `generic` |
| 上游依赖 | pypinyin |
| 构件数 | 4 |
| 构件总大小 | 约 879.8 KB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

中文标题转 URL / 文件名时，直接去除非 ASCII 会得到空串。拼音是唯一稳定的拉丁化方案。

## 判据与边界

多音字**必须显式指定策略**（默认按常见读音，不做语义推断）；
声调可选，去掉声调会让不同汉字撞键（「是」「事」都是 shi）—— 当唯一键时必须加后缀。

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
