# 文件类型识别

按魔数识别文件真实类型，不信任扩展名。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `detect.filetype` |
| 引擎 | `generic` |
| 上游依赖 | filetype |
| 构件数 | 1 |
| 构件总大小 | 约 19.5 KB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

下载回来的文件常被命名成 `.dat` 或直接用了错的扩展名。按扩展名判断会把 PDF 当成文本处理。

## 判据与边界

**只看文件头若干字节**，不看内容 —— 被截断的文件可能识别失败；
不识别加密/压缩容器内部的内容。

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
