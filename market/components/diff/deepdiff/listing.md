# 结构化差异（DeepDiff）

提取结构化数据中变化字段的路径、旧值与新值。

**能力声明：** `diff.structured`。**配方平台：** windows, linux（不代表各架构都已原生实跑）。

## 用法与边界

DeepDiff 9.2.1 的 `DeepDiff({"price": 3}, {"price": 4})["values_changed"]["root['price']"]` 返回 old_value=3、new_value=4。忽略某个分支时可以显式传 `exclude_paths=["root['debug']"]`；剩余变化仍应存在。该版本不接受 max_depth。大对象请先选取需要对比的字段；限制结果数量和限制遍历深度不是同一个操作。列表默认按位置比较；对带业务键的记录先按键对齐。

这是隔离的组件库，不会自动加入插件的 Python 环境。库调用示例不代表 generic 组件探针返回同样的业务产物。

## 项目使用

在项目对应的市场入口安装，以项目根目录的 components 回执为准；不要将别处的同名目录视为这个项目的安装。安装、库加载、业务样例与上层工作流是不同的检查。

## 平台与架构

windows：x86_64；linux：x86_64 / aarch64。CPython 3.13 未提供 Windows ARM64 所需的全部构件，不能安装。此处是配方兼容性，不代表各平台已原生实跑。
