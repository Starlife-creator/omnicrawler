# 罗马数字互转

阿拉伯数字与罗马数字互转（1↔I、1994↔MCMXCIV）。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `convert.roman` |
| 引擎 | `generic` |
| 上游依赖 | roman |
| 构件数 | 1 |
| 构件总大小 | 约 5.9 KB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

公告、法条、章节标题里常见罗马数字（第 IV 章、Article XXI）。要排序或做数值
比较时得转成阿拉伯数字。

这个组件提供 `convert.roman`：双向转换，输入非法时**明确报错**而不是返回 None
或静默截断（静默失败会让下游拿到「看起来有值」的错误数据）。

## 判据与边界

只支持 1–3999（标准罗马数字范围）。超出范围会明确报错 ——
不发明「扩展罗马数字」写法。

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
