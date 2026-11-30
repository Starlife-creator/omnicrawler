# RapidOCR 跨平台识别

RapidOCR（ONNX Runtime 后端）的跨平台 OCR，不依赖 PyTorch / Paddle。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `ocr.rapidocr` |
| 引擎 | `generic` |
| 上游依赖 | rapidocr-onnxruntime |
| 构件数 | 31 |
| 构件总大小 | 约 313.8 MB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

PyTorch 与 Paddle 都重、平台支持也有限。`RapidOCR` 走 ONNX Runtime，
依赖轻得多，Windows/macOS/Linux 都能跑。

这个组件提供 `ocr.rapidocr`：装配 onnxruntime 与模型权重。

## 判据与边界

模型是 PaddleOCR 权重转的 ONNX，**精度略低于原版**（量化损失）。
对精度要求极高的场景仍建议用 Paddle 或商业 API。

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
