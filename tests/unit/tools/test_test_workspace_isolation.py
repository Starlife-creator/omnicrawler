"""Unit tests must not clean or reuse the checkout's real workspace."""
from pathlib import Path

from omnicrawler.core.config import AppConfig
from tests.unit.conftest import _unit_workspace


def test_checkout_work_redirect_preserves_existing_files(tmp_path):
    work = tmp_path / "checkout" / "work"
    work.mkdir(parents=True)
    sentinel = work / "local-only.sqlite3"
    sentinel.write_bytes(b"do not delete")
    different = tmp_path / "different-config" / "work"
    one, two = tmp_path / "test1", tmp_path / "test2"
    assert _unit_workspace(work, work, one) == one
    assert _unit_workspace(work / "nested", work, two) == two / "nested"
    assert _unit_workspace(different, work, one) == different
    assert not one.exists() and not two.exists()
    assert list(work.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"do not delete"


def test_checkout_relative_app_config_uses_this_cases_temporary_directory(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    raw = {"project": {"workspace": "work/subcase"}}
    config = AppConfig(repo / "example.yaml", repo, raw, repo / "work" / "subcase")
    assert config.workspace == tmp_path / "unit-workspace" / "subcase"
    assert config.raw == raw
    assert not config.workspace.exists()
