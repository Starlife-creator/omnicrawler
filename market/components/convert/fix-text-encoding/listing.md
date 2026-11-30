# 修复乱码文本

对已经变成 mojibake 的文本做还原（UTF-8 被按 GBK 解码、或双重编码）。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `text.fix-encoding` |
| 引擎 | `generic` |
| 上游依赖 | ftfy |
| 构件数 | 7 |
| 构件总大小 | 约 3.7 MB |
| 平台 | windows, linux, macos |
| 包类型 | `wheel-pack` |

「锟斤拷」「鍟嗗搧」这类乱码是**已经解错了**的字符串 —— 原始的字节被按错误编码
解码后再编码，信息已经部分丢失。

这个组件提供 `text.fix-encoding`：尝试常见的错配组合（UTF-8↔GBK、Latin-1↔UTF-8
双重编码）做逆运算。

**它只能修可逆的那部分**：如果原字节已经在错误往返中丢失（U+FFFD 替换字符），
任何算法都救不回来。那种情况应回头重新抓，而不是在这里硬修。

## 判据与边界

遇到 `�`（U+FFFD）说明原始字节**已丢失**，修复必然失败 —— 应报错而不是返回半残结果。
不处理加密/压缩后的字节。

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
