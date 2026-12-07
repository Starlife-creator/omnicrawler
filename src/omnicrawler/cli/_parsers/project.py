"""项目生命周期域：init / wizard / migrate / cleanup。"""

from __future__ import annotations

import argparse


def configure(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    init = sub.add_parser("init", help="复制一个可编辑的项目配置")
    init.add_argument("name", help="项目名（用作配置文件名与默认输出目录）")
    init.add_argument(
        "--template", default="generic/single_page",
        help="使用的模板 id（见 templates list；缺省 generic/single_page）",
    )
    init.add_argument("--output", default="configs", help="配置输出目录（默认 configs）")
    wizard = sub.add_parser("wizard", help="交互生成基础配置")
    wizard.add_argument("--output", default="configs/new_project.yaml", help="生成的配置输出路径")
    migrate = sub.add_parser("migrate", help="把旧配置安全迁移为当前版本")
    migrate.add_argument("--config", "-c", required=True, help="待迁移的旧版配置文件")
    migrate.add_argument("--output", "-o", required=True, help="迁移结果的输出路径")
    migrate.add_argument("--force", action="store_true", help="允许覆盖已有的输出文件，但不能覆盖原配置")
    cleanup = sub.add_parser("cleanup", help="预览或执行配置的数据保留策略")
    cleanup.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    cleanup.add_argument("--apply", action="store_true", help="实际删除；省略时只输出计划")
    tutorial = sub.add_parser(
        "tutorial",
        help="查看 10 步上手教程；可按步骤生成离线练习工作区"
    )
    tutorial.add_argument(
        "--step", type=int, default=0,
        help="查看某一节（1-10）；省略则列出全部 10 步",
    )
    tutorial.add_argument(
        "--workspace", default="",
        help=
        "为该步骤生成离线练习工作区（不需要网络）；省略则只打印教程内容",
    )
