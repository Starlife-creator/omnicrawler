# PDF 文本抽取

纯 Python 抽取 PDF 文本与元数据（无外部二进制依赖）。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `extract.pdf-text` |
| 引擎 | `generic` |
| 上游依赖 | pypdf |
| 构件数 | 2 |
| 构件总大小 | 约 462.9 KB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

PDF 是采集里最常见的「非 HTML」格式，而 poppler 之类的二进制依赖在受限环境装不上。

## 判据与边界

**扫描件（图片型 PDF）取不到文本** —— 那需要 OCR，会返回空串而不是报错，
调用方必须自己判断「抽到 0 字」是不是真的空；
加密 PDF 需要显式传密码，否则抛异常。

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
