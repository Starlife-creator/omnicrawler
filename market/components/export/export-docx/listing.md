# 导出 Word 文档

把记录导出为 .docx（走 python-docx），保留标题层级与表格结构。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `doc.docx` |
| 引擎 | `generic` |
| 上游依赖 | python-docx |
| 构件数 | 5 |
| 构件总大小 | 约 13.7 MB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

交付给非技术同事时，CSV 往往不够 —— 他们要的是能直接打开、能批注的 Word 文档。

这个组件提供 `doc.docx`：把记录渲染成带表头的表格，长文本自动换行。

## 判据与边界

不做复杂排版（页眉页脚、目录、样式模板）。文档的字体取决于打开者本机，
不嵌入字体（嵌入会让文件体积暴涨且涉及字体授权）。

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
