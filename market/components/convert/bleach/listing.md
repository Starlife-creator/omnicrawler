# HTML 白名单清洗

按白名单清洗 HTML，防 XSS，保留允许的标签与属性。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `sanitize.html` |
| 引擎 | `generic` |
| 上游依赖 | bleach |
| 构件数 | 2 |
| 构件总大小 | 约 169.8 KB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

采集回来的 HTML 直接嵌到页面里就是 XSS 漏洞；只靠正则去 `<script>` 会被各种变形绕过。

## 判据与边界

**白名单是安全的默认，但也意味着会删掉合法内容**（如 `iframe` 嵌入的视频）——
需要时显式加标签；
不做 URI 语义检查（`javascript:` 由协议白名单拦，自定义协议需自行加）。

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
