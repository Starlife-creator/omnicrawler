# HTML 表格抽取

把 HTML 表格还原成结构化行，正确处理 colspan/rowspan。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `extract.table` |
| 引擎 | `generic` |
| 上游依赖 | beautifulsoup4 |
| 构件数 | 3 |
| 构件总大小 | 约 210.2 KB |
| 平台 | windows, linux, macos |
| 包类型 | `wheel-pack` |

直接手写 tr/td 遍历，遇到合并单元格就会**错列** ——
后续按列名取值全错，而且错得很隐蔽（看起来有值）。

这个组件提供 `extract.table`：展开合并单元格后再产出，列数恒定。

## 判据与边界

合并单元格展开后**同一值会重复**（这是正确行为，但去重时要留意）。
嵌套表格只取最外层。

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
