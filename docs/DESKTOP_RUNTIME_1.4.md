# OmniCrawler 桌面运行、工作区与组件（1.2.7）

> 适用版本：1.2.7 · 配置协议：v5 · 维护状态：现行

## Worker

桌面默认 `LocalWorkerBackend`，源码开发可显式使用 `InProcessBackend`。Worker 会话写入
`<workspace>/worker-session.json`，认证密钥不进入日志；Windows 使用命名管道，其他系统使用本地套接字，
不监听 TCP 端口。GUI 只轮询状态和发送控制命令，关闭 GUI 不会主动结束 Worker。

```powershell
omnicrawler worker -c task.yaml start
omnicrawler worker -c task.yaml status
omnicrawler worker -c task.yaml pause
omnicrawler worker -c task.yaml resume
omnicrawler worker -c task.yaml stop
```

## 工作区

目录包括 `config_versions/raw/attachments/rules/review/logs/output/snapshots/temp/components`，SQLite
`state.sqlite3` 是恢复权威。完整包包含工作区全部文件和 SQLite 一致性快照；support 包会脱敏且默认不含
raw；config 包只含配置。

```powershell
omnicrawler workspace -c task.yaml init
omnicrawler workspace -c task.yaml health
omnicrawler workspace -c task.yaml package --kind full --target project.zip
omnicrawler workspace -c task.yaml snapshot
omnicrawler workspace -c task.yaml rollback --target <workspace>/snapshots/snapshot-....zip
```

## 便携模式

- `PORTABLE.flag`：程序和数据都在应用目录；复制整个目录可迁移。
- `data-mode.json` mode=local：程序可复制，工作区保存在本机用户数据目录。
- mode=custom：工作区位于用户选定目录。

首次启动会询问。`${APP_DIR}` 和 `${DATA_DIR}` 可避免写死盘符。移动盘和网络盘会提示慢速数据库/OCR及
未完成写入时禁止弹出。

## Edition 与组件

Standard：GUI、CLI、Worker、HTTP/HTML/REST、Chromium/Playwright、PDF文本、基础导出。

★ **2026-12-04：Full Edition 构建路径已删除**。它从 v1.2.0 起从未发布（所有 Release 的
Full 资产数为 0），也没有 CI 构建它。以前它“在 Standard 上增加 Selenium、Tesseract、
PaddleOCR 离线模型”的那些能力，现在**全部由签名组件提供**：

| 能力 | 组件 |
|---|---|
| PaddleOCR 全套（约 515 MB） | `ocr-paddle` |
| Tesseract 中文语言包 | `tesseract-chi-sim` |
| 轻量 OCR（RapidOCR / EasyOCR / docTR） | `ocr-rapidocr` / `ocr-easyocr` / `ocr-doctr` |
| 内置 Chromium 内核 | `browser/chromium-builtin`（随包） |

`omnicrawler components install <id>` 安装；`component.json` 必须列出用途、版本、Edition、
下载/磁盘大小、依赖、卸载影响和每个文件哈希；正式包必须通过受信 Ed25519
公钥验证。本地开发包只有显式 `--allow-unsigned` 才能导入。

组件包 `component.json` 必须列出用途、版本、Edition、下载/磁盘大小、依赖、卸载影响和每个文件哈希；
正式包必须通过受信 Ed25519 公钥验证。本地开发包只有显式 `--allow-unsigned` 才能导入。
