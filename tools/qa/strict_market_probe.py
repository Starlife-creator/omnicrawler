"""Prove default strict worker startup using a signed local-market fixture.

No network, no policy overrides, and no production credentials. Run from the
host checkout with PYTHONPATH=src and a local, signed market checkout.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.models import ExtractedRecord
from omnicrawler.pipeline.registry import build_registry
from omnicrawler.plugins import market_client
from omnicrawler.plugins.plugin_os_sandbox import probe_os_sandbox
from omnicrawler.plugins.plugin_router import resolve_runtime_backend
from omnicrawler.plugins.plugin_subprocess_adapter import SubprocessTransformerAdapter
from omnicrawler.security.egress import EgressBroker
from omnicrawler.services.plugin_application import PluginApplicationService

PLUGIN = "date-normalizer"
FIXTURE_URL = "https://fixture.invalid/offline"
EXPECTED = {"date": "2024/11/30", "date_iso": "2024-11-30T00:00:00+08:00"}


def run(market: Path, trust: Path) -> dict:
    report = {
        "platform": platform.system(),
        "architecture": platform.machine(),
        "kernel": platform.version(),
        "python": platform.python_version(),
        "plugin": PLUGIN,
        "stages": [],
    }
    stage = "strict_settings"
    try:
        _, relaxed = resolve_runtime_backend({})
        if relaxed or os.environ.get("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", "").strip().casefold() not in {"", "strict"}:
            raise ValueError("Strict evidence cannot be collected with local policy overrides")
        if not market.is_dir() or not trust.is_file():
            raise ValueError("A local market directory and its public trust key are required")

        stage = "environment_probe"
        probe = probe_os_sandbox()
        report["environment_probe"] = {
            "backend": probe.backend,
            "available": probe.available,
            "detail": probe.detail,
        }
        stage = "catalog"
        catalog = market_client.fetch_catalog_verified(str(market), str(trust))
        entry = next(item for item in catalog["plugins"] if item["id"] == PLUGIN)
        report["version"] = entry["version"]
        report["catalog_sequence"] = catalog.get("sequence")
        entry_identity = market_client.catalog_entry_identity(entry)
        report["catalog_entry_sha256"] = entry_identity
        report["stages"].append(stage)

        with TemporaryDirectory(prefix="omnicrawler-strict-probe-") as directory:
            root = Path(directory)
            installed = root / "plugins_installed"
            stage = "signed_install"
            market_client.download_and_verify(
                PLUGIN,
                str(market),
                installed,
                str(trust),
                expected_entry_sha256=entry_identity,
            )
            service = PluginApplicationService(installed, str(trust))
            preview = service.preview_activation(PLUGIN)
            if preview.permissions:
                raise ValueError("probe fixture unexpectedly requests permissions")
            activation = service.authorize_activation(preview)
            report["stages"].append(stage)

            stage = "strict_registration"
            config = root / "probe.yaml"
            config.write_text(
                yaml.safe_dump(
                    {
                        "project": {"name": "signed-strict-probe", "workspace": "work"},
                        "source": {"kind": "static_html", "seeds": [FIXTURE_URL]},
                        "extract": {"mode": "auto"},
                        "plugins": service.enable_project_plugin(
                            {
                                "paths": ["plugins_installed/"],
                                "signature_policy": "strict",
                                "trust_public_key": str(trust),
                            },
                            activation,
                        ),
                    }
                ),
                encoding="utf-8",
            )
            settings = load_config(config)
            registry = build_registry(settings, egress=EgressBroker(settings))
            try:
                if activation.name not in registry.transformers:
                    raise ValueError("signed transformer did not strictly register")
                transformer = registry.transformers[activation.name](settings)
                if not isinstance(transformer, SubprocessTransformerAdapter):
                    raise ValueError("Signed transformer did not select the subprocess worker")
                report["stages"].append(stage)
                stage = "default_worker"
                result = transformer.transform(
                    ExtractedRecord(FIXTURE_URL, "strict-probe", {"date": "2024/11/30"}, {}),
                )
                report["stages"].append(stage)
                stage = "artifact_roundtrip"
                artifact = root / "result.json"
                data = result.data if isinstance(result, ExtractedRecord) else result
                artifact.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
                actual = json.loads(artifact.read_text(encoding="utf-8"))
                if actual != EXPECTED:
                    raise ValueError(f"expected {EXPECTED!r}, got {actual!r}")
                report["stages"].append(stage)
                report.update(status="passed", artifact=actual)
            finally:
                registry.close()
    except Exception as exc:
        status = (
            "environment_blocked"
            if stage == "default_worker" and "E_UNSUPPORTED_ENV" in str(exc)
            else "failed"
        )
        detail = (
            "E_UNSUPPORTED_ENV: strict worker could not start on this OS environment"
            if status == "environment_blocked" else str(exc)
        )
        report.update(status=status, failed_stage=stage, detail=detail)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market-dir", required=True, type=Path)
    parser.add_argument(
        "--trust",
        type=Path,
        default=Path(__file__).resolve().parents[2] / "configs/plugin_trust.pub.pem",
    )
    args = parser.parse_args()
    report = run(args.market_dir.resolve(), args.trust.resolve())
    print(json.dumps(report, ensure_ascii=False, indent=2))  # noqa: T201
    return {"passed": 0, "environment_blocked": 2, "failed": 1}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
