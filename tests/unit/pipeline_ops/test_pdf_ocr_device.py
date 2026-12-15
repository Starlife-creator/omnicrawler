from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline_ops.pdf_integration import _resolve_pdf_project
from omnicrawler.pipeline_ops.preflight import run_preflight
from omnicrawler.services import document_facade


@pytest.mark.parametrize(("ocr", "skip", "blocked"), [
    ({"backend": "tesseract", "device": "gpu:0"}, False, True),
    ({"backend": "tesseract", "device": "GPU"}, False, True),
    ({"backend": "tesseract", "device": "cpu"}, False, False),
    ({"backend": "tesseract"}, False, False),
    ({"backend": "tesseract", "device": "gpu"}, True, False),
    ({"backend": "none", "device": "gpu"}, False, False),
    ({"backend": "paddle", "device": "gpu"}, False, False),
])
def test_explicit_unleased_tesseract_gpu_is_consistent_at_both_host_entries(
    tmp_path: Path, monkeypatch, ocr, skip, blocked
):
    task = tmp_path / "task.yaml"
    workbench = tmp_path / "document.yaml"
    workbench.write_text("placeholder: fixture-only", encoding="utf-8")
    task.write_text(f"""
project: {{name: sample, root: ".", workspace: work}}
source: {{kind: file, local_files: [document.yaml]}}
egress: {{enabled: false}}
processors:
  pdf: {{enabled: true, project_config: document.yaml, skip_ocr: {str(skip).lower()}}}
""", encoding="utf-8")
    cfg = load_config(task)
    monkeypatch.setattr(document_facade, "load_pdf_config",
                        Mock(return_value=SimpleNamespace(input_dir=tmp_path, ocr=ocr)))
    create = Mock(side_effect=AssertionError("must not generate a new project"))
    monkeypatch.setattr(document_facade, "create_project_config", create)
    device = [check for check in run_preflight(cfg)["checks"] if check["code"] == "ocr_device"]
    assert _resolve_pdf_project(cfg) == (workbench, False, tmp_path)  # The editor can still open it to correct the setting.
    if blocked:
        assert len(device) == 1 and device[0]["status"] == "error" and "GPU" in device[0]["message"]
        with pytest.raises(ValueError, match="不会静默改用 CPU"):
            _resolve_pdf_project(cfg, check_ocr_device=True)
    else:
        assert not device
        assert _resolve_pdf_project(cfg, check_ocr_device=True) == (workbench, False, tmp_path)
    create.assert_not_called()


def test_leased_device_is_not_reinterpreted_by_local_route():
    from omnicrawler.pipeline_ops.pdf_integration import validate_local_ocr_device

    validate_local_ocr_device({"backend": "tesseract", "device": "gpu",
                               "component": "fixture-licensed-route"})
