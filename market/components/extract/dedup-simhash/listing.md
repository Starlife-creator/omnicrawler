# SimHash 近似去重

用 SimHash 指纹 + 海明距离找出近似重复记录（转载、镜像、带水印改写）。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `dedupe.simhash` |
| 引擎 | `generic` |
| 上游依赖 | datasketch |
| 构件数 | 11 |
| 构件总大小 | 约 224.0 MB |
| 平台 | windows, linux, macos |
| 包类型 | `wheel-pack` |

精确哈希抓不到「同一篇稿子被十几家站点转载、只改了标题和版权行」的情况。

这个组件提供 `dedupe.simhash`：64 位 SimHash，常量空间、线性时间，
不需要两两比较正文。

## 判据与边界

对**大幅改写**（同义替换、段落重排）无效 —— 那需要语义相似度。
短文本（<120 字符）的指纹不稳定，强行去重会误合并不同通知。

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
