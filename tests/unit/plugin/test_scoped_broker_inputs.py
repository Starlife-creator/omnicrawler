from __future__ import annotations

import base64
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnicrawler.plugins.plugin_broker import CapabilityError
from omnicrawler.plugins.plugin_subprocess_adapter import _build_broker


def test_file_source_broker_binds_only_the_selected_file_and_its_private_temp(tmp_path):
    supplied = tmp_path / "work"
    supplied.mkdir()
    approved = supplied / "approved.csv"
    approved.write_bytes(b"doi,title\n")
    other = supplied / "unselected.csv"
    other.write_bytes(b"not selected")
    session_temp = tmp_path / "session-temp"
    session_temp.mkdir()
    config = SimpleNamespace(
        workspace=supplied, root=tmp_path, section=lambda name: {
            "kind": "fixture", "file": "approved.csv",
        } if name == "source" else {},
    )
    with closing(_build_broker(
        permissions={"files:read", "temp:write"}, input_files=("*.csv",),
        config=config, state_store=None, run_id="", dataset_reader=None,
        network_client=None, temp_root=session_temp, plugin_id="fixture",
    )) as broker:
        loaded = broker.dispatch("files.read", {"path": str(approved.resolve())})
        assert base64.b64decode(loaded["content_b64"]) == b"doi,title\n"
        with pytest.raises(CapabilityError, match="input_files 白名单"):
            broker.dispatch("files.read", {"path": str(other.resolve())})
        scratch = broker.dispatch("temp.open", {"name": "paper"})
        assert Path(scratch["path"]).is_relative_to(session_temp)
