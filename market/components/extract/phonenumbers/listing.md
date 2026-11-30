# 电话号码解析与规范化

识别并规范化电话号码（转 E.164 格式），识别国家/地区与号码类型。

## 这是什么

| 项 | 值 |
|---|---|
| 能力名 | `parse.phone` |
| 引擎 | `generic` |
| 上游依赖 | phonenumbers |
| 构件数 | 1 |
| 构件总大小 | 约 2.5 MB |
| 平台 | windows, linux |
| 包类型 | `wheel-pack` |

联系方式里的电话写法极其混乱：`138 0013 8000`、`(010) 1234-5678`、`+86 138...`。
直接存原文，下游没法比较也没法去重。

这个组件提供 `parse.phone`：走 Google 的 libphonenumber，输出 E.164 与类型
（mobile / fixed_line / toll_free）。

## 判据与边界

**必须给定区域**才能解析不带国家码的号码（如 `13800138000` 在中国的含义与
在其他国家不同）。解析失败时返回原文并标注，不猜。
不判断号码是否真实存在（那需要运营商查询）。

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
