# MinHash 集合相似度（datasketch）

提供 datasketch 的 MinHash 库；不是 64 位 SimHash 或海明距离。

**能力声明：** `dedupe.minhash`。**配方平台：** windows, linux, macos（不代表各架构都已原生实跑）。

## 用法与边界

**为什么保留旧 ID：** `dedup-simhash` 是已有的组件标识，不代表此版本提供同名算法。此候选在新主版本仅声明 `dedupe.minhash`，不会满足旧的 `dedupe.simhash` 能力要求。请勿把旧 SimHash 指纹、海明阈值或索引移入 MinHash 流程。

datasketch 的 MinHash 估计 token 集合的 Jaccard 相似度。例如两个用相同种子、相同 num_perm 和相同 UTF-8 字节集合更新的 MinHash，jaccard() 得到 1.0。部分匹配值是估计值；不要把它解释为 64 位海明距离。需要 SimHash 的已有任务应保留宿主该算法或已验证的 text-dedupe 路径。此包的 generic worker 只报告库加载信息，不返回整批记录或指纹。

这是隔离的组件库，不会自动加入插件的 Python 环境。库调用示例不代表 generic 组件探针返回同样的业务产物。

## 项目使用

在项目对应的市场入口安装，以项目根目录的 components 回执为准；不要将别处的同名目录视为这个项目的安装。安装、库加载、业务样例与上层工作流是不同的检查。

## 平台与架构

windows：x86_64；linux：x86_64 / aarch64；macos：x86_64 / aarch64。CPython 3.13 未提供 Windows ARM64 所需的全部构件，不能安装。此处是配方兼容性，不代表各平台已原生实跑。
