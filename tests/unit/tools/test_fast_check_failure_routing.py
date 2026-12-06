from pathlib import Path

from tools import fast_check


def test_structured_mypy_error_matches_absolute_target(tmp_path, monkeypatch):
    monkeypatch.setattr(fast_check, "_ROOT", tmp_path)
    raw = '{"file":"src/task.py","line":15,"severity":"error","message":"example problem"}'
    assert fast_check._filter_to_paths([raw], [tmp_path / "src/task.py"]) == [
        "src/task.py:15: error: example problem"
    ]


def test_mypy_keep_windows_drive_paths_and_nonzero_dependency_failures(tmp_path):
    line = r"C:\Work\src\job.py:12:3: error: sample"
    assert fast_check._filter_to_paths([line], [Path("c:/work/src/job.py")]) == [line]
    assert fast_check._filter_to_paths(["unstructured error"], [tmp_path / "job.py"]) == ["unstructured error"]
    assert "did not pass" in fast_check._filter_to_paths(["vendor.py:2: error: sample"], [tmp_path / "job.py"])[0]
