"""Declared sizes and staged ownership for signed market wheel bodies."""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from email.message import Message
from pathlib import Path

import pytest

from omnicrawler.core.config import DEFAULTS, AppConfig, deep_merge
from omnicrawler.core.errors import ResponseTooLargeError, TaskQuotaExhaustedError
from omnicrawler.plugins import market_client
from omnicrawler.security.egress import EgressBroker
from omnicrawler.services.component_install import (
    RecipeInstallError,
    install_catalog_recipe,
    list_catalog_installs,
)
from omnicrawler.services.component_recipe import current_architecture, current_platform, recipe_digest

_URL = "https://wheels.example.test/test-wheel-1.0.0-py3-none-any.whl"
_REL = "components/extract/test-wheel/recipe.json"
_ENTRY = "site-packages/wheel_fixture/sample.txt"


class _Body(io.BytesIO):
    status = 200
    chunked = False

    def __init__(self, body: bytes, *, declared: int | None, interrupted: bool = False) -> None:
        super().__init__(body)
        self.headers = Message()
        if declared is not None:
            self.headers["Content-Length"] = str(declared)
        self.interrupted = interrupted
        self.read_sizes: list[int] = []

    def geturl(self) -> str:
        return _URL

    def read(self, size: int | None = -1) -> bytes:
        size = -1 if size is None else size
        self.read_sizes.append(size)
        if self.interrupted:
            if len(self.read_sizes) > 1:
                raise ConnectionError("fixture read interrupted")
            return super().read(min(3, size))
        return super().read(size)


def _wheel() -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("wheel_fixture/sample.txt", b"controlled inert test input")
    return data.getvalue()


def _recipe(root: Path, wheel: bytes, version: str, size: int | None,
            *, kind: str | None = "wheel-pack") -> str:
    artifact: dict[str, str | int] = {"format": "whl", "url": _URL, "sha256": hashlib.sha256(wheel).hexdigest(),
                "extract_to": "site-packages"}
    if size is not None:
        artifact["size"] = size
    recipe = {
        "schema": 1, "id": "test-wheel", "name": "test-wheel",
        "version": version, "platforms": [current_platform()], "architectures": [current_architecture()],
        "smoke": {"expect": ["ok"]}, "artifacts": [artifact],
        "entry": {"path": _ENTRY, "runner": "worker-wheelpack", "protocol": "ocr-file-v1", "engine": "generic"},
    }
    if kind is not None:
        recipe["kind"] = kind
    recipe_file = root / _REL
    recipe_file.parent.mkdir(parents=True, exist_ok=True)
    recipe_file.write_text(json.dumps(recipe), encoding="utf-8")
    return recipe_digest(recipe)


def _offline_transport(monkeypatch, tmp_path, bodies, *, byte_budget: int = 0) -> EgressBroker:
    raw = deep_merge(dict(DEFAULTS), {"egress": {"maximum_bytes": byte_budget, "audit": True}})
    broker = EgressBroker(AppConfig(tmp_path, tmp_path, raw, tmp_path))
    # No DNS or sockets: substitute only the read-side transport and its DNS result.
    # The normal market request context, EgressBroker and staging remain active.
    monkeypatch.setattr(broker.policy, "addresses", lambda _host, _port: ("93.184.216.34",))

    class Opener:
        def open(self, request, *, timeout):
            assert request.full_url == _URL and timeout > 0
            return next(bodies)

    monkeypatch.setattr(market_client, "_market_opener", lambda broker: Opener())
    return broker


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("oversized-header", RecipeInstallError),
        ("oversized-unframed", ResponseTooLargeError),
        ("short", RecipeInstallError),
        ("wrong-sha", RecipeInstallError),
        ("interrupted", ConnectionError),
    ],
)
def test_locked_market_wheel_preserves_prior_complete_install(tmp_path, monkeypatch, kind, error):
    wheel = _wheel()
    size = len(wheel)
    first = _Body(wheel, declared=size)
    flags = {
        "oversized-header": (wheel + b"x", size + 1),
        "oversized-unframed": (wheel + b"x", None),
        "short": (wheel[:-1], None),
        "wrong-sha": (b"x" + wheel[1:], size),
        "interrupted": (wheel, size),
    }
    blob, declared = flags[kind]
    broken = _Body(blob, declared=declared, interrupted=kind == "interrupted")
    broker = _offline_transport(monkeypatch, tmp_path, iter((first, broken)))
    market = tmp_path / "market"
    root = tmp_path / "components"
    prior = install_catalog_recipe(str(market), _REL, _recipe(market, wheel, "1.0.0", size), root, egress=broker)
    assert first.closed and first.read_sizes == [size]
    prior_entry = Path(prior["entry"])
    assert prior_entry.read_bytes() == b"controlled inert test input"
    with pytest.raises(error):
        install_catalog_recipe(str(market), _REL, _recipe(market, wheel, "1.0.1", size), root, egress=broker)
    assert broken.closed and all(0 < n <= size + 1 for n in broken.read_sizes)
    if kind == "oversized-header":
        assert not broken.read_sizes
    if kind == "oversized-unframed":
        assert broken.read_sizes == [size + 1]
    assert prior_entry.read_bytes() == b"controlled inert test input"
    assert [x["receipt_id"] for x in list_catalog_installs(root)] == [prior["receipt_id"]]
    assert not (root / "test-wheel-1.0.1").exists()
    assert list(root.glob(".recipe-*")) == []


