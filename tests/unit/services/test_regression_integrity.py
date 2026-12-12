import copy
import gzip
import json

import pytest

from omnicrawler.core.config import DEFAULTS, AppConfig
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.extraction.extractors import HTMLProcessor
from omnicrawler.services.regression_library import RegressionLibrary, verify_regression_fixtures


def setup_fixture(tmp_path):
    raw = copy.deepcopy(DEFAULTS)
    raw["extract"] = {"mode": "html", "fields": {"title": {"selector": "h1"}}}
    config = AppConfig(tmp_path / "task.yaml", tmp_path, raw, tmp_path / "work")
    response = FetchResult(CrawlRequest("https://example.org"), "https://example.org", 200,
                           {"content-type": "text/html"}, b"<h1>Right</h1><h2>Wrong</h2>", 0.1)
    return config, response


def test_empty_regression_is_not_verified(tmp_path):
    config, _ = setup_fixture(tmp_path)
    assert not verify_regression_fixtures(config)["ok"]


def test_saved_body_digest_is_enforced(tmp_path):
    config, response = setup_fixture(tmp_path)
    library = RegressionLibrary(config)
    manifest = library.capture(response, records=1, processor="html")
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    (library.directory / metadata["body"]).write_bytes(gzip.compress(b"modified"))
    with pytest.raises(ValueError, match="hash"):
        library.load()


def test_same_count_wrong_values_fail_and_baseline_is_not_auto_replaced(tmp_path):
    config, response = setup_fixture(tmp_path)
    library = RegressionLibrary(config)
    expected = HTMLProcessor(config).process(response).records
    assert expected and expected[0].data["title"] == "Right"
    path = library.capture(response, records=expected, processor="html")
    before = path.read_bytes()
    assert verify_regression_fixtures(config)["ok"]
    config.raw["extract"]["fields"]["title"]["selector"] = "h2"
    assert not verify_regression_fixtures(config)["ok"]
    library.capture(response, records=HTMLProcessor(config).process(response).records, processor="html")
    assert path.read_bytes() == before
    assert not verify_regression_fixtures(config)["ok"]


def test_count_only_legacy_baseline_is_explicitly_unverified(tmp_path):
    config, response = setup_fixture(tmp_path)
    RegressionLibrary(config).capture(response, records=1, processor="html")
    report = verify_regression_fixtures(config)
    assert not report["ok"]
    assert report["results"][0]["status"] == "unverified"


def test_corrupt_fixture_report_cannot_pass(tmp_path):
    config, response = setup_fixture(tmp_path)
    library = RegressionLibrary(config)
    manifest = library.capture(response, records=HTMLProcessor(config).process(response).records, processor="html")
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    (library.directory / metadata["body"]).write_bytes(b"not gzip")
    report = verify_regression_fixtures(config)
    assert not report["ok"]
    assert report["status"] == "invalid_fixture"


def test_changing_to_custom_extractor_does_not_verify_builtin_output(tmp_path):
    config, response = setup_fixture(tmp_path)
    RegressionLibrary(config).capture(response, records=HTMLProcessor(config).process(response).records, processor="html")
    config.raw["extract"]["extractor"] = "custom"
    assert verify_regression_fixtures(config)["results"][0]["status"] == "unverified"


def test_response_change_creates_separate_historical_input(tmp_path):
    config, response = setup_fixture(tmp_path)
    library = RegressionLibrary(config)
    first = library.capture(response, records=HTMLProcessor(config).process(response).records, processor="html")
    changed = FetchResult(response.request, response.final_url, 200, response.headers, b"<h1>New</h1>", 0.1)
    second = library.capture(changed, records=HTMLProcessor(config).process(changed).records, processor="html")
    assert first != second
    assert verify_regression_fixtures(config)["ok"]
    assert verify_regression_fixtures(config)["fixtures"] == 2


def test_unknown_explicit_processor_never_falls_back_to_a_matching_html_replay(tmp_path):
    config, response = setup_fixture(tmp_path)
    expected = HTMLProcessor(config).process(response).records
    RegressionLibrary(config).capture(response, records=expected, processor="html")
    config.raw["extract"]["mode"] = "auto"
    assert verify_regression_fixtures(config)["ok"]
    config.raw["extract"]["mode"] = "missing-processor"
    report = verify_regression_fixtures(config)
    assert not report["ok"] and report["passed"] == 0
    assert report["results"][0]["processor"] == "missing-processor"


def test_replay_honors_selected_processor_and_closes_registry(tmp_path, monkeypatch):
    from omnicrawler import pipeline
    from omnicrawler.plugins.plugin_registry import Registry

    config, response = setup_fixture(tmp_path)
    RegressionLibrary(config).capture(response, records=HTMLProcessor(config).process(response).records,
                                     processor="fixture-processor")
    config.raw["extract"]["mode"] = "fixture-processor"
    events = []

    class Selected:
        def process(self, result):
            events.append("process")
            return HTMLProcessor(config).process(result)

        def close(self):
            events.append("close")

    def build(cfg, *, for_task=False):
        assert for_task and cfg is config
        registry = Registry()
        resource = Selected()
        registry.track_resource(resource)
        registry.register_processor("fixture-processor", lambda cfg: resource)
        return registry

    monkeypatch.setattr(pipeline, "build_registry", build)
    report = verify_regression_fixtures(config)
    assert report["ok"] and report["results"][0]["processor"] == "fixture-processor"
    assert events == ["process", "close"]


def test_registry_construction_keeps_first_error_and_closes_prior_resources(tmp_path, monkeypatch):
    from omnicrawler.pipeline import registry as module

    config, _ = setup_fixture(tmp_path)
    events = []

    class Tracked:
        def __init__(self, label):
            self.label = label

        def close(self):
            events.append(self.label)
            if self.label == "second":
                raise ValueError("secondary close failure")

    def broken(registry, *args, **kwargs):
        registry.track_resource(Tracked("first"))
        registry.track_resource(Tracked("second"))
        raise RuntimeError("required guard refused")

    monkeypatch.setattr(module, "load_local_plugins", broken)
    with pytest.raises(RuntimeError, match="^required guard refused"):
        module.build_registry(config, for_task=True)
    assert events == ["second", "first"]


def test_replay_cleanup_failure_keeps_the_processor_failure(tmp_path, monkeypatch):
    from omnicrawler import pipeline
    from omnicrawler.plugins.plugin_registry import Registry

    config, response = setup_fixture(tmp_path)
    RegressionLibrary(config).capture(response, records=HTMLProcessor(config).process(response).records,
                                     processor="html")
    config.raw["extract"]["mode"] = "missing-processor"

    class Unclosable:
        def close(self):
            raise ValueError("secondary close failure")

    def build(*args, **kwargs):
        registry = Registry()
        registry.track_resource(Unclosable())
        return registry

    monkeypatch.setattr(pipeline, "build_registry", build)
    report = verify_regression_fixtures(config)
    assert not report["ok"] and report["cleanup_error"] == "RuntimeError"
    assert report["results"][0]["error"] == "missing processor missing-processor"
