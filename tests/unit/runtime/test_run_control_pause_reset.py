from pathlib import Path

from omnicrawler.runtime.run_control import RunControl


def test_reset_preserves_pause_requested_before_run_registration(tmp_path: Path) -> None:
    control = RunControl(tmp_path)
    requested = control.pause()
    assert requested["paused"] is True and requested["pause_request_id"]
    resumed = control.reset()
    assert resumed["paused"] is True
    assert resumed["pause_request_id"] == requested["pause_request_id"]
    assert resumed["generation"] != requested.get("generation")
    control.resume()
    assert control.read()["paused"] is False


def test_stop_request_is_not_turned_into_a_pause_by_reset(tmp_path: Path) -> None:
    control = RunControl(tmp_path)
    control.request_stop()
    reset = control.reset()
    assert reset["paused"] is False and reset["stop_requested"] is False


def test_reset_without_pause_starts_unpaused(tmp_path: Path) -> None:
    control = RunControl(tmp_path)
    reset = control.reset()
    assert reset["paused"] is False and reset["stop_requested"] is False
    assert control.read()["paused"] is False
