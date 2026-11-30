# 字节流编码检测

判断一段字节最可能是哪种字符编码（UTF-8 / GBK / Big5 / Shift-JIS …），用于排查乱码。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `text.detect-encoding` |
| 引擎 | `generic` |
| 上游依赖 | chardet |
| 构件数 | 4 |
| 构件总大小 | 约 5.0 MB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

爬回来的正文常是「看着像中文、打开是乱码」。根因几乎总是**编码判错**：
服务端声明 UTF-8 但实际是 GBK，或文件带 BOM 却被当无 BOM 处理。

这个组件提供 `text.detect-encoding`：给一段字节，返回最可能的编码与置信度。
判据是 chardet 的统计模型，**不是猜** —— 返回结果带 `confidence`，
低于阈值时调用方应显式处理（跳过、报错或交给人工），而不是静默用最低分的编码。

## 判据与边界

常见错误：把 `chardet.detect()` 的结果当成绝对真值。它给的是**概率最高的猜测**，
短文本（<200 字节）的准确率明显下降。判据上必须看 `confidence`。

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
