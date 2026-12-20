"""抽取与智能采集域：field-suggest / record-actions / api-discover / timeline /
replay / auto-analyze / c4a-fetch / visual-select /
gen-templates。"""

from __future__ import annotations

import argparse


def configure(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    analysis = sub.add_parser("analyze-archive", help="分析明确选择且哈希已验证的交付文档，生成可回链报告")
    analysis.add_argument("--manifest", required=True, help="交付文档清单 JSON（含哈希，用于校验）")
    analysis.add_argument("--output", "-o", required=True, help="分析报告的 JSON 输出路径")
    analysis.add_argument("--ai-config", help="可选 AI 配置；默认完全本地")
    analysis.add_argument("--ai", action="store_true", help="显式发送选定证据片段，按隐私和预算分析")
    repair = sub.add_parser("repair", help="用独立本地快照比较、应用、观察或回滚提取候选")
    repair.add_argument(
        "action", choices=("preview", "replay", "apply", "observe", "rollback", "close"),
        help=(
            "修复动作：preview=预览差异；apply=应用；observe=观察； "
            "rollback=只恢复本次修复前的任务配置，不会撤回既有采集记录或交付文件。 "
            "需要新交付时，请核对恢复后的配置并重新运行任务；close=结案已稳定修复"
        ),
    )
    repair.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    repair.add_argument("--evidence", help="明确选择的格式 1 本地快照 JSON")
    repair.add_argument("--candidate", help="本地规则草案 JSON，不接受自评分")
    repair.add_argument("--from-preview", help="只读复跑时使用的 AI 预览 JSON")
    repair.add_argument("--candidate-id", help="在该预览中明确选定的候选编号")
    repair.add_argument("--review-deadline", nargs="?", const="", metavar="ANNOTATION",
                        help="仅 preview：无文件展示待填的单字段纠正，带文件本地核对；仍须另加 --generate 才请求 AI")
    repair.add_argument("--generate", action="store_true", help="显式使用配置的 AI 生成候选，仅发送训练快照")
    repair.add_argument("--max-rounds", type=int, default=1, help="AI 请求上限，1–3；缺证据不应用")
    xml_review = sub.add_parser("xml-review", help="无模型双版本 XML 复核：查看/四意图/撤回/导出有效 XML")
    xml_review.add_argument("action", choices=("show", "cell", "batch", "candidate", "rule", "revoke", "export"),
                            help="show=查看状态；cell=仅改单格；batch=冻结成员批量；candidate=只存候选；rule=长期规则；revoke=撤回操作；export=导出有效 XML")
    xml_review.add_argument("--db", required=True, help="工作区 state.sqlite3 路径")
    xml_review.add_argument("--old-xml", required=True, help="同项目旧版本 XML")
    xml_review.add_argument("--new-xml", required=True, help="同项目新版本 XML")
    xml_review.add_argument("--record-id", default="", help="单格/候选/规则目标记录 id")
    xml_review.add_argument("--field", default="", help="目标 XML 字段")
    xml_review.add_argument("--value", default="", help="新值或规则值")
    xml_review.add_argument("--targets", nargs="*", default=(), help="冻结批量成员 record id；不随后续公告扩张")
    xml_review.add_argument("--op-id", default="", help="幂等操作 id；缺省由 CLI 生成")
    xml_review.add_argument("--target-op", default="", help="撤回目标 event_id")
    xml_review.add_argument("--actor", default="cli-user", help="操作者标识")
    xml_review.add_argument("--reason", default="", help="操作理由")
    xml_review.add_argument("--output", "-o", default="", help="export 的目标 XML 路径")
    field_suggest = sub.add_parser("field-suggest", help="从保存的 HTML 自动推荐稳定字段选择器")
    field_suggest.add_argument("html", help="已保存的 HTML 文件路径（要从中推荐选择器）")
    field_suggest.add_argument("--limit", type=int, default=100, help="最多返回多少个候选字段（默认 100）")
    field_suggest.add_argument("--output", "-o", help="推荐结果的 JSON 输出路径（缺省打印到 stdout）")
    recorder = sub.add_parser(
        "record-actions",
        help="打开浏览器并录制点击、输入与滚动操作（同时保存登录态，供 run 复用）",
    )
    recorder.add_argument(
        "--no-save-session",
        action="store_true",
        help="只录动作、不保存登录态（默认会保存，供 run 直接复用会话）",
    )
    recorder.add_argument("url", help="要打开并录制的起始网址")
    recorder.add_argument("--output", "-o", required=True, help="录制结果的 JSON 输出路径")
    recorder.add_argument("--timeout", type=int, default=300, help="录制会话超时秒数（默认 300）")
    api = sub.add_parser("api-discover", help="从浏览器 API 捕获 JSON 生成 REST 模板")
    api.add_argument("input", help="浏览器 API 捕获文件（HAR 或抓包 JSON）")
    api.add_argument("--output", "-o", required=True, help="生成的 REST 模板输出路径")
    timeline = sub.add_parser("timeline", help="查看证据胶囊时间线（run 内提取动作序列）")
    timeline.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    timeline.add_argument("--run", default="", help="run_id；省略时列出全部 run 的胶囊统计")
    timeline.add_argument("--capsule-dir", default=None, help="胶囊日志目录（默认 <workspace>/capsules）")
    timeline.add_argument("--limit", type=int, default=50, help="时间线条目上限")
    replay_cmd = sub.add_parser("replay", help="基于胶囊 + 归档 raw 限定重放字段提取")
    replay_cmd.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    replay_cmd.add_argument("--run", required=True, help="run_id")
    replay_cmd.add_argument("--field", required=True, help="要重放的字段名")
    replay_cmd.add_argument("--record-index", type=int, help="响应内的记录序号，从1开始")
    replay_cmd.add_argument("--response-id", type=int, help="选择历史响应ID")
    replay_cmd.add_argument("--capsule-id", help="选择时间线中的具体胶囊ID")
    replay_cmd.add_argument("--stage", default="extract", help="胶囊阶段（默认 extract）")
    replay_cmd.add_argument("--capsule-dir", default=None, help="胶囊日志目录（默认 <workspace>/capsules）")
    replay_cmd.add_argument("--timeout", type=float, default=10.0, help="重放子进程超时秒数")
    # 可视化选择器
    visual_sel = sub.add_parser("visual-select", help="启动浏览器可视化元素选择器 WebSocket 服务")
    visual_sel.add_argument("--port", type=int, default=8084, help="WebSocket 端口（默认 8084）")
    visual_sel.add_argument("--output", "-o", help="自动写入的 YAML 配置路径")
    # 智能爬虫
    auto_crawl = sub.add_parser("auto-analyze", help="智能分析页面结构，自动推断字段和分页")
    auto_crawl.add_argument("input", help="HTML 文件路径 或 URL")
    auto_crawl.add_argument("-o", "--output", help="输出 YAML 配置路径")
    auto_crawl.add_argument("--url", help="页面原始 URL")
    auto_crawl.add_argument("--request", help="中文需求；保留页数、字段、多值及输出格式，不支持项明确拒绝")
    auto_crawl.add_argument(
        "--always-browser",
        action="store_true",
        help="即使静态 HTML 已足以生成配置，也强制运行期用浏览器抓取（逃生阀）",
    )
    auto_crawl.add_argument(
        "--item-path",
        help="显式指定 JSON 记录路径（如 $.results[*]），跳过自动打分；只对 JSON 载荷生效",
    )
    c4a = sub.add_parser("c4a-fetch", help="使用 Crawl4AI 进行轻量 JS 渲染抓取")
    c4a.add_argument("url", help="目标 URL")
    c4a.add_argument("--stealth", action="store_true", help="请求 undetected 模式（受控桥接不支持，会报错）")
    c4a.add_argument("--extract", help="CSS 提取 schema JSON 文件")
    c4a.add_argument("-o", "--output", help="输出 JSON 文件路径")
    # Apify 模板生成
    tmpl_gen = sub.add_parser("gen-templates", help="根据 Apify 130+ 平台知识生成站点模板")
    tmpl_gen.add_argument("--list", action="store_true", help="列出所有已知平台")
    tmpl_gen.add_argument("--generate", metavar="PLATFORM", help="生成指定平台模板")
    tmpl_gen.add_argument("--all", metavar="DIR", help="生成所有平台模板到目录")
