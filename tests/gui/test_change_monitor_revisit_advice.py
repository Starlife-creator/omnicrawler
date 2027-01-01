"""GUI change monitor wires plugin advice into ChangeDetector revisits."""

from __future__ import annotations

import pytest


class _FakeDetector:
    captured: dict = {}

    def __init__(self, **kwargs):
        type(self).captured = kwargs

    def add_rule(self, rule):
        return None

    async def check_all(self, **kwargs):
        return []

    def check_report(self):
        return {}

    def list_rules(self):
        return []

    _store = object()

    def network_broker(self):
        return None


@pytest.fixture()
def patched_worker(monkeypatch):
    import omnicrawler.scheduling.change_detector as change_detector
    import omnicrawler.scheduling.webhook as webhook

    monkeypatch.setattr(change_detector, "ChangeDetector", _FakeDetector)
    monkeypatch.setattr(webhook, "dispatch_webhooks", lambda *args, **kwargs: None)


def test_check_worker_passes_advisor_and_closes_it(patched_worker) -> None:
    from omnicrawler.gui.views.change_monitor import _CheckWorker

    def advisor(url):
        return None

    closed: list[bool] = []
    errors: list[str] = []
    worker = _CheckWorker(
        [], None,
        revisit_advisor_factory=lambda: (advisor, lambda: closed.append(True)),
    )
    worker.error.connect(errors.append)
    worker.run()
    assert errors == []
    assert _FakeDetector.captured["revisit_advisor"] is advisor
    assert _FakeDetector.captured["durable_delivery"] is True
    assert closed == [True]


def test_check_worker_survives_advisor_load_failure(patched_worker) -> None:
    from omnicrawler.gui.views.change_monitor import _CheckWorker

    errors: list[str] = []

    def broken_factory():
        raise RuntimeError("plugin load failed")

    worker = _CheckWorker([], None, revisit_advisor_factory=broken_factory)
    worker.error.connect(errors.append)
    worker.run()
    assert errors == []
    assert _FakeDetector.captured["revisit_advisor"] is None


def test_status_mode_does_not_load_plugin_advice(patched_worker) -> None:
    from omnicrawler.gui.views.change_monitor import _CheckWorker

    called: list[bool] = []
    worker = _CheckWorker([], None, mode="status", revisit_advisor_factory=lambda: called.append(True))
    worker.run()
    assert called == []
    assert _FakeDetector.captured["revisit_advisor"] is None


def test_view_passes_advisor_factory_to_check_worker(monkeypatch) -> None:
    from PySide6.QtWidgets import QApplication

    from omnicrawler.gui.views.change_monitor import _view

    QApplication.instance() or QApplication([])
    captured: dict = {}

    class _Signal:
        def connect(self, callback):
            self.callback = callback

    class _FakeWorker:
        def __init__(self, rules, parent, **kwargs):
            captured.update(kwargs)
            self.checked, self.error, self.finished = _Signal(), _Signal(), _Signal()

        def start(self):
            return None

        def isRunning(self):
            return False

        def cancel(self):
            return None

        def wait(self, *args):
            return True

        def deleteLater(self):
            return None

    monkeypatch.setattr(_view, "_CheckWorker", _FakeWorker)
    def no_advice(url):
        return None

    def no_close():
        return None

    def factory():
        return no_advice, no_close

    view = _view.ChangeMonitorView(revisit_advisor_factory=factory)
    view._rules_data = [{"rule_id": "r1", "url": "https://example.invalid/a", "name": "r1", "check_interval": 60}]
    view._check_all()
    assert captured["revisit_advisor_factory"] is factory
