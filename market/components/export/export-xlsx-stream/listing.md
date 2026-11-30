# 流式导出 Excel

用 XlsxWriter 的流式模式写 .xlsx，内存占用与记录数无关。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `doc.xlsx` |
| 引擎 | `generic` |
| 上游依赖 | XlsxWriter |
| 构件数 | 1 |
| 构件总大小 | 约 187.7 KB |
| 平台 | windows, linux, macos |
| 包类型 | `wheel-pack` |

常规的 openpyxl 写法会把整个工作簿放在内存里 —— 十万条记录就能吃掉几个 GB。
这个组件提供 `doc.xlsx`：XlsxWriter 的 constant_memory 模式边写边落盘。

## 判据与边界

流式模式下**不能回改已写的行**（不能最后再补汇总行）。
需要汇总时先算完再写，或写两个 sheet。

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
