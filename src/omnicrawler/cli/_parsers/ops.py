"""运维与生态域：serve / workbench / schedule / queue / scene / workspace /
components / runtime-verify。"""

from __future__ import annotations

import argparse


def _schedule_limit(text: str) -> int:
    from ...runtime.scheduler import validate_claim_limit

    try:
        limit = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("请填写整数，例如 0 或 10") from None
    try:
        return validate_claim_limit(limit)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def configure(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    notices = sub.add_parser("notifications", help="查看记录变化通知及补发所选事件")
    notices.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    notices.add_argument(
        "action", choices=["report", "retry"],
        help="通知动作：report=查看记录变化通知；retry=补发所选事件",
    )
    notices.add_argument("--event-id", action="append", default=[], help="仅补发指定通知；可重复")
    notices.add_argument("--apply", "--yes", action="store_true", help="确认补发所选通知")
    server = sub.add_parser("serve", help="启动只读监控面板")
    server.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    server.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机 127.0.0.1）")
    server.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    sub.add_parser("workbench", help="启动从采集到PDF结果的统一桌面工作台")
    # 应用自更新（issue #88）。命名用 self-update 而不是 update：配置里已有的
    # `updates` 段是**网站变更监控**，同名会把两件事混成一件。
    self_update = sub.add_parser("self-update", help="应用自更新：检查新版本 / 应用签名升级包")
    self_update_sub = self_update.add_subparsers(dest="self_update_command", required=True)
    su_check = self_update_sub.add_parser(
        "check", help="检查更新源是否有新版本（未配置信任根或更新源即报「已禁用」）"
    )
    su_check.add_argument("--config", "-c", help="独立更新配置（YAML，省略时使用官方更新源）")
    su_check.add_argument("--platform", default="", help="覆盖平台键（windows/linux/macos）")
    su_check.add_argument("--edition", default="", help="覆盖版本后缀（Standard/Full）")
    su_check.add_argument("--json", dest="json_output", action="store_true", help="以 JSON 输出")
    su_apply = self_update_sub.add_parser(
        "apply", help="下载并应用签名升级包（覆盖应用文件，破坏性：需 --yes）"
    )
    su_apply.add_argument("--config", "-c", help="独立更新配置（YAML，省略时使用官方更新源）")
    su_apply.add_argument("--platform", default="", help="覆盖平台键（windows/linux/macos）")
    su_apply.add_argument("--edition", default="", help="覆盖版本后缀（Standard/Full）")
    su_apply.add_argument("--package", default="", help="离线路径：直接指定本地已签名升级包")
    su_apply.add_argument("--dry-run", action="store_true", help="只输出计划，不写任何文件")
    su_apply.add_argument(
        "--full", action="store_true",
        help="跳过增量，走全量·就地替换（只占一份；本机不在增量基线内时会自动走这条）",
    )
    su_apply.add_argument(
        "--to-versions", action="store_true",
        help="全量装到 versions/<新版>/（应用根那份原样保留＝可回退；磁盘会占两份）",
    )
    su_apply.add_argument(
        "--yes", "--apply", dest="confirm", action="store_true",
        help="确认执行破坏性覆盖（与 components uninstall 同一判据）",
    )
    su_apply.add_argument("--json", dest="json_output", action="store_true", help="以 JSON 输出")
    su_ignore = self_update_sub.add_parser(
        "ignore", help="忽略当前更新源给出的版本（之后出现更新的版本会自动恢复提示）"
    )
    su_ignore.add_argument("--config", "-c", help="独立更新配置（YAML，省略时使用官方更新源）")
    su_ignore.add_argument("--clear", action="store_true", help="清除已忽略的版本，恢复提示")
    su_ignore.add_argument("--json", dest="json_output", action="store_true", help="以 JSON 输出")
    su_cleanup = self_update_sub.add_parser(
        "cleanup", help="回收磁盘：清挂账残留 + 删不再使用的旧版本目录（不需要更新源）"
    )
    su_cleanup.add_argument(
        "--yes", "--apply", dest="confirm", action="store_true",
        help="确认删除（缺省只报清理计划）",
    )
    su_cleanup.add_argument("--json", dest="json_output", action="store_true", help="以 JSON 输出")
    schedule = sub.add_parser("schedule", help="管理可恢复的本地定时任务")
    schedule.add_argument(
        "--database", default="work/schedules.sqlite3",
        help="定时任务数据库（SQLite）路径；缺省为 work/schedules.sqlite3",
    )
    schedule_sub = schedule.add_subparsers(dest="schedule_command", required=True)
    schedule_add = schedule_sub.add_parser("add", help="添加按固定间隔运行的任务")
    schedule_add.add_argument("--config", "-c", required=True, help="任务配置文件路径")
    schedule_add.add_argument("--name", default="", help="任务显示名（缺省用配置名）")
    schedule_add.add_argument(
        "--every-seconds", type=int, required=True, help="运行间隔秒数（最小 60）",
    )
    schedule_add.add_argument(
        "--require-ac", action="store_true", help="仅在接通电源时运行（笔记本省电）",
    )
    schedule_add.add_argument(
        "--require-network", action="store_true", help="仅在检测到网络时运行",
    )
    schedule_add.add_argument(
        "--minimum-battery", type=float, default=0,
        help="最低电量百分比门槛（0-100，默认不限）",
    )
    schedule_sub.add_parser("list", help="列出定时任务")
    schedule_run = schedule_sub.add_parser("run-due", help="领取并运行当前到期任务")
    schedule_run.add_argument(
        "--limit", type=_schedule_limit, default=10, metavar="N",
        help="本次最多领取的到期任务数（默认 10；0 不领取，不接受负数）",
    )
    queue_cmd = sub.add_parser("queue", help="远程任务调度队列（Redis 可用时共享，否则本地降级）")
    queue_sub = queue_cmd.add_subparsers(dest="action", required=True)
    q_submit = queue_sub.add_parser("submit", help="提交配置任务到队列")
    q_submit.add_argument("--config", "-c", required=True, help="任务配置文件")
    q_submit.add_argument("--redis", dest="redis_url", default=None, help="Redis URL，如 redis://localhost:6379/0")
    q_submit.add_argument("--local-path", default=None, help="本地降级队列的 SQLite 文件路径")
    q_status = queue_sub.add_parser("status", help="查看后端类型、队列深度与 worker 心跳")
    q_status.add_argument("--redis", dest="redis_url", default=None, help="Redis URL")
    q_status.add_argument("--local-path", default=None, help="本地降级队列的 SQLite 文件路径")
    q_consume = queue_sub.add_parser("consume", help="以 worker 身份持续消费并执行任务")
    q_consume.add_argument("--redis", dest="redis_url", default=None, help="Redis URL")
    q_consume.add_argument("--local-path", default=None, help="本地降级队列的 SQLite 文件路径")
    q_consume.add_argument("--worker-id", default="", help="worker 标识（默认 hostname-pid）")
    q_consume.add_argument("--interval", type=float, default=1.0, help="空队列轮询间隔（秒）")
    q_consume.add_argument("--max-tasks", type=int, default=None, help="最多执行任务数（默认无限）")
    q_consume.add_argument("--executor", choices=["backend", "pipeline"], default="backend", help="任务执行方式")
    scene_cmd = sub.add_parser("scene", help="场景/槽位/基因管理（DB 单一真源，批 C）")
    scene_sub = scene_cmd.add_subparsers(dest="scene_command", required=True)
    scene_import = scene_sub.add_parser("import", help="导入场景定义（缺省 bundled 出厂默认）")
    scene_import.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    scene_import.add_argument("--path", default="", help="用户场景 YAML 路径；缺省导入包内 scenes/*.yaml")
    scene_list = scene_sub.add_parser("list", help="列出全部场景（槽位数 / 基因数）")
    scene_list.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    scene_show = scene_sub.add_parser("show", help="单场景体检报告")
    scene_show.add_argument("scene", help="场景 id（见 scene candidates）")
    scene_show.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    scene_candidates = scene_sub.add_parser("candidates", help="列出抽取候选")
    scene_candidates.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    scene_candidates.add_argument("--scene", default="", help="按场景过滤")
    scene_candidates.add_argument("--pending", action="store_true", help="只看未验收候选")
    scene_candidates.add_argument("--accepted", action="store_true", help="只看已验收候选")
    scene_candidates.add_argument("--limit", type=int, default=100, help="最多返回多少个候选场景（默认 100）")
    scene_accept = scene_sub.add_parser("accept", help="验收抽取候选")
    scene_accept.add_argument("candidate_id", type=int, help="要接受的候选场景 id")
    scene_accept.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    scene_maintenance = scene_sub.add_parser("maintenance", help="淘汰低适应度基因（删除操作，需 --apply）")
    scene_maintenance.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    scene_maintenance.add_argument("--scene", default="", help="按场景过滤")
    scene_maintenance.add_argument(
        "--min-fitness", type=float, default=0.2,
        help="维护时保留场景的最低适应度（0-1，默认 0.2）",
    )
    scene_maintenance.add_argument(
        "--min-trials", type=int, default=3,
        help="参与评估所需的最少试跑次数（默认 3）",
    )
    scene_maintenance.add_argument("--apply", "--yes", action="store_true", help="执行淘汰；省略时只预览")
    workspace = sub.add_parser("workspace", help="管理项目工作区、体检、打包、快照和回滚")
    workspace.add_argument("--config", "-c", help="任务配置；preview 和 import 操作无需提供")
    workspace.add_argument(
        "action", choices=["init", "health", "package", "snapshot", "rollback", "preview", "import"],
        help="工作区动作：init=初始化；health=体检；package=打包；snapshot=快照；rollback=回滚；preview=只读预检本人完整迁移包，不验证可复跑；import=导入",
    )
    workspace.add_argument("--target", help="目标路径（preview/import 指本人完整迁移包）")
    workspace.add_argument("--destination", help="工作区导入的新目录；不得覆盖已有目录")
    workspace.add_argument("--expected-sha256", help="仅用于 import：绑定 workspace preview 返回的 package_sha256")
    workspace.add_argument("--kind", choices=["full", "complete", "config", "support"], default="full", help="complete 保留历史导出，适用于搬迁")
    workspace.add_argument("--apply", "--yes", action="store_true", help="执行破坏性操作（rollback 需要）")
    components = sub.add_parser("components", help="查看、验证、离线导入或卸载可选组件")
    components.add_argument(
        "action",
        help="组件动作：见 --help 输出（install/list/verify/run 等）",
        choices=[
            "list", "inspect", "verify", "stage", "import", "uninstall", "rollback", "revoke",
            # recipe 装配：市场只托管声明（几十 KB），字节从上游拉、本地组装。
            # 与 `import` 的区别：import 装的是用户已下载的整包 zip，
            # install-recipe 按声明去上游下载并**在本地组装**。
            "inspect-recipe", "install-recipe",
            # Wheel-Pack 组件执行：在**隔离子进程**里挂载已校验的 site-packages。
            # 只在子进程内改 sys.path 与原生库路径，宿主零污染。
            "run",
        ],
    )
    components.add_argument(
        "--package",
        help="组件包名（install / inspect / import 用；需与市场条目 id 一致或为本地包名）",
    )
    components.add_argument(
        "--name",
        help="组件显示名（import 本地包时用于登记；缺省取包内 component.json 的 name）",
    )
    components.add_argument(
        "--sha256",
        help="期望的包/制品 sha256 十六进制摘要（install 时用于校验来源，不匹配即拒绝）",
    )
    components.add_argument("--allow-unsigned", action="store_true", help="仅用于本地开发包")
    components.add_argument("--receipt-id", default="", help="revoke 用的已安装组件 host receipt id")
    components.add_argument("--reason", default="", help="revoke 的明确理由（必填）")
    components.add_argument("--actor", default="local-user", help="revoke 的操作者标识")
    components.add_argument("--apply", "--yes", action="store_true", help="执行破坏性操作（uninstall/rollback 需要）")
    components.add_argument("--recipe", default="", help="recipe JSON 路径（inspect-recipe / install-recipe）")
    components.add_argument(
        "--component-dir", default="",
        help="已装配组件的目录（run 用；需含 component.json + site-packages/ + entry.json）",
    )
    components.add_argument(
        "--payload", default="",
        help="传给组件入口的 JSON 字符串或 @文件路径（run 用；缺省为 {}）",
    )
    components.add_argument("--delivery-config", default="", help="按任务交付策略处理 run 返回的 JSON")
    components.add_argument(
        "--component-root", default="",
        help="组件安装根目录；留空用运行时默认位置",
    )
    components.add_argument(
        "--download", action="store_true",
        help=(
            "允许 install-recipe 联网下载构件。默认**不下载**（只做声明校验）——"
            "从上游拉字节必须显式确认，与卸载同一条「显式动作」纪律。"
        ),
    )
    # 浏览器内核清单（§15.16.7 的主界面数据源）。
    #
    # 只读：不启动浏览器、不联网、不写盘。GUI 与 CLI 共用同一份数据，
    # 避免界面自己再推导一遍「哪个可用」而与槽位判断漂移。
    kernels = sub.add_parser(
        "browser-kernels",
        help="列出可用的浏览器内核（内置 / 市场 / 本地导入）",
    )
    kernels.add_argument(
        "--json", dest="json_output", action="store_true", help="以 JSON 输出"
    )
    kernels.add_argument(
        "--local", action="append", default=[],
        help=(
            "本地导入的内核，格式 <路径> 或 <标签>=<路径>；可重复。"
            "本地内核**未经验证**，列表里会显式标注。"
        ),
    )
    kernels.add_argument(
        "--catalog", default="",
        help="市场 catalog.json 路径；留空则只列槽位里的内核（不读盘）",
    )

    # 条目 4：模型一律从上游下载。本命令**不托管也不校验模型字节**，
    # 只负责配置源、触发 PaddleX 自带下载器、并按能力口径复检。
    models = sub.add_parser("models", help="从上游下载 OCR 模型（本项目不托管模型）")
    models.add_argument(
        "action", choices=["probe", "download"],
        help="模型动作：probe=检测本地模型；download=按需下载",
    )
    models.add_argument("--source", default="", help="下载源：aistudio（默认）/ huggingface / modelscope / bos")
    models.add_argument("--cache-dir", default="", help="模型缓存目录；留空用运行时默认位置")
    models.add_argument("--json", dest="json_output", action="store_true", help="以 JSON 输出")
    runtime_verify = sub.add_parser("runtime-verify", help="验证便携运行时清单是否缺失或被篡改")
    runtime_verify.add_argument("--root", default=".", help="要校验的运行时根目录（默认当前目录）")
