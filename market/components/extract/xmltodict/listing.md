# XML 转字典

XML 转结构化字典（保留属性、命名空间可剥、重复节点成数组）。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `parse.xml` |
| 引擎 | `generic` |
| 上游依赖 | xmltodict |
| 构件数 | 1 |
| 构件总大小 | 约 13.3 KB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

老系统（政务/图书馆/ERP/SOAP）只吐 XML，手写 ElementTree 遍历每次都要重写三件事。

## 判据与边界

**重复节点成数组的规则必须明确**：单次出现是标量、多次出现是数组 ——
这会让下游类型不稳定，需要 `force_list` 显式指定；
不处理 XSD 校验（那是另一层）。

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
