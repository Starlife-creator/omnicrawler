"""The host owns CLI format spelling; the document plugin owns conversion and suffix detection."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from omnicrawler import cli
from omnicrawler.services import document_facade


@pytest.mark.parametrize(("flags", "expected"), [
    (["--src-format", " .nDJSON ", "--dst-format", "DB"], (".jsonl", ".duckdb")),
    (["--src-format", "csv", "--dst-format", ".NdJsOn"], (".csv", ".jsonl")),
    (["--src-format", "DOCX", "--dst-format", ".md"], (".docx", ".md")),
    ([], (None, None)),
])
def test_format_overrides_at_document_plugin_boundary(capsys, monkeypatch, flags, expected):
    calls = []

    def convert(source, target, **kwargs):
        calls.append((source, target, kwargs))
        return SimpleNamespace(
            source_format=kwargs["src_format"], target_format=kwargs["dst_format"],
            rows=0, columns=[], warnings=[], issues=[], output_path=None, status="completed", extra={},
        )

    monkeypatch.setattr(document_facade, "convertx_module", lambda: SimpleNamespace())
    monkeypatch.setattr(document_facade, "convert_with_preset", convert)
    cli.main(["convert", "--from", "source", "--to", "delivery", "--nested", "--quiet", *flags])
    output = json.loads(capsys.readouterr().out)
    assert (output["source_format"], output["target_format"]) == expected
    (source, target, options), = calls
    assert (source, target) == ("source", "delivery")
    if expected[1] == ".jsonl":
        # The plugin looks up writer options by format; aliases must select the same --nested setting.
        assert options["options"]["writer_jsonl"]["nested"] is True
