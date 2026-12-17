"""An explicitly confirmed digital-PDF task remains valid after a desktop YAML round trip."""

import pytest
import yaml

from omnicrawler.core import credentials
from omnicrawler.core.config import ConfigParseError, load_config
from omnicrawler.gui.core import config_model, config_serializer


def _spec(*, confirmed, skip_ocr, backend, component=None):
    pdf = {
        "enabled": True,
        "main_records": "pages",
        "project_config": "pdf-project.yaml",
        "skip_ocr": skip_ocr,
    }
    if confirmed:
        pdf["require_confirmed_generation"] = True
    if backend != "":
        pdf["ocr_backend"] = backend
    if component is not None:
        pdf["ocr_component"] = component
    return yaml.safe_dump({
        "project": {"name": "owned-pdf", "root": ".", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://example.invalid/"]},
        "download": {"enabled": True, "extensions": [".pdf"]},
        "processors": {"pdf": pdf},
        "outputs": {"jsonl": True},
    })


def test_confirmed_pdf_never_roundtrips_to_valid_core_none(tmp_path, monkeypatch):
    def deny_secret(*_args, **_kwargs):
        raise AssertionError("test must not touch a secrets provider")

    class NoSecrets:
        set = deny_secret

    monkeypatch.setattr(config_serializer, "SecretsStore", NoSecrets)
    monkeypatch.setattr(credentials, "get_secret", deny_secret)
    monkeypatch.setattr(config_model, "_user_agent", lambda _suffix: "OwnedTest")
    monkeypatch.setattr(config_serializer, "user_agent", lambda _suffix: "OwnedTest")

    task = tmp_path / "owned-task.yaml"
    pdf_config = tmp_path / "pdf-project.yaml"
    pdf_config.write_text("owned_stub: true\n", encoding="utf-8")

    def roundtrip(raw):
        gui = config_serializer.from_yaml(raw)
        return config_serializer.to_yaml(gui, include_generated_header=False)

    for backend in ("none", "", "NoNe", None):
        raw = _spec(confirmed=True, skip_ocr=True, backend=backend)
        assert load_config(task, yaml_text=raw).section("processors")["pdf"]["skip_ocr"] is True
        saved = roundtrip(raw)
        confirmed = load_config(task, yaml_text=saved).section("processors")["pdf"]
        assert confirmed["require_confirmed_generation"] is True
        assert confirmed["skip_ocr"] is True
        assert confirmed["ocr_backend"] == "none"
        assert confirmed["project_config"] == "pdf-project.yaml"
        assert confirmed["main_records"] == "pages"

    # An unrelated GUI save must not convert invalid declarations into an approved mode.
    for skip, backend, component in (
        ("true", "none", None),
        (True, "paddle", None),
        (True, "none", "synthetic-ocr"),
    ):
        raw = _spec(confirmed=True, skip_ocr=skip, backend=backend, component=component)
        for candidate in (raw, roundtrip(raw)):
            with pytest.raises(ConfigParseError, match="processors\\.pdf\\.(skip_ocr|ocr_backend)"):
                load_config(task, yaml_text=candidate)

    for backend in ("none", "auto", "paddle", "tesseract"):
        raw = _spec(confirmed=False, skip_ocr=False, backend=backend)
        saved = yaml.safe_load(roundtrip(raw))["processors"]["pdf"]
        assert saved["skip_ocr"] is False and saved["ocr_backend"] == backend
        assert "require_confirmed_generation" not in saved
