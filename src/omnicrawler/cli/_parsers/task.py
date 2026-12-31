"""任务执行域：run/resume/validate/doctor/status/export/reprocess/sample/
control/preflight/recovery/plan/worker/capabilities/security-report/regression/
compare-runs/benchmark。"""

from __future__ import annotations

import argparse

from .templates import _FixtureArgument


class _RecoverySelector(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            setattr(namespace, "_recovery_repeated_" + self.dest, True)
        setattr(namespace, self.dest, values)


def configure(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    # 走查 R3.3：中文需求解析此前只有 GUI 可达；命令行的"用户要什么"这一层本该在这里。
    desire = sub.add_parser(
        "task",
        help="把一句中文需求编译成可审阅的任务设置（字段 / 范围 / 输出 / 当前不支持项）",
    )
    desire.add_argument("request", help="中文需求，例如「抓取 https://example.com 的标题和价格，输出 CSV」")
    desire.add_argument(
        "--fallback-url",
        default="",
        help="需求里没写 URL 时使用的地址",
    )
    for name, help_text in (("run", "启动或重新运行任务"), ("resume", "从中断队列继续")):
        item = sub.add_parser(name, help=help_text)
        item.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
        item.add_argument("--max-pages", type=int, help="本次最多抓取多少页（覆盖配置里的上限）")
        item.add_argument("--require-sample-match", action="store_true", help="只运行当前配置下已通过只读试跑的任务")
        item.add_argument("--progress", action="store_true", help="显示实时采集进度条")
        item.add_argument(
            "--strict", action="store_true",
            help="严格模式: 0 条有效记录时退出码为 1(默认向前兼容)",
        )
        if name == "resume":
            item.add_argument("--retry-failed", action="store_true", help="重试死信队列中的失败请求")
        else:
            item.add_argument("--retry-batch-from", metavar="RUN_ID",
                              help="对指定本地记录批次仅补跑失败输入；成功来源须可复验")
    validate = sub.add_parser("validate", help="校验配置")
    validate.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    doctor = sub.add_parser("doctor", help="检查配置、依赖和磁盘")
    doctor.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    status = sub.add_parser("status", help="查看断点库状态")
    status.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    status.add_argument("--format", default="json", choices=["json", "text"], help="输出格式 (json 用于脚本, text 人类可读)")
    status.add_argument("--working-run", metavar="RUN_ID", help="只读本次暂存记录的变更（不是交付）")
    status.add_argument("--working-cursor", metavar="STREAM:SEQ", help="续读上次工作视图游标")
    status.add_argument("--working-limit", type=int, metavar="COUNT", help="每次最多读取的变更数（1–256）")
    status.add_argument("--explain-run", metavar="RUN_ID", help="只读解释指定运行；默认只用本地计数事实")
    status.add_argument("--explain-ai", action="store_true", help="明确允许把脱敏后的事实交给已配置的模型排序解释")
    export = sub.add_parser("export", help="重新导出数据库结果")
    export.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    export.add_argument(
        "--run-id",
        help="只导出某次运行时，请使用该次运行回执中的 run_id。省略时，普通内置导出可能累计整个工作区的历史记录，"
             "包括中断前已保存的记录，不限于最近一次续跑；批次和扩展导出另有限制。",
    )
    export.add_argument("--retry-exporter", metavar="ID", help="只补导指定运行中先前失败的一项附加交付，不重新采集")
    delivery = sub.add_parser("delivery", help="生成并离线校验数据交付包")
    commands = delivery.add_subparsers(dest="delivery_action", required=True)
    for action, help_text in (("fact-grant", "预览或明确授权公开目录跨任务引用"),
                              ("fact-use", "核对授权并记录目标任务的字段引用"),
                              ("fact-refresh", "价格过期时预览或确认一次公开报价补采"),
                              ("fact-revoke", "撤销本机目录引用授权")):
        facts = commands.add_parser(action, help=help_text)
        facts.add_argument("-c", "--config", required=True, action=_FixtureArgument, help="来源目录任务 JSON")
        if action != "fact-revoke":
            facts.add_argument("--target", required=True, action=_FixtureArgument, help="目标目录任务 JSON")
        if action == "fact-grant":
            facts.add_argument("--field", required=True, action="append", help="字段=有效秒数，从原始观察时刻计算")
            facts.add_argument("--confirm-public", action=_FixtureArgument, help="明确确认可共享公开字段的预览摘要")
        else:
            facts.add_argument("--grant", required=True, action=_FixtureArgument, help="授权编号")
        if action == "fact-use":
            facts.add_argument("--supplement", nargs=2, metavar=("CONFIG", "GRANT"), action=_FixtureArgument,
                               help="用另一已完成目录任务的独立价格授权核对或补充价格")
        if action == "fact-refresh":
            facts.add_argument("--quote", required=True, action=_FixtureArgument, help="尚未运行的报价任务 JSON")
            facts.add_argument("--public-https", action="store_true", help="仅限获准的单个公开 HTTPS 报价，确认后才联网")
            facts.add_argument("--price-ttl", required=True, type=int, action=_FixtureArgument,
                               help="补采价格有效秒数，范围 1 到 3600")
            facts.add_argument("--confirm-public", action=_FixtureArgument, help="确认本次公开报价补采的预览摘要")
    recall = commands.add_parser("fact-recall", help="按发生更正的字段反查明确选定项目中引用该事实的记录与文件")
    recall.add_argument("-c", "--config", required=True, help="事实来源目录任务 JSON")
    recall.add_argument("--field", required=True, help="发生更正的字段名")
    recall.add_argument("--project", required=True, action="append", help="明确选定的消费项目任务 JSON，可重复")
    recall.add_argument("--output", help="可选：把本次召回报告写到尚未存在的新文件")
    verified = commands.add_parser("read-verified", help="按 SQLite 回执只读预览一份本机内置交付")
    verified.add_argument("--workspace", required=True, help="已有任务的工作区目录")
    verified.add_argument("--run-id", required=True, help="明确指定已成功运行的 ID")
    verified.add_argument("--format", choices=("jsonl", "csv"), help="选择已交付格式，默认优先 JSONL")
    verified.add_argument("--limit", type=int, default=20, help="预览条数（1–100），不跳过完整文件校验")
    create = commands.add_parser("create", help="从指定运行生成选定字段的离线交付包")
    create.add_argument("--config", "-c", required=True, help="已运行任务的 YAML 配置路径")
    create.add_argument("--run-id", required=True, help="要交付的已结束运行 ID")
    selection = create.add_mutually_exclusive_group(required=True)
    selection.add_argument("--field", action="append", help="选择一个原始顶层字段，可重复指定")
    selection.add_argument("--view", help="使用已保存的命名交付视图")
    create.add_argument("--view-dir", help="命名视图目录；默认使用运行工作区的 delivery_views")
    create.add_argument("--output", "-o", required=True, help="新交付 ZIP 的路径；不覆盖已有文件")
    page_md = commands.add_parser("page-markdown", help="把指定运行已产出记录的归档 HTML 正文离线导出为 Markdown")
    page_md.add_argument("--config", "-c", required=True, help="已运行任务的 YAML 配置")
    page_md.add_argument("--run-id", required=True, help="已结束的运行 ID")
    page_md.add_argument("--record-id", help="只导出此记录所属的来源页面；默认按页面去重")
    page_md.add_argument("--output", "-o", required=True, help="新的 .md 文件；不覆盖已有文件")
    page_md.add_argument("--retry-auto", action="store_true",
                         help="只重试本次运行待完成或失败的整页自动交付，并更新其回执；不重跑采集")
    view_save = commands.add_parser("view-save", help="保存可复用的字段与质量过滤条件")
    view_save.add_argument("definition", help="JSON 视图定义文件")
    view_save.add_argument("--view-dir", required=True, help="保存命名视图的目录")
    view_preview = commands.add_parser("view-preview", help="以同一过滤和投影规则预览命名视图")
    view_preview.add_argument("--config", "-c", required=True, help="已运行任务的 YAML 配置路径")
    view_preview.add_argument("--run-id", required=True, help="要预览的已结束运行 ID")
    view_preview.add_argument("--view", required=True, help="已保存的命名交付视图名称")
    view_preview.add_argument("--view-dir", help="命名视图目录；默认使用运行工作区的 delivery_views")
    view_preview.add_argument("--limit", type=int, default=20, help="最多显示的匹配记录数，默认 20")
    view_preview.add_argument("--offset", type=int, default=0, help="跳过的匹配记录数，默认 0")
    branches = commands.add_parser("branch-preview", help="用同一父运行的交付视图预览多个本地条件分支")
    branches.add_argument("--config", "-c", required=True, help="父运行的任务 YAML")
    branches.add_argument("--run-id", required=True, help="已成功父运行的 ID")
    branches.add_argument("--view", required=True, help="授权的命名交付视图")
    branches.add_argument("--view-dir", help="视图所在目录；默认使用任务工作区")
    branches.add_argument("--conditions", required=True, help="格式 1 的分支条件 JSON")
    materialize = commands.add_parser("branch-materialize", help="把已验证的本地条件分支持久化为独立子项目")
    materialize.add_argument("--config", "-c", required=True, help="父运行的任务 YAML")
    materialize.add_argument("--run-id", required=True, help="已成功父运行的 ID")
    materialize.add_argument("--view", required=True, help="授权的命名交付视图")
    materialize.add_argument("--view-dir", help="视图所在目录；默认使用任务工作区")
    materialize.add_argument("--conditions", required=True, help="格式 1 的分支条件 JSON")
    materialize.add_argument("--destination", required=True, help="创建持久子项目的目标目录（必须不存在）")
    refresh = commands.add_parser("branch-refresh", help="按持久分支子项目的最新运行重新计算该分支交付")
    refresh.add_argument("--config", "-c", required=True, help="分支子项目的任务 YAML")
    refresh.add_argument("--run-id", required=True, help="分支子项目已成功的运行 ID")
    routes = commands.add_parser("route-preview", help="按实体与口径对照两份已完成的本地交付，不执行换路")
    routes.add_argument("--config", "-c", required=True, help="原路线的任务 YAML")
    routes.add_argument("--run-id", required=True, help="原路线已结束运行的 ID")
    routes.add_argument("--against-config", required=True, help="候选路线的已保存 YAML")
    routes.add_argument("--against-run-id", required=True, help="候选路线已结束运行的 ID")
    routes.add_argument("--view", required=True, help="两侧共同采用的命名字段视图")
    routes.add_argument("--view-dir", help="视图目录；默认使用原任务工作区")
    routes.add_argument("--definition", required=True, help="实体键、字段与比较口径的 JSON")
    trend = commands.add_parser("trend-preview", help="对照同一交付视图中的两个日期窗口")
    trend.add_argument("--config", "-c", required=True, help="父运行的任务 YAML")
    trend.add_argument("--run-id", required=True, help="已成功父运行的 ID")
    trend.add_argument("--view", required=True, help="包含日期和实体键的命名视图")
    trend.add_argument("--view-dir", help="视图目录；默认使用任务工作区")
    trend.add_argument("--definition", required=True, help="格式 1 的对照条件 JSON")
    accept = commands.add_parser("column-accept", help="明确确认一条归档 JSON 的单个字段；不改原记录、不发布")
    show = commands.add_parser("column-show", help="只读核对并查看一条原始字段的已接受修订")
    share = commands.add_parser("column-share", help="从已确认修订单独分享一行指定字段（不改变原交付）")
    for command in (accept, show, share):
        command.add_argument("--config", "-c", required=True, help="原任务的配置文件")
        command.add_argument("--run-id", required=True, help="原运行 ID")
        command.add_argument("--record-id", required=True, help="要核对的单个记录 ID")
    accept.add_argument("--field", required=True, help="预演时的字段名")
    accept.add_argument("--json-path", required=True, help="预演时的单值 JSON 路径")
    accept.add_argument("--confirm", required=True, help="从该记录的预演候选复制 confirm_token，明确接受这一格")
    accept.add_argument("--reason", required=True, help="简短的非敏感确认原因，只保存摘要")
    for command in (show, share):
        command.add_argument("--revision", required=True, help="已接受的修订 ID")
    share.add_argument("--field", required=True, action="append", help="须选中修订字段；可重复选择原业务键")
    share.add_argument("-o", "--output", required=True, help="新数据 ZIP 的路径，不覆盖已有文件")
    tender = commands.add_parser("tender-review", help="核对法语公告文本的标段、前件与投标截止时间")
    tender.add_argument("recipe", help="本地公告材料和已选择的规则 JSON")
    tender.add_argument("--confirm", action=_FixtureArgument, help="确认预览返回的 confirm_sha256")
    tender.add_argument("--with-baseline", action="store_true", help="确认输出全部基线，含未选标段")
    tender.add_argument("--output", "-o", action=_FixtureArgument, help="另存为新的完整 JSON 快照")
    tender.add_argument("--previous-input", action=_FixtureArgument, help="上次已交付的公告清单")
    tender.add_argument("--previous-sha256", action=_FixtureArgument, help="上次成品摘要")
    tabular_revision = commands.add_parser("revision-table", help="离线核对两版本地整数 CSV；显式确认后另存完整更正")
    tabular_revision.add_argument("recipe", help="表格修订声明 JSON")
    tabular_revision.add_argument("--confirm", action=_FixtureArgument, help="本次预览返回的 confirm_sha256")
    tabular_revision.add_argument("--with-baseline", action="store_true", help="确认包括全部基线")
    tabular_revision.add_argument("--output", "-o", action=_FixtureArgument, help="已有目录下的新 JSON")

    revision = commands.add_parser("revision-preview", help="按显式前驱离线预览字段修订，不发布")
    revision.add_argument("fixture", help="格式 1 修订输入 JSON")
    revision.add_argument("--review-links", action="store_true",
                          help="仅复核两份来源材料的明示前件与行键，须配合 --materials；不合并、不发布")
    revision.add_argument("--materials", action=_FixtureArgument, help="可选：修订 ID 到本地相对材料路径的清单 JSON")
    snapshot = commands.add_parser("revision-export", help="核验材料并将基线及所选更正写入新 JSON 文件")
    snapshot.add_argument("fixture", help="已预览的修订输入 JSON")
    snapshot.add_argument("--materials", action=_FixtureArgument, required=True, help="本地材料清单")
    snapshot.add_argument("--input-sha256", action=_FixtureArgument, required=True, help="已核对的预览输入摘要")
    snapshot.add_argument("--previous-input", action=_FixtureArgument, help="续接时指定上次修订输入 JSON")
    snapshot.add_argument("--previous-sha256", action=_FixtureArgument, help="续接时指定上次导出回执的 sha256")
    snapshot.add_argument("--with-baseline", action="store_true", required=True,
                          help="确认输出全部基线，含未选中的记录和字段")
    snapshot.add_argument("--output", action=_FixtureArgument, required=True, help="新 JSON 文件，禁止覆盖")
    crossref = commands.add_parser("transfer-crossref", help="直接核对已保存的 Crossref 更新与原件响应，离线逐条复核")
    crossref.add_argument("--examples", required=True, action=_FixtureArgument, help="已标注的论文更正教学 JSON")
    crossref.add_argument("--examples-sha256", required=True, action=_FixtureArgument, help="已核准的教学文件摘要")
    for option, label in (("parents", "原件"), ("updates", "更新")):
        crossref.add_argument("--" + option, required=True, nargs=2, action="append", metavar=("JSON", "SHA256"),
                              help=f"本地{label} work-list 响应及其核准摘要，可重复")
    pairs = commands.add_parser("transfer-pairs", help="用已标注目标站样例识别更正字段，再检查独立的未标注事件对")
    pairs.add_argument("--auto-pair", action="store_true", help="按明确前件编号及作用范围配对待核文件中的 originals 和 updates")
    pairs.add_argument("--nested", action="store_true", help="从嵌套 JSON 学习编号与更正字段路径，自动配对原件和后件")
    for flag, label in (("examples", "源站教学样例"), ("calibration", "目标站标注材料"), ("holdout", "独立待核材料")):
        pairs.add_argument("--" + flag, required=True, action=_FixtureArgument, help=label + "的本地 JSON 路径")
        pairs.add_argument("--" + flag + "-sha256", required=True, action=_FixtureArgument, help=label + "的核准摘要")
    transfer = commands.add_parser("transfer-reference", help="用论文正反例核对直接更正方法，在 DILA 归档复核标段")
    transfer.add_argument("index", help="独立目标站的 DILA 回执索引，须有同目录 raw 归档")
    transfer.add_argument("--original", required=True, action=_FixtureArgument, help="原公告 IDWEB")
    transfer.add_argument("--lot", required=True, action=_FixtureArgument, help="目标技术标段，如 LOT-0002")
    transfer.add_argument("--index-sha256", required=True, action=_FixtureArgument, help="已核准的目标索引摘要")
    transfer.add_argument("--examples", required=True, action=_FixtureArgument, help="已标注的本地论文更正样例 JSON")
    transfer.add_argument("--examples-sha256", required=True, action=_FixtureArgument, help="已核准的论文样例摘要")
    lookup = commands.add_parser("tender-lookup", help="在已核准的本地 DILA 回执索引中反查直接更正候选")
    lookup.add_argument("index", help="已审核、同目录含 raw 归档的本地 JSON 索引")
    lookup.add_argument("--original", required=True, action=_FixtureArgument, help="原始公告 IDWEB")
    lookup.add_argument("--lot", required=True, action=_FixtureArgument, help="技术标段标识，如 LOT-0002")
    lookup.add_argument("--index-sha256", required=True, action=_FixtureArgument, help="已核准的索引文件摘要")
    verify = commands.add_parser(
        "verify",
        help="只离线核对 ZIP 内的记录与清单，不认证发布者",
        description="只核对交付 ZIP 内的记录与清单，不解压。不核对 ZIP 外的 CSV、XLSX 或摘要文件，也不认证发布者身份。",
    )
    verify.add_argument("bundle", help="需验证的 OmniCrawler 数据交付 ZIP")
    notification_preview = sub.add_parser("preview-notifications", help="离线对照两份通知规则；不会发通知")
    notification_preview.add_argument("fixture", help="包含 history、previous_policy、proposed_policy 的 JSON 文件")
    facets = sub.add_parser("result-facets", help="从同一结果快照统计并筛选质量状态")
    facets.add_argument("--config", "-c", required=True, help="用于定位运行数据库的 YAML 配置路径")
    facets.add_argument("--run-id", help="指定运行 ID；缺省取最近启动的一次")
    facets.add_argument("--status", choices=["valid", "review", "unassessed"], help="筛选通过、待复核或未评估的明细")
    facets.add_argument("--query", default="", help="对返回明细按文字筛选，不改变全量计数")
    facets.add_argument("--offset", type=int, default=0, help="要跳过的匹配记录数")
    facets.add_argument("--limit", type=int, default=100, help="返回的明细上限，默认 100")
    # ★ B4-1：记录全文检索（FTS5，零新依赖）。
    #
    # 放在 export 之后：它是「看结果」这一段里的动作，与 status / export / timeline 同组。
    #
    # ★ 不新增 `query` 子命令名：任务描述里提到的 `sdk.query()` 确实**不含**文本检索
    # （实测返回 `{"run": {...}, "security": ...}`），但本仓的 `query` 语义已经被
    # SDK 占用为「查最近一次运行的状态与结果」。新建一个同名 CLI 命令会让同一个词
    # 在 SDK 与 CLI 里指两件事 —— 本仓最在意的就是不为同一契约建立第二份手工真源。
    # 因此检索叫 `search`，与 SDK `query()` 各管各的、互不覆盖。
    search = sub.add_parser(
        "search",
        help="对已采集记录做全文检索（FTS5 · BM25 排序 · 零新依赖）",
    )
    search.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    search.add_argument(
        "--text", "-t", required=True,
        help="检索词（至少 3 个字符；trigram 分词器按 3 字符滑窗建索引，更短查询命中不到任何记录）",
    )
    search.add_argument("--run-id", help="只检索某次运行（见 status 输出）；缺省检索全部运行")
    search.add_argument("--limit", type=int, default=50, help="单页条数上限（1-1000，默认 50）")
    search.add_argument("--offset", type=int, default=0, help="分页偏移（默认 0）")
    reprocess = sub.add_parser(
        "reprocess",
        help="Re-run extraction, quality checks and export from raw archives without downloading again",
    )
    reprocess.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    reprocess.add_argument("--run-id", help="要重处理的运行 id（缺省最近一次）")
    reprocess.add_argument("--record-id", help="仅重算该记录所属归档响应，保留当前记录并生成复核候选")
    reprocess.add_argument("--preview-field", help="只读预演同源 JSON 的一个字段，须同时指定 --run-id、--record-id、--json-path")
    reprocess.add_argument("--json-path", help="预演字段在每个原始 JSON 条目内的单值路径；不落库、不导出")
    reprocess.add_argument("--selection", help="只读试算明确选区里的 JSON 缺失字段，不联网或修改")
    reprocess.add_argument("--missing-column", metavar="FIELD", help="只补一个缺失的新 JSON 列：按归档/获准在线/无授权分账，写独立列补丁与派生快照")
    reprocess.add_argument("--plan-only", action="store_true", help="与 --missing-column 合用：只报告来源分账，不读取归档、不联网、不写盘")
    reprocess.add_argument("--column-policy-config", action=_FixtureArgument, help="当前授权策略 YAML；省略沿用原任务配置")
    preflight = sub.add_parser("preflight", help="运行前检查依赖、磁盘、配置和资源估算")
    preflight.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    sample = sub.add_parser("sample", help="在独立工作区执行 1-10 页小样本试跑")
    sample.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    sample.add_argument("--pages", type=int, default=3, help="试跑页数（1-10，默认 3）")
    control = sub.add_parser("control", help="暂停、继续或请求安全停止正在运行的任务")
    control.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    control.add_argument(
        "action", choices=["status", "pause", "resume", "stop"],
        help="控制动作：status=查看；pause/resume=暂停/继续；stop=请求安全停止",
    )
    compare = sub.add_parser("compare-runs", help="对比两次运行的新增、删除和字段变化")
    compare.add_argument("--config", "-c", required=True, action=_FixtureArgument, help="任务配置文件路径")
    compare.add_argument("before_run", help="基线运行 id（见 status 输出）")
    compare.add_argument("after_run", help="对比目标运行 id")
    compare.add_argument("--field-ttl", action="append", metavar="FIELD=SECONDS", help="按已核验取回正文时间评估指定字段新鲜度，可重复；覆盖同名字段声明")
    compare.add_argument("--freshness-at", metavar="ISO_TIME", help="显式指定带时区的评估时刻；未给 --field-ttl 时使用字段 freshness_seconds 声明")
    compare.add_argument("--field-times", action="store_true", help="列出同源观测字段最近取回正文与条件核验的独立时间")
    compare.add_argument("--agenda-preview", action="store_true",
                         help="按原配置的任务规则只读预览延期后待查的修订议程，不执行或登记调度")
    compare.add_argument("--event-history", action=_FixtureArgument, metavar="FIELD",
                         help="只读回放单一本地 JSON 明示的事件阶段；按事件和标段双键核对 2–8 次连续观测，不发通知")
    compare.add_argument(
        "--output", "-o", help="把对比报告写到该路径（缺省只打印摘要）",
    )
    regression = sub.add_parser("regression", help="离线验证已保存的网页/API 回归样本")
    regression.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    capabilities = sub.add_parser("capabilities", help="分层检查当前任务所需的 Python、浏览器、OCR 和存储能力")
    capabilities.add_argument(
        "--mode", choices=["quick", "task", "deep"], default="quick",
        help="检查深度：quick=只查模块存在；task=按配置所需；deep=逐个导入验证",
    )
    capabilities.add_argument(
        "--require",
        action="append",
        default=[],
        metavar="FEATURE",
        help=(
            "task 模式需要的能力，可重复，名字与安装时的 extra 同名："
            "html/pdf/browser/selenium/async-http/ai/streams/distributed/scrapy/"
            "ocr-tesseract/ocr-paddle/crawl4ai/gui/security/storage/"
            "postgresql/search/document（历史别名 web、streams、storage-s3 等仍可用）"
        ),
    )
    capabilities.add_argument("--verify-imports", action="store_true", help="兼容选项：实际导入全部已安装模块（较慢）")
    capabilities.add_argument("--self-test", action="store_true", help="用生成样本离线运行 Tesseract 与 PaddleOCR（分钟级）")
    capabilities.add_argument("--portable-paths", action="store_true", help="把运行路径写成可移植占位符")
    security_report = sub.add_parser("security-report", help="汇总任务实际网络访问边界和安全例外")
    security_report.add_argument("--config", "-c", required=True, help="任务配置文件路径")
    recovery = sub.add_parser("recovery", help="查看并执行任务恢复中心操作")
    recovery.add_argument("--config", "-c", required=True, action=_RecoverySelector, help="任务配置文件路径（YAML）")
    recovery.add_argument(
        "action",
        choices=["overview", "failures", "coverage", "retry-discovery", "continue",
                 "retry-failed", "relogin", "reprocess", "rollback-config", "settle-ordered-stop"],
        help=(
            "要执行的恢复动作：overview=总览；failures=失败清单；coverage=覆盖缺口；"
            "retry-discovery=重试发现；continue=继续；retry-failed=重试死信；"
            "relogin=重新登录；reprocess=重处理；rollback-config=回滚配置"
        ),
    )
    recovery.add_argument("--run-id", action=_RecoverySelector, help="settle-ordered-stop / coverage / retry-discovery 的运行标识；continue 时仅核对指定原运行，不补跑")
    recovery.add_argument(
        "--independent-lists", action="append", type=int, nargs=2, metavar=("MAIN", "REFERENCE"),
        help="仅 coverage + --run-id：声明两份本地清单来源独立且非镜像，按 local_files 序号指定主清单和旁证（1 2 或 2 1）",
    )
    recovery.add_argument(
        "--check-all", action="append", type=int, nargs=2, metavar=("CLAIMS", "OBSERVATIONS"),
        help="仅 coverage + --run-id：按 local_files 序号核对已归档的有限全称命题和检查记录（1 2 或 2 1）",
    )
    recovery.add_argument(
        "--fewer-listed", action="append", type=int, nargs=2, metavar=("ROSTER", "OBSERVATIONS"),
        help="仅 coverage + --run-id：比较相邻年度名册内参与数是否减少，按 local_files 序号选名册与观察；不控制采集",
    )
    recovery.add_argument("--offset", type=int, help="failures / coverage 清单分页偏移，默认 0")
    recovery.add_argument("--limit", type=int, help="单次返回条目上限（分页用）")
    recovery.add_argument("--fingerprint", action="append", help="retry-failed 选择失败请求；retry-discovery 选择发现清单中的父请求；可重复")
    recovery.add_argument("--backup", help="rollback-config使用的已验证配置备份")
    recovery.add_argument("--apply", "--yes", action="store_true", help="执行破坏性操作（rollback-config 需要）")
    plan = sub.add_parser("plan", help="把任务编译为可解释、可校验哈希的执行计划")
    plan.add_argument("--config", "-c", required=True, action=_FixtureArgument, help="任务配置文件路径")
    plan.add_argument("--coverage-preview", action=_FixtureArgument, metavar="MANIFEST",
                      help="用一份本地清单离线预估单快照覆盖，仅输出到 stdout，不影响实际运行")
    plan.add_argument("--compare", help="与另一配置的计划进行字段级差异比较")
    plan.add_argument("--share-preview", action="append", metavar="CONFIG", help="与明确选中的其他任务预估匿名种子重合，不执行请求，可重复")
    plan.add_argument("--impact-run", metavar="RUN_ID", help="从已结束运行预估重算起点；需要 --compare")
    plan.add_argument("--revision-run", metavar="RUN_ID", help="核对当前暂停世代，只读预览目标变更；需要 --compare")
    plan.add_argument("--output", "-o", help="把执行计划写到该路径（缺省打印到 stdout）")
    worker = sub.add_parser("worker", help="启动或重新连接认证的独立本地Worker")
    worker.add_argument("--config", "-c", required=True, help="任务配置文件路径")
    worker.add_argument(
        "action", choices=["start", "status", "pause", "resume", "stop", "shutdown"],
        help=(
            "worker 动作：start=启动（不覆盖已有会话）；status=重连并查看状态；"
            "pause/resume/stop=控制运行；shutdown=关闭 worker 进程"
        ),
    )
    worker.add_argument("--session", help="会话标识（status/pause/resume/stop 时指定目标）")
    # 性能基准测试
    benchmark = sub.add_parser("benchmark", help="运行性能基准测试并对比历史基线")
    benchmark.add_argument("--config", "-c", required=True, help="跑分所用的 YAML 配置")
    benchmark.add_argument(
        "--profile", choices=["low", "standard", "high", "all"],
        default="all", help="测试用例 (默认: all)"
    )
    benchmark.add_argument("--output", "-o", default="bench_history.json",
                           help="基准历史 JSON 输出路径")
    benchmark.add_argument("--history", help="从已有历史 JSON 读取基线（默认使用 --output）")
    benchmark.add_argument("--regression-threshold", type=float, default=0.1,
                           help="吞吐量退化告警阈值（默认 0.1 = 10%%）")
