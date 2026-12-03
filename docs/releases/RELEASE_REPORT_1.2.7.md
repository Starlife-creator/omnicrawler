# OmniCrawler 1.2.7 发布报告

 > 发布日期：2026-12-04；配置协议：v5；公共 API：兼容（无变化）；
 > 任务模型 / 工作区 / 导出格式：不变。

## 发布结论

1.2.7 修的是**自更新链路**。这条链路上的缺陷有一个共同特征：
**发布侧、客户端、CI 三方各自都「正常」，只是对不上**。
没有任何测试会失败，也不阻断启动，但用户点下「检查更新」永远失败。

本版本**不新增 CLI 参数、不新增配置键、不改任务执行 / 工作区 /
证据 / 导出格式**。行为变化只有两处，都是修正：信任根在便携布局下能找到、
Linux 全量升级能落地。

## 已交付改进

### 一、Linux 全量升级必然失败（最严重）

`services/updater.apply_archive()` 无条件 `zipfile.ZipFile(...)`，而 Linux 主产物是
`.tar.xz`（`build_linux.sh` 只产它、不产 zip）。实测：

    apply_archive(pkg.tar.xz, ...) -> BadZipFile: File is not a zip file

后果：Linux 用户一旦走到全量兜底（跨大版本，或本版没产变更包）就失败。
而 1.2.6 恰好没有变更包 ⇒「1.2.6 → 1.2.7」在 Linux 上**必然踩到**。

已新增 tar 适配器（`validate_tar_archive` / `copy_tar_member` / `open_tar_archive`），
判据与 zip 侧**逐条同源**：路径安全、体积上限、重复路径、
符号链接 / 硬链接 / 设备文件拒绝、原子改名、权限位往返。

### 二、一条假绿测试掩盖了上面那个缺陷

`tests/unit/cli/test_self_update.py` 用 `_write_portable_zip()` 造了一个
**名字叫 `.tar.xz`、内容却是 zip** 的文件。测试测的是 zip，
而生产跑的是 tar —— **名字骗过了测试本身**。

已改为按扩展名分派：`.tar.xz` 真的写 tar.xz。两条路径各自测自己的容器。

### 三、信任根在便携布局下找不到

`update_trust_public_key` 只查 `self.root/configs/update_trust.pub.pem`，而 `self.root` 在
找不到 `pyproject.toml` 时回退到**配置文件所在目录**。便携包没有 `pyproject.toml`。
实测模拟真实布局：配置放 `work/` 下 ⇒ `trust key = EMPTY -> DISABLED`。

已改为多路径探测：`self.root` → `application_dir()`。★ 只改「去哪里找」，
**安全语义一字未动**：两处都没有仍返回空串 ⇒ 仍禁用。

### 四、发布流程不检查签名清单

CI 只产 `update-*.unsigned.json`，而客户端在缺 `signature` 字段时一律拒绝。
于是「发布显示成功 → 用户永远检不到更新」静默发生。

已新增一步：查 **Release 上是否已有签名资产**，缺失则黄灯 + job summary
写清补签命令。★ 它**不自己伪造签名**（CI 不持有密钥）。

### 五、GUI 入口不可发现且被无关依赖阻断

「检查更新」只在托盘右键 + 帮助菜单；且要求**必须先加载任务配置**。
而它只需要 `self_update` 段。

已把它加进**设置菜单**（紧邻「重新检测环境」），帮助菜单与托盘保留；
未加载配置时用运行期最小配置兜底，真实配置存在时仍优先用它。

### 六、发布资产补齐（1.2.6 回填）

1.2.6 的三份自更新清单从未签名上传。已用冷私钥在本机签完并上传，
`SHA256SUMS.txt` 同步从 11 条更新为 14 条并重签（★ 不下载大文件重算）。

### 七、文档与代码对齐

README / CONTRIBUTING / SECURITY 三份顶层文档逐条核对：
版本号真源矛盾、沙箱层描述矛盾、已插件化能力被写成内置、
项目结构列了四个已不存在的目录。另修两处「分平台校验清单」陈旧声称。

## 本版仍不做的事

- **密钥进 CI**：签名始终在维护者本机完成。红线不变。
- **macOS 自动落地**：`AUTO_APPLY_PLATFORMS = {windows, linux}`。
  三条硬理由：`.dmg` 非 zip、`browsers/` 在 `.app` 外、ad-hoc 签名改包内文件失效。
  客户端会如实告知「本平台不支持自动更新，请手动下载」。
- **变更包回填 1.2.6**：变更包在发布时预先算好上传，事后无法补。
  1.2.7 会产出 `1.2.6 → 1.2.7` 的变更包（基线窗口 K=3）。

## 验证

- 新守卫均含反向断言：破坏 tar 分派 / 整包哈希 / 符号链接拒绝 /
  用户配置保留，逐条确认都能红、都能字节级还原；
- 本地：`test_tar_archive_upgrade` 4 passed；`test_self_update` 45 passed；
  `test_inplace_replace` + 上述 60 passed；
- CI 结论以本次 tag 构建为准（本机不代替 CI）。
