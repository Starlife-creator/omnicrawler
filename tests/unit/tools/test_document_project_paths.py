from pathlib import Path

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.services import document_facade


def test_explicit_host_project_and_path_bounds(tmp_path, monkeypatch):
    root = tmp_path / "project"; root.mkdir()
    f = root / "project.yaml"
    def configure(path, *, enabled=True, external=False):
        f.write_text(yaml.safe_dump({"source":{"seeds":["https://example.invalid/"]}, "project":{"root":str(root)}, "plugins":{"paths":[str(path)],
            "allow_external_paths":external,"enabled_market_plugins":["document-workbench"] if enabled else []}}))
        return load_config(f)
    package=root/"extras"/"creator"/"document-workbench"/"1.2.1"
    package.mkdir(parents=True)
    entry=package/"plugin.py"
    entry.write_text("pass")
    (package/"package.manifest.json").write_text('{"package_id":"document-workbench"}')
    monkeypatch.delenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OMNICRAWL_PDF_PLUGIN_DIR",raising=False)
    for relative in ("extras",str(entry.relative_to(root))):
        with document_facade.document_project(configure(relative)):
            assert document_facade._plugin_dir()==package
            with pytest.raises(RuntimeError,match="签名"):
                document_facade.require_document()  # discovery does not grant execution
    with document_facade.document_project(configure("extras",enabled=False)):
        assert document_facade._plugin_dir() is None
    other=tmp_path/"other"/"document-workbench"
    other.mkdir(parents=True)
    (other/"plugin.py").write_text("pass")
    with document_facade.document_project(configure(other)):
        assert document_facade._plugin_dir() is None
    with document_facade.document_project(configure(other,external=True)):
        assert document_facade._plugin_dir()==other
