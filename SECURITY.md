# 安全策略

## 报告安全漏洞

如果您发现安全漏洞，请不要在公开 Issue 中报告。请使用 GitHub Private
Vulnerability Reporting（仓库 Settings → Security 已开启）：

→ https://github.com/Starlife-creator/omnicrawler/security/advisories/new

我们承诺在 90 天披露期限内处置。若 PVR 不可用，可改用
starlife_creator@zohomail.com 直接联系维护者（邮件同样遵守披露期限）。

## 安全架构

OmniCrawler 内置多层安全防护，包括：

- 网络访问边界控制（仅 HTTP/HTTPS，防 SSRF）
- Egress Broker 统一出站策略
- 凭据脱敏与密钥管理 —— 日志、异常文本、错误对话框、诊断报告，以及
  **导出交付物的 URL 元数据列**（`source_url` / `final_url` / `errors.csv` 的 `url` 与 `message`）均经脱敏；
  **用户抓取到的数据字段不动** —— 那是采集成果，静默改写比不改更糟。
- 安全归档解压（路径穿越、符号链接、压缩比与体积上限校验）

### 插件隔离当前边界（按平台区分）

当前版本插件隔离由以下通用层与平台 OS 强制层共同构成：

1. **子进程边界**：插件在独立子进程中执行，宿主解释器与依赖不注入；
2. **导入隔离**：源码模式以 `python -I -S` 启动，冻结模式使用最小宿主 exe；
3. **权限代理**：manifest 权限白名单 + 批准审批，能力经宿主代理桥接；
4. **静态预检**：加载前完成清单、签名与 AST 静态检查。
5. **OS 强制层**：Linux 在导入前安装 Landlock 文件与 TCP 网络规则
   （实现以 **ABI 4+** 为目标，低于此版本时按能力探测降级并显式告知）；
   macOS 通过 `sandbox-exec`（Seatbelt）profile 启动。
   两者均已在对应平台 CI 验证插件导入、越权文件读取与 TCP 连接拒绝及完整插件契约。
   ⚠ **Windows 的 AppContainer / Job Object 仍未接线** —— 契约通过与探测可用
   **不代表 Windows OS 隔离已启用**。

通用层不可单独表述为全平台「OS 沙箱」。逃生开关 `sandbox_escape`（跳过上述裁决直接放行）与遗留
`legacy_in_process` 进程内路径均为显式降级动作，会写入审计台账并在日志中横幅告警，
默认路径 fail-closed：探测不到可用后端即拒载。

### 任务配置信任边界（A-P3-18）

任务配置（含 `source.follow_xpath`、提取器表达式、请求模板等）由**操作者本人
编写**，配置文件写入本地即视为受信；运行期对这些表达式不再做二次沙化。当前
版本不直接加载远程 / 市场来源任务配置；若未来支持远程或市场来源，其表达式必须
先经表达式节点白名单校验（`core/ast_evaluator` 白名单集），校验通过前不得进入
链接发现、提取器或求值执行路径。

完整的技术安全策略和合规要求请参阅：

→ [docs/SECURITY_AND_COMPLIANCE.md](docs/SECURITY_AND_COMPLIANCE.md)

## 安全更新与签名现状

以下是当前发布产物的真实签名状态，**不做任何伪称**；
逐版本的机器可读版本随每个 Release 附上 `SIGNING-STATUS.json`：

| 平台 | 签名现状 |
|---|---|
| 全部 | `SHA256SUMS.txt` + `SHA256SUMS.txt.sig`（GPG detached 签名，公钥入库 `keys/release-signing.pub.asc`） |
| Windows | **未做 Authenticode 代码签名** |
| macOS | **仅 ad-hoc 签名**，未做 Apple Developer ID 公证 |
| Linux | 发布清单签名见上行；包体本身不含平台签名 |

★ **macOS 首次打开需右键 → 打开**（ad-hoc 签名不能通过 Gatekeeper 双击解放）。
完整性优先用 **SHA-256 校验和** 与 **SLSA 来源证明**（`gh attestation verify`）核验，
两者都不依赖上述代码签名。

## 支持的版本

| 版本 | 安全更新 |
|------|---------|
| 1.2.7（当前） | 活跃支持 |
