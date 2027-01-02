"""模板域：templates（含 list/recommend/render/validate/export-pack/import-pack/
inspect/diff/merge 子命令）。

选项 help 是 **agent 面的一部分**：`AGENTS.md` 写明「CLI 即 agent 面」，
agent 只能靠 `--help` 认识参数。`tools/gates/check_agent_surface_help.py`
守着这一点（基线只许降低不许上升）。
"""

from __future__ import annotations

import argparse


class _FixtureArgument(argparse.Action):
    """Keep ordinary last-value semantics, but retain ambiguity for explicit example checks."""

    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace,
                 values: object, option_string: str | None = None) -> None:
        marker = "_supplied_" + self.dest
        if getattr(namespace, marker, False) or not values:
            namespace._ambiguous_fixture = True
        setattr(namespace, marker, True)
        setattr(namespace, self.dest, values)


def configure(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    templates = sub.add_parser("templates", help="搜索、识别和生成采集模板")
    templates_sub = templates.add_subparsers(dest="templates_command", required=True)

    template_list = templates_sub.add_parser("list", help="列出内置和用户模板")
    template_list.add_argument("--query", "-q", default="", help="按名称/描述模糊搜索的关键词")
    template_list.add_argument("--category", default="", help="只列出该分类（如 news / ecommerce）")
    template_list.add_argument(
        "--tag", action="append", default=[], help="按标签过滤；可重复，多次出现为「或」关系"
    )
    template_list.add_argument(
        "--capability",
        action="append",
        default=[],
        help="按所需能力过滤（如 js_render / login）；可重复",
    )

    template_recommend = templates_sub.add_parser(
        "recommend", help="根据URL和页面证据推荐模板",
        epilog="使用 --example-rows 时，missing_columns 仅列出样例里找不到同名模板字段的列号（从 1 开始）。"
        "空列表不表示模板必需字段齐全，也不表示场景可以运行。",
    )
    template_recommend.add_argument("url", nargs="?", default="", help="目标网址（位置参数）；也可用 --url")
    template_recommend.add_argument(
        "--url", dest="url_option", default="", action=_FixtureArgument, help="目标网址（选项形式，与位置参数二选一）"
    )
    template_recommend.add_argument(
        "--header",
        action="append",
        default=[],
        metavar="NAME:VALUE",
        help="附加请求头，形如 Cookie:abc；可重复",
    )
    template_recommend.add_argument("--body-file", action=_FixtureArgument, help="页面 HTML 样本文件路径（离线推荐用）")
    template_recommend.add_argument("--json-file", action=_FixtureArgument, help="页面 JSON 响应样本文件路径")
    template_recommend.add_argument("--example-rows", action="append", metavar="FILE",
                                    help="仅按本地结果格式样例找内置场景方法；2–50 行 JSON，不是来源或已采记录")
    template_recommend.add_argument("--holdout-rows", action="append", metavar="FILE",
                                    help="与 --example-rows 同用：另给不同标识的完整真值、来源 URL 和本地 HTML/JSON 页面")
    template_recommend.add_argument("--limit", type=int, default=5, help="最多返回几条推荐（默认 5）")
    template_recommend.add_argument(
        "--request", default="", metavar="TEXT",
        help="与 --example-rows 合用：三行样例入口自己的需求文本；独立编译，不复制已有网址草稿",
    )
    template_recommend.add_argument(
        "--draft-out", dest="draft_out", default="", metavar="FILE",
        help="与 --example-rows 合用：用候选模板与样例列生成可编辑 YAML 草稿（不手填缺失字段）",
    )
    template_recommend.add_argument("--name", default="", help="草稿的 project.name/task_id（默认取草稿文件名）")
    template_recommend.add_argument("--workspace", default="", help="草稿的 workspace（默认草稿旁 <名>-work）")
    template_recommend.add_argument("--candidate", default="", help="候选不唯一时指定使用的模板 id")

    inventory = templates_sub.add_parser(
        "catalog-inventory", help="离线重数官方签名模板目录与固定样本声明；不安装、不执行",
    )
    inventory.add_argument("snapshot", help="本地官方签名目录；缺少包内样本声明时单列未知")

    scenario = templates_sub.add_parser(
        "scenario-preview", help="离线核对双签模板包的场景与精确依赖声明；不安装、不运行",
    )
    scenario.add_argument("snapshot", help="本地官方签名目录（含 catalog.json 和 catalog.json.sig）")
    scenario.add_argument("package", help="本地双签模板包目录（含 scenario.v1.json）")

    template_install = templates_sub.add_parser("install", help="从已签名市场安装模板到项目 templates_installed")
    template_install.add_argument("template_id", help="市场模板的完整 ID")
    template_install.add_argument("--config", "-c", help="项目配置；使用其市场源、信任设置与出口策略")
    template_install.add_argument("--catalog", default="", help="已配置的市场地址，或本地签名目录；多源时必填")
    template_install.add_argument("--expect-version", default="", help="可选：版本须与当前签名目录条目相同")

    template_launch = templates_sub.add_parser("run-local-verified", help="验签已安装的本地文件模板并启动一轮")
    template_launch.add_argument("template_id", help="市场模板的完整 ID")
    template_launch.add_argument("--catalog", required=True, help="本地官方签名目录")
    template_launch.add_argument("--expect-version", required=True, help="所选已安装模板的确切版本")
    template_launch.add_argument(
        "--set", action="append", default=[], metavar="NAME=VALUE",
        help="设置已验模板的一个变量，可重复；同名变量以最后一次为准",
    )
    template_launch.add_argument("--output", "-o", required=True, help="在当前项目新建任务 YAML，不覆盖")

    template_render = templates_sub.add_parser("render", help="填充模板变量并生成可运行配置")
    template_render.add_argument("template_id", help="模板 id（见 templates list）")
    template_render.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="设置一个模板变量，可重复；缺的变量按模板默认值填充",
    )
    template_render.add_argument("--output", "-o", required=True, help="生成的配置文件输出路径")
    template_render.add_argument("--force", action="store_true", help="输出文件已存在时覆盖")

    capture = templates_sub.add_parser(
        "capture", help="从已试跑的公开任务或正式交付的 REST 游标任务保存模板；历史结果不代表授权"
    )
    capture.add_argument("template_id", help="新模板的 id（会在用户模板目录创建）")
    capture.add_argument("--config", "-c", required=True, help="已试跑或正式交付的原任务配置")
    proof = capture.add_mutually_exclusive_group(required=True)
    proof.add_argument("--acceptance", help="sample 产生的 preflight_acceptance.json")
    proof.add_argument("--run-id", help="内置 REST GET/JSON 游标的完整正式运行；须重新绑定、授权和试跑")
    capture.add_argument("--parameters", help="参数名到 path/type/required/范围的 JSON 声明")
    capture.add_argument("--output", "-o", required=True, help="模板包输出路径")
    capture.add_argument("--force", action="store_true", help="输出已存在时覆盖")

    template_validate = templates_sub.add_parser("validate", help="离线检查模板元数据和配置契约")
    template_validate.add_argument(
        "--include-legacy", action="store_true", help="同时校验旧版（legacy）模板"
    )

    fixture_check = templates_sub.add_parser(
        "verify-fixture", help="离线复验固定HTML/JSON样本；失败暂离默认推荐"
    )
    fixture_check.add_argument("template_id", help="要复验的模板 id")
    fixture_check.add_argument("--url", required=True, help="样本对应的请求网址")
    fixture_check.add_argument("--body-file", required=True, help="保存的 HTML/JSON 响应样本文件")
    fixture_check.add_argument(
        "--expected", required=True, help="非空原始提取记录JSON列表"
    )
    fixture_check.add_argument(
        "--set", action="append", default=[], metavar="NAME=VALUE",
        help="复验时覆盖的模板变量，可重复",
    )

    fixture_history = templates_sub.add_parser(
        "verification-history", help="查看模板复验成功、失败及历史版本"
    )
    fixture_history.add_argument("template_id", help="要查看历史记录的模板 id")

    template_export = templates_sub.add_parser("export-pack", help="导出可校验的模板包")
    template_export.add_argument("template_id", nargs="+", help="要导出的模板 id；可一次给多个")
    template_export.add_argument("--output", "-o", required=True, help="模板包输出路径")

    template_import = templates_sub.add_parser("import-pack", help="安全导入模板包到用户目录")
    template_import.add_argument("pack", help="要导入的模板包文件路径")
    template_import.add_argument("--target", required=True, help="导入到的目标目录")
    template_import.add_argument(
        "--overwrite", action="store_true", help="目标已存在同名模板时覆盖"
    )

    template_inspect = templates_sub.add_parser("inspect", help="安全探测公开网址并自动推荐模板")
    template_inspect.add_argument("url", help="要探测的公开网址")
    template_inspect.add_argument(
        "--timeout", type=float, default=20.0, help="单次请求超时秒数（默认 20）"
    )

    template_diff = templates_sub.add_parser("diff", help="对比两个模板版本的字段级变化")
    template_diff.add_argument("before", help="旧版模板 id 或路径")
    template_diff.add_argument("after", help="新版模板 id 或路径")

    template_merge = templates_sub.add_parser("merge", help="三方合并模板升级并保留用户自定义项")
    template_merge.add_argument("base", help="用户最初采用的模板")
    template_merge.add_argument("user", help="当前用户配置")
    template_merge.add_argument("update", help="新版模板")
    template_merge.add_argument("--output", "-o", required=True, help="合并结果输出路径")
    template_merge.add_argument("--force", action="store_true", help="输出已存在时覆盖")
