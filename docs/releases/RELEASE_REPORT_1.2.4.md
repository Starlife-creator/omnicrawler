# OmniCrawler 1.2.4 发布报告

 > 发布日期：2026-11-29；配置协议：v5；公共 API：兼容（无变化）；
 > 任务模型 / 工作区 / 导出格式：不变。

## 发布结论

1.2.4 是**发布可信度**的版本：让「完整性可验证」这件事真正闭环，
并让 Release 页面从 20 个资产收敛到 14 个。

本版本**不改变任何运行时行为** —— 不新增 CLI 参数、不新增配置键、
不改任务执行 / 工作区 / 证据 / 导出格式。

## 已交付改进

### 一、Linux GPG 发布签名已启用

此前仓库里已有 GPG 签名逻辑，但 `GPG_PRIVATE_KEY` secret 从未配置，
`SIGNING-STATUS.json` 一直如实登记为 `linux_gpg.signed: false`。

现在：

- `SHA256SUMS.txt` 附带 detached 签名 `SHA256SUMS.txt.sig`；
- 公钥入库 `keys/release-signing.pub.asc`；
- 指纹写进 `docs/SIGNING.md`，用户可逐字核对。

指纹：

```
601E 4918 0F6C F626 5EFC  D4BD 7E22 F722 7C4D 9995
```

### 二、发布资产 20 → 14

v1.2.0 的 20 个资产里，9 个是同一件事的分平台残片：

| 资产 | 份数 | 处理 |
|---|---|---|
| `SHA256SUMS-<platform>.txt` | 3 | 合并为一份 `SHA256SUMS.txt` |
| `artifact-size-report-<platform>.json` | 3 | 移出发布集（CI 证据）|
| `portable-smoke-<platform>.json` | 3 | 移出发布集（CI 证据）|

移出的六份**仍保留在本次 run 的 Actions artifacts**，维护者随时可取；
它们只是不该出现在用户面对的下载列表里。

发布说明也重写了：逐项说明每个资产是干什么的。

### 三、修掉的六处缺陷

| 缺陷 | 后果 |
|---|---|
| 签名 glob 是 `SHA256SUMS-*.txt`（带横杠）| 与合并后名字匹配 **0 个** ⟹ secret 配了也不产出签名 |
| `SIG_SIGNED` 在定义前被使用 | `set -u` 下 `unbound variable`，发布中止在最后一步 |
| `_check_coverage` 命中首个平台就 `break` | 聚合目录下 Windows 会掩盖 Linux/macOS 缺失 |
| `SKIPPED-*.txt` 进了校验清单 | 用户照着哈希一个下不到的文件 |
| 核对示例写死 Windows 包名 | `SHA256SUMS-linux.txt` 教 Linux 用户找一个 Windows 文件 |
| 工作流行尾守判据错 | 比较工作区与 `HEAD` 行数，任何合法编辑都变红 |

最后一条值得单说：那条守卫本意是抓「行尾被拆开」，但实现用「工作区行数 == 
`HEAD` blob 行数」作判据 —— 只在文件没被改过时成立，于是它惩罚的是
「正在改文件」。实测该文件 CRLF=340 / LF=340 / 孤立 `\r`=0 / `\r\r\n`=0，
**一个坏字节都没有**，却报了 71 行差。已改为直接检测字节指纹，并补一条
正面验证：损坏的输入必须被认出来（否则判据恒返回 0 也照样全绿）。

## 验证与交付

- 发布前基线：`python tools/self_verify.py --set static` **50/50 通过**；
- 全量单元测试：**7227 passed / 121 skipped**（本机 Windows，Python 3.13）；
- 三平台 CI 在发布提交上全部通过；
- 交付物：源码 ZIP / wheel / 各平台便携包；
- 完整性：`SHA256SUMS.txt` 覆盖全部发布资产，另有 `SHA256SUMS.txt.sig` 与 SLSA attestation。

## 合规与诚实条款（固定字段，B14-💭-3）

- **不绕过**：本版本遵守 robots.txt、只采已获授权站点，不绕过验证码、付费墙、
  访问控制或站点安全策略；隐身/undetected 能力仅用于已授权站点并经 EgressBroker
  统一出口。
- **门禁不伪称**：外部门禁/审核状态如实标注 `pending`/`通过`，不伪称通过；
  无法本地验证的检查明确说明验证条件。
- **Windows 未做 Authenticode 签名、macOS 仅 ad-hoc 签名**：这是当前未采用付费
  证书的客观结果，如实登记在 `SIGNING-STATUS.json` 与 `docs/SIGNING.md`，
  不伪称已签。

## 升级与回滚

- **升级**：直接替换即可。无配置迁移、无状态库结构变更、无资产格式变化。
- **回滚**：1.2.4 与 1.2.0 可直接互换；便携版请整包替换，
  不要混用不同版本的 EXE、`_internal`、浏览器或运行时资产。
