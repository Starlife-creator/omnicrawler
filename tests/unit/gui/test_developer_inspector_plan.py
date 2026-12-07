from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from omnicrawler.gui.core.config_serializer import from_yaml
from omnicrawler.gui.i18n import _
from omnicrawler.gui.views.developer_inspector import DeveloperInspector


def test_plan_shows_local_inputs_and_advanced_export_format(tmp_path: Path, qapp) -> None:
    config = from_yaml("""
source:
  kind: file
  local_files: [report-a.json, report-b.json]
crawl:
  same_host: false
extract:
  mode: json
outputs:
  jsonl: true
  csv: false
  xlsx: false
  parquet: true
""")
    inspection = DeveloperInspector(config, tmp_path)
    try:
        plan = inspection._plan_tree
        rows = {plan.topLevelItem(i).text(0): plan.topLevelItem(i).text(1)
                for i in range(plan.topLevelItemCount())}
        assert rows[_("入口数量")] == "2"
        assert rows[_("抽取模式")] == "json"
        assert rows[_("同源限制")] == inspection._truthy(False)
        assert rows[_("导出格式")] == "jsonl, parquet"
    finally:
        inspection.close()
