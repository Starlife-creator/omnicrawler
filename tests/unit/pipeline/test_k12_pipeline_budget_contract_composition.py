"""Reject incompatible explicit transport contracts at the direct Pipeline boundary."""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from omnicrawler.core.config import AppConfig
from omnicrawler.pipeline import Pipeline


class _InitializationReachedError(RuntimeError):
    """First construction boundary; never create the workspace."""


class _InertWorkspace(type(Path())):
    def mkdir(self, *args, **kwargs):
        raise _InitializationReachedError("PIPELINE_REACHED_FIRST_MKDIR")


def _config(root: Path, source_kind: str, *, sse: bool, playwright: bool) -> AppConfig:
    source = {"kind": source_kind, "seeds": ["http://owned-synthetic.invalid/feed"]}
    browser = {}
    if sse:
        source["sse_response_stream"] = {
            "contract": "native-sse-plaintext-v1", "maximum_bytes": 2048,
        }
    if playwright:
        browser = {"startup_budget": "owned-egress-v1", "chromium_sandbox": True}
    raw = {
        "source": source,
        "browser": browser,
        "http": {
            "engine": "urllib", "auto_browser_fallback": False,
            "respect_robots": True, "verify_tls": True,
        },
        "plugins": {"paths": [], "enabled_market_plugins": []},
        "egress": {"maximum_runtime_seconds": 10},
    }
    return AppConfig(root / "never-read.yaml", root, raw, _InertWorkspace(root / "never-created"))


class PipelineBudgetContractCompositionTests(unittest.TestCase):
    def test_direct_pipeline_rejects_combined_contract_before_first_initialization(self):
        with tempfile.TemporaryDirectory(prefix="owned-k12-composition-") as temp:
            root = Path(temp)
            invalid = [
                ("sse", r"browser\.startup_budget"),
                ("browser", r"source\.sse_response_stream"),
            ]
            for kind, reason in invalid:
                config = _config(root, kind, sse=True, playwright=True)
                before = copy.deepcopy(config.raw)
                with self.subTest(kind=kind, sse=True, playwright=True):
                    with self.assertRaisesRegex(ValueError, reason):
                        Pipeline(config)
                    self.assertEqual(config.raw, before)
                    self.assertFalse(config.workspace.exists())

            for kind, sse, playwright in (("sse", False, False), ("browser", False, False),
                                           ("sse", True, False), ("browser", False, True)):
                config = _config(root, kind, sse=sse, playwright=playwright)
                before = copy.deepcopy(config.raw)
                with self.subTest(kind=kind, sse=sse, playwright=playwright):
                    # Passing only verifies admission order; the surrogate prevents
                    # initialization, networking, SDK loading and disk publication.
                    with self.assertRaises(_InitializationReachedError):
                        Pipeline(config)
                    self.assertEqual(config.raw, before)
                    self.assertFalse(config.workspace.exists())
