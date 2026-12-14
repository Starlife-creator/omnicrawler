# 核对别名转换的签名批量声明（仅本地预检）

本示例只回答：**指定的双签插件包是否确实声明了这两个字段、有限行数和字节数的复制操作？** 它不导入插件，不给项目授权，不改变单行转换器，不读业务行，不调用工作进程。不证明实现符合声明、没有副作用、可以重试或实际提速。现行市场包没有本声明；不要为通过而手改已签名的文件。

## 使用

在有项目开发依赖和可选签名依赖的可信环境中，从源码根目录运行。仅使用已获准且复核时静止的本机专用目录，先独立核对规范清单的 SHA-256，勿从待审包自行推定授权。

```text
python -B examples/transform_offer/inspect_offer.py <本机包目录>/package.manifest.json <已核对的64位小写摘要> raw_title title
```

退出 0 的 `signed_declaration_only` 只报告清单与入口的摘要、声明规模和下面的试算。退出 2 为 `not_verified` 或 `missing_dependency`；未声明、旧包、范围不符均不会自动转为执行。路径、列名和签名不回显。程序只把受限快照短暂复制到本机私有临时目录，用原有 `verify_package(require_maintainer=True)` 核对后清理，再验原件未变。不要在会共享临时文件的环境中运行。

## 可接受的未来包形态

面向开发预检的单一 `field-alias` 源包，不是市场安装布局。目录只含下列七个普通文件，不含子目录、链接和额外文件。创作者和发布维护者须是不同签名人。维护者公钥固定来自本机可信宿主的 `configs/plugin_trust.pub.pem`，命令不接受自带公钥。

- 规范 `package.manifest.json`（≤4096 B）及原件的创作者、维护者双签（`package.manifest.creator.sig`、`package.manifest.maintainer.sig`，各 64 B）。清单须列入 `creator.identity`（≤2048 B）、`plugin.py`（≤32768 B）和 `transform_many.json`（≤2048 B）。
- 维护者对入口原件的独立 `plugin.py.sig`（64 B）。UTF-8 入口仅接受首行起始的 `PLUGIN_METADATA = ` 字典字面量和未装饰的 `def handle(operation, payload)`。元数据仅含 name、version、api_version（1）、plugin_types（仅 transformer）、execution_mode（subprocess）和 permissions（空数组）。版本为三段数字，必须与清单、声明一致。
- 声明示意（入口摘要和版本应由真实签名发布流程提供；以下仅格式，不是有效包）：

```json
{
  "protocol": "transformer.transform_many", "version": 1,
  "plugin_id": "field-alias", "plugin_version": "0.0.0", "entry_sha256": "<入口原始字节 SHA-256>",
  "operation": "copy_missing_alias", "source": "raw_title", "target": "title",
  "stateless": true, "retry_safe": true, "effects": "none",
  "rows": 128, "value_bytes": 1024, "request_bytes": 1048576, "response_bytes": 1048576
}
```

仅为缺失目标列复制单个字符串、保留原列的意向声明。两字段各限小写字母开头、最多 32 个 ASCII 小写字母/数字/下划线，不得相同，不得为保留的插件或 PDF 记录键。实际业务键保护与项目许可仍须由将来的运行入口核实。拒绝额外声明和模糊数字。

试算针对示例 `_frames` 定义的单一成功报文，**不是宿主已支持的通信协议**。最多 128 行、每值 1024 个 UTF-8 字节，两向分别最多 1 MiB。固定 64 位 ASCII 摘要及限定标识，包含行槽和字段名；按每输入字节最多 6 个 JSON 转义字节、默认分隔符、UTF-8 及两字节行尾计入完整信封。等于上限允许；任一方向不够则拒绝。真实执行仍须验证逐行语义、按实际帧限读、取消、故障、不可判定状态及同批交付，不能用本试算替代。

测试：`python -B -m pytest -q -p no:cacheprovider examples/transform_offer/test_inspect_offer.py`。测试身份只在临时环境生成，私钥不写盘；测试入口故意不能运行，以验证检查没有调用插件。
