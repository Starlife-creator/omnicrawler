# PaddleOCR 中文识别

PaddleOCR 推理运行时（Wheel-Pack）：自带 wheel 与推理模型，无需单独安装 Paddle。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `ocr.paddle` |
| 引擎 | `paddle` |
| 上游依赖 | 无（纯标准库） |
| 构件数 | 95 |
| 构件总大小 | 约 515.7 MB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

中文场景下 PaddleOCR 的识别质量通常优于 Tesseract，但它的安装链路复杂
（Paddle 框架 + 模型权重 + 平台差异）。

这个组件提供 `ocr.paddle`：把 wheel 与推理模型打包声明，一次装配到位。

## 判据与边界

**体积最大**（模型权重 GB 级）。本项目**不托管也不伪造模型哈希** ——
完整性由上游负责，装机时按声明的 sha256 校验。
平台支持有限（见 recipe 的 platforms 字段）。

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
