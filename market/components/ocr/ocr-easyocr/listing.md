# EasyOCR 多语言识别

支持 80+ 语言的 OCR（EasyOCR，PyTorch CPU 版），中文场景常用备选。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `ocr.easyocr` |
| 引擎 | `generic` |
| 上游依赖 | easyocr |
| 构件数 | 39 |
| 构件总大小 | 约 578.2 MB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

Tesseract 的语言包覆盖虽广，但对**自然场景文字**（截图、海报、视频帧）识别率低。
`EasyOCR` 基于 CRAFT 检测 + CRNN 识别，对这类图片更好。

这个组件提供 `ocr.easyocr`：装配 PyTorch CPU 与对应语言模型。

## 判据与边界

**首次运行会下载模型权重**（从上游拉），离线环境需预先缓存。
CPU 推理明显慢于 GPU；大批量图片请评估耗时。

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
