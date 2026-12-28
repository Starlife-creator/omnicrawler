"""数据交付域：research-package / backup / transform / convert / import-easyspider。"""

from __future__ import annotations

import argparse

from ...services.table_format_names import normalize_format_spec


def configure(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    current = sub.add_parser("current-dataset", help="从已保存的语义历史重建当前有效的本地数据集")
    current.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    current.add_argument("--output", "-o", default=None, help="输出目录（默认工作区下 current）")
    package = sub.add_parser("research-package", help="创建脱敏、带校验和的研究复现包")
    package.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    package.add_argument("--output", "-o", required=True, help="研究包输出路径（.zip）")
    package.add_argument(
        "--include-raw", action="store_true",
        help="同时打包原始响应（体积更大，但可离线复现）",
    )
    backup = sub.add_parser("backup", help="创建或恢复校验和备份")
    backup_sub = backup.add_subparsers(dest="backup_command", required=True)
    backup_create = backup_sub.add_parser("create")
    backup_create.add_argument("--config", "-c", required=True, help="任务配置文件路径（YAML）")
    backup_create.add_argument("--output", "-o", required=True, help="备份包输出路径（.zip）")
    backup_create.add_argument(
        "--include-raw", action="store_true",
        help="同时打包原始响应归档（体积更大，但可离线复现）",
    )
    backup_restore = backup_sub.add_parser("restore")
    backup_restore.add_argument("package", help="要还原的备份包路径")
    backup_restore.add_argument("--target", required=True, help="还原到的目标目录")
    transform_cmd = sub.add_parser(
        "transform",
        help="数据变换与后处理：--map 值级变换、--sort/--group-by/--agg 排序与分组聚合（--confirm 才写文件）",
    )
    transform_cmd.add_argument("source", help="源表格文件（如 CSV、JSONL 或 XLSX）")
    transform_cmd.add_argument("target", nargs="?", default=None, help="输出文件（--confirm 时必填）")
    transform_cmd.add_argument("--map", action="append", default=[], help="'列名 = 表达式'，可多次；结果追加到 {列名}_parsed 列")
    transform_cmd.add_argument("--transform-steps", default=None, help="旧步骤列表（JSON 数组或 @file），值级翻译为等价 --map")
    transform_cmd.add_argument("--sort", action="append", default=[], help="排序键 '列名[:asc|:desc]'，可多次；作用于**最终交付物**（空值恒排最后）")
    transform_cmd.add_argument("--group-by", action="append", default=[], help="分组键列名，可多次；配合 --agg 产出分组聚合表")
    transform_cmd.add_argument(
        "--agg",
        action="append",
        default=[],
        help="聚合项 '函数(列名)[:别名]'，可多次；函数: count/count_distinct/sum/avg/min/max",
    )
    transform_cmd.add_argument("--from", dest="src_format", default=None, help="显式源格式（如 csv 或 .csv），省略时按扩展名推断")
    transform_cmd.add_argument("--to", dest="dst_format", default=None, help="显式目标格式（如 jsonl 或 .jsonl），省略时按扩展名推断")
    transform_cmd.add_argument("--dry-run", action="store_true", help="预览：展示前 N 条新旧列对照，不写文件")
    transform_cmd.add_argument("--confirm", action="store_true", help="确认写入输出文件（默认不写）")
    transform_cmd.add_argument("--batch-size", type=int, default=1000, help="求值分批大小（默认 1000）")
    transform_cmd.add_argument("--max-records", type=int, default=None, help="最多处理记录数（默认全部）")
    transform_cmd.add_argument("--on-error", choices=["skip", "abort"], default="skip", help="单条解析/求值错误策略")
    transform_cmd.add_argument("--preview-limit", type=int, default=5, help="dry-run 预览条数")
    convert = sub.add_parser(
        "convert",
        help="P3-2 任意格式互转：CSV/JSONL/XLSX/Parquet/DuckDB 两两互转（不依赖 pipeline 重跑）",
    )
    convert.add_argument("--from", "-f", dest="src", required=True, help="源文件路径（按后缀或 --src-format 判定格式）")
    convert.add_argument("--to", "-t", dest="dst", required=True, help="目标文件路径")
    convert.add_argument(
        "--src-format", type=normalize_format_spec,
        help="显式源格式（如 csv 或 .csv；ndjson 同 jsonl，db 同 duckdb）",
    )
    convert.add_argument("--dst-format", type=normalize_format_spec, help="显式目标格式（格式名写法同 --src-format）")
    convert.add_argument("--flat", action="store_true", default=True, help="JSONL Reader 把 .data 嵌套展开为 flat 列（默认开）")
    convert.add_argument("--nested", action="store_true", help="JSONL Writer 按 pipeline 原始 records.jsonl 结构：{record_id, source_url, data:{...}, evidence:{...}}")
    convert.add_argument("--table", default="records", help="DuckDB 读写时使用的表名（默认 records）")
    convert.add_argument("--compression", default="zstd", help="Parquet 压缩（默认 zstd）")
    convert.add_argument("--output-dir", default=None, help="输出目录（默认与 --to 同目录）")
    convert.add_argument(
        "--on-conflict", choices=("overwrite", "rename", "skip", "error"), default=None,
        help="目标已存在时的策略：overwrite（默认）/rename/skip/error",
    )
    convert.add_argument(
        "--name-template", default=None,
        help="输出文件名模板，占位符 {name}{ext}{date}{time}{index}（默认 {name}{ext}）",
    )
    convert.add_argument("--preserve-timestamps", action="store_true", help="保留源文件的访问/修改时间")
    convert.add_argument("--preset", default=None, help="使用内置/文件中同名的具名配方")
    convert.add_argument("--preset-file", default=None, help="自定义 preset JSON 文件")
    convert.add_argument("--quiet", action="store_true", help="仅输出结果 JSON，不打印进度提示")
    # EasySpider 导入
    import_es = sub.add_parser("import-easyspider", help="将 EasySpider JSON 任务转换为 OmniCrawler YAML 配置")
    import_es.add_argument("json", help="EasySpider 任务 JSON 文件")
    import_es.add_argument("-o", "--output", help="输出 YAML 路径（默认 stdout）")
    import_es.add_argument("--ir", action="store_true", help="输出 Task IR JSON 而非 YAML")
    # P2-2：默认 stdout 是 YAML（不是 JSON）⇒ 显式标注并可切换，避免 agent 按 JSON 解析它
    import_es.add_argument(
        "--format", default="yaml", choices=("yaml", "json"),
        help="配置输出的 stdout 形态（默认 yaml；json 供机器消费。--ir 时不生效）",
    )
