"""Results attachments use Qt activation for both keyboard and mouse."""

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtGui import QDesktopServices  # noqa: E402
from PySide6.QtWidgets import QListWidget  # noqa: E402

from omnicrawler.gui.views.file_list import FileList  # noqa: E402


def test_attachment_activation_opens_exact_path_once(qapp, tmp_path, monkeypatch):
    path = tmp_path / "年度 报告（终稿）.pdf"
    path.touch()
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()))
    view = FileList()
    try:
        view.set_directory(tmp_path)
        files = view.findChild(QListWidget)
        assert files is not None and files.accessibleName()
        files.setCurrentRow(0)
        files.itemActivated.emit(files.currentItem())
        assert opened == [path.as_posix()]
    finally:
        view.deleteLater()