@pytest.mark.parametrize("mode", ["unframed-exact", "unframed-budget", "legacy-no-size", "injected-wrong-size"])
def test_locked_market_wheel_releases_body_at_the_correct_boundary(tmp_path, monkeypatch, mode):
    wheel = _wheel()
    size = len(wheel)
    response = _Body(wheel, declared=None)
    budget = size if mode == "unframed-budget" else 0
    broker = _offline_transport(monkeypatch, tmp_path, iter((response,)), byte_budget=budget)
    market = tmp_path / "market"
    root = tmp_path / "components"
    locked_size = None if mode == "legacy-no-size" else size + 1 if mode == "injected-wrong-size" else size
    digest = _recipe(market, wheel, "1.0.0", locked_size)
    if mode == "unframed-budget":
        with pytest.raises(RecipeInstallError) as failure:
            install_catalog_recipe(str(market), _REL, digest, root, egress=broker)
        assert isinstance(failure.value.__cause__, TaskQuotaExhaustedError)
        assert response.closed and response.read_sizes == [size]
        assert not list_catalog_installs(root)
    elif mode == "injected-wrong-size":
        with pytest.raises(RecipeInstallError, match="声明大小"):
            install_catalog_recipe(str(market), _REL, digest, root,
                                   downloader=lambda _url, dest: dest.write_bytes(wheel))
        assert not list_catalog_installs(root)
    else:
        receipt = install_catalog_recipe(str(market), _REL, digest, root, egress=broker)
        assert response.closed
        assert response.read_sizes == ([-1] if mode == "legacy-no-size" else [size + 1, 1])
        assert [x["receipt_id"] for x in list_catalog_installs(root)] == [receipt["receipt_id"]]
    assert list(root.glob(".recipe-*")) == []

@pytest.mark.parametrize("recipe_kind", [None, " WhEeL-PaCk "], ids=["schema1-default", "normalized"])
def test_locked_market_wheel_uses_the_recipe_kind_contract(tmp_path, monkeypatch, recipe_kind):
    wheel = _wheel()
    response = _Body(wheel, declared=len(wheel))
    broker = _offline_transport(monkeypatch, tmp_path, iter((response,)))
    market = tmp_path / "market"
    root = tmp_path / "components"
    digest = _recipe(market, wheel, "1.0.0", len(wheel) + 1, kind=recipe_kind)
    with pytest.raises(RecipeInstallError, match="Content-Length"):
        install_catalog_recipe(str(market), _REL, digest, root, egress=broker)
    assert response.closed and not response.read_sizes
    with pytest.raises(RecipeInstallError, match="声明大小"):
        install_catalog_recipe(str(market), _REL, digest, root,
                               downloader=lambda _url, dest: dest.write_bytes(wheel))
    assert not list_catalog_installs(root) and not list(root.glob(".recipe-*"))
