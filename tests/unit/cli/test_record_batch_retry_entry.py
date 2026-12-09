"""The explicit retry entry does not mutate ordinary resume semantics."""
import pytest

from omnicrawler.cli._main import build_parser
from omnicrawler.commands.run_task import execute


def test_retry_batch_from_only_exists_on_run():
    parser = build_parser()
    args = parser.parse_args(["run", "-c", "task.json", "--retry-batch-from", "prior-run"])
    assert args.retry_batch_from == "prior-run"
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["resume", "-c", "task.json", "--retry-batch-from", "prior-run"])
    assert exc.value.code == 2


@pytest.mark.parametrize("command,options", [
    ("resume", {}),
    ("run", {"retry_failed": True}),
    ("run", {"max_pages": 1}),
])
def test_completed_input_selection_cannot_be_overridden(command, options):
    with pytest.raises(ValueError, match="--retry-batch-from"):
        execute("not-read.json", command, retry_batch_from="prior-run", **options)



def test_batch_configuration_requires_explicit_local_files(tmp_path):
    from omnicrawler.core.config import load_config
    from omnicrawler.core.errors import ConfigParseError

    task = tmp_path / "task.yaml"
    task.write_text(
        "project: {name: test, workspace: work}\n"
        "source: {kind: file, seeds: ['https://example.invalid/remote.xml']}\n"
        "extract: {mode: xml-to-records, plugin_batch: {version: 1, producer: xml-to-records, dataset: xml-rows}}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigParseError, match=r"extract\.plugin_batch .*source\.local_files"):
        load_config(task)
