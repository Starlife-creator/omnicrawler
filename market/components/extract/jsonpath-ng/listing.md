# JSONPath 查询

JSONPath 查询与投影（比点号路径多出筛选、通配、递归下降）。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `extract.jsonpath` |
| 引擎 | `generic` |
| 上游依赖 | jsonpath-ng |
| 构件数 | 1 |
| 构件总大小 | 约 84.2 KB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

API 返回的结构常是「数组套对象套数组」。点号路径取不到筛选后的子集，
比如「所有 score > 10 的条目」。

## 判据与边界

**不做 XPath 语义扩展**（如 `//` 的完整支持），只实现 RFC 9535 常见子集；
表达式非法时明确报错，不返回空列表（空列表会被误当成「没有数据」）。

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
