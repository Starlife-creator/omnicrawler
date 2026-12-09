"""Selected-host costs and source bindings are not all-platform guesses."""
from omnicrawler.gui.views.component_market_logic import (
    describe_for_confirm,
    parse_component_entry,
    pre_install_checks,
)
from omnicrawler.plugins import market_client


def record(**changes):
    entry = {"id": "mixed", "version": "1", "recipe_digest": "b"*64, "artifact_selection_version": 1,
             "platforms": ["windows", "linux"], "architectures": ["x86_64"], "python_abi": ["cp313"],
             "kind": "native", "declared_total_bytes": 250_000_000, "artifacts": [
                 {"url": "https://example.invalid/one.zip", "sha256": "0"*64, "size": 10, "platforms": ["linux"]},
                 {"url": "https://example.invalid/two.zip", "sha256": "1"*64, "size": 20, "platforms": ["linux"]},
                 {"url": "https://other.invalid/win.zip", "sha256": "2"*64, "size": 249_999_970, "platforms": ["windows"]}]}
    return {**entry, **changes}


def test_host_estimate_exact_origin_grouped_and_legacy_clearly_labelled(monkeypatch):
    from omnicrawler.services import component_recipe as resolver
    monkeypatch.setattr(resolver, "current_platform", lambda: "linux")
    monkeypatch.setattr(resolver, "current_architecture", lambda: "x86_64")
    monkeypatch.setattr(resolver, "current_abi", lambda: "cp313")
    entry = parse_component_entry(record())
    assert entry.host_download_bytes == 30 and "30 B" in entry.size_text
    assert "未扣缓存" in entry.size_text and "全平台声明量 238.4 MB" in entry.size_text
    assert entry.hosts == ["example.invalid"]
    assert entry.origin_labels == {"example.invalid": "example.invalid（2 个构件）"}
    assert "example.invalid（2 个构件）" in describe_for_confirm(entry)
    blockers, warnings = pre_install_checks(entry)
    assert not blockers and len(warnings) == 1 and "example.invalid" in warnings[0]
    raw = record()
    raw["artifacts"][0]["size"] = None
    assert "本机下载量未知" in parse_component_entry(raw).size_text
    assert "全平台声明量 238.4 MB" in parse_component_entry(raw).size_text
    del raw["declared_total_bytes"]
    assert "全平台声明量未知" in parse_component_entry(raw).size_text
    assert "2 个构件" in warnings[0]
    raw["artifacts"][1]["sha256"] = ""
    bad = pre_install_checks(parse_component_entry(raw))[0]
    assert any("two.zip" in b and "sha256" in b for b in bad)
    raw["artifacts"][0]["sha256"] = ""
    assert all(any(name in reason for reason in pre_install_checks(parse_component_entry(raw))[0])
               for name in ("one.zip", "two.zip"))
    raw.pop("artifact_selection_version")
    assert "全平台" in parse_component_entry(raw).size_text


def test_unknown_sources_or_disagreeing_recipes_remain_individually_selectable(monkeypatch):
    fp = "a"*32
    entries = {"a": [record()], "b": [record()], "c": [record(creator_fingerprint=fp)],
               "d": [record(creator_fingerprint=fp)], "e": [record(creator_fingerprint=fp, recipe_digest="f"*64)]}
    monkeypatch.setattr(market_client, "fetch_catalog_verified",
                        lambda url, *args, **kw: {"components": entries[url]})
    result = market_client.aggregate_catalogs([{"url": url, "trust": "public", "enabled": True} for url in entries])
    components = result["components"]
    assert len(components) == 4
    assert {item["_source"] for item in components} == {"a", "b", "c", "e"}
    assert all(item["_conflict"] for item in components)
    assert next(item for item in components if item["_source"] == "c")["_sources"] == ["c", "d"]
