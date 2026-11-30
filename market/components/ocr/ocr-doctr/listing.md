# docTR 文档 OCR

基于深度学习的文档 OCR（docTR / Mindee，PyTorch CPU 版），适合整页文档结构识别。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `ocr.doctr` |
| 引擎 | `generic` |
| 上游依赖 | python-doctr |
| 构件数 | 61 |
| 构件总大小 | 约 613.3 MB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

传统 OCR（Tesseract）对**版面复杂**的文档（多栏、表格混排）效果有限。
`docTR` 用检测+识别两阶段模型，对文档版面更稳。

这个组件提供 `ocr.doctr`：装配 PyTorch CPU 版与模型权重，输出文本行与位置框。

## 判据与边界

**体积大**（PyTorch 依赖数百 MB），且 CPU 推理较慢 —— 大批量扫描件建议先用
轻量方案试跑。模型权重从上游拉取，本项目不托管。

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
