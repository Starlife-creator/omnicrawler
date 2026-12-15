"""Read the staged standard Parquet before the built-in delivery publishes."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")


def _task(root, *, verify=True, parquet=True):
    (root / "input.json").write_text('[{"name":"before","count":1},{"name":"other","count":null}]')
    config = root / "task.json"
    config.write_text(json.dumps({
        "project": {"name": "qa", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "egress": {"enabled": False}, "ai": {"mode": "disabled"}, "updates": {"enabled": False},
        "extract": {"mode": "json", "item_path": "$[*]",
                    "fields": {"name": {"path": "name"}, "count": {"path": "count"}}},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False, "parquet": parquet,
                    "verify_records_parquet": verify, "verify_artifact_report": True},
    }))
    return load_config(config)


@pytest.mark.parametrize("fault", ["drop", "extra", "reorder", "value", "type", "null", "column", "engine", "stage-change"])
def test_staged_parquet_preserves_prior_delivery(tmp_path, monkeypatch, fault):
    config = _task(tmp_path)
    output = config.workspace / "output"
    with Pipeline(config) as pipeline:
        old = pipeline.run()
        assert old["status"] == "succeeded"
        assert old["export"]["delivery"]["records_parquet_readback"] == {"status": "matched", "records": 2}
        assert old["export"]["delivery"]["artifact_report_readback"] == {"status": "matched", "scope": "report_only"}
        assert pq.read_table(output / "records.parquet").column("count").to_pylist() == [1, None]
        key = old["run_id"] + ":export:default"
        receipt = pipeline.state.export_commit(key)
        before = {Path(p): (Path(p).read_bytes(), Path(p).stat().st_mtime_ns)
                  for p in old["export"]["files"].values()}
        (tmp_path / "input.json").write_text('[{"name":"new","count":1},{"name":"next","count":null}]')
        assert receipt is not None
        calls = []
        write = pq.write_table

        def wrong(table, where, *args, **kwargs):
            where = Path(where)
            assert where.name == "records.parquet" and where.parent.name.startswith(".delivery-")
            calls.append(1)
            count = table.schema.get_field_index("count")
            if fault == "drop":
                table = table.slice(0, 1)
            elif fault == "extra":
                table = table.take([0, 1, 1])
            elif fault == "reorder":
                table = table.take([1, 0])
            elif fault == "value":
                table = table.set_column(count, "count", pa.array([123, None]))
            elif fault == "type":
                table = table.set_column(count, "count", pa.array([True, None]))
            elif fault == "null":
                table = table.set_column(count, "count", pa.array([1, 0]))
            elif fault == "column":
                table = table.drop_columns(["count"])
            return write(table, where, *args, **kwargs)

        if fault == "engine":
            import builtins
            original = builtins.__import__

            def unavailable(name, *args, **kwargs):
                if name == "pyarrow":
                    raise ImportError("engine-test-must-not-escape")
                return original(name, *args, **kwargs)

            monkeypatch.setattr(builtins, "__import__", unavailable)
        elif fault == "stage-change":
            import os

            open_parquet = pq.ParquetFile

            def change_mtime(stream, *args, **kwargs):
                staged = Path(stream.name)
                assert staged.parent.name.startswith(".delivery-")
                info = staged.stat()
                os.utime(staged, ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))
                return open_parquet(stream, *args, **kwargs)

            monkeypatch.setattr(pq, "ParquetFile", change_mtime)
        else:
            monkeypatch.setattr(pq, "write_table", wrong)
        with pytest.raises(ValueError, match="records.parquet|需要已安装 pyarrow") as error:
            pipeline.run()
        if fault == "stage-change":
            assert "暂存文件已变化" in str(error.value)
        assert str(tmp_path) not in str(error.value) and "engine-test-must-not-escape" not in str(error.value)
        assert calls == ([] if fault in {"engine", "stage-change"} else [1])
        assert all((p.read_bytes(), p.stat().st_mtime_ns) == pin for p, pin in before.items())
        assert pipeline.state.export_commit(key) == receipt
        assert not list(output.glob(".delivery-*"))
        latest = pipeline.state.latest_run()
        summary = json.loads(latest["summary_json"])
        assert summary["export"]["delivery_outcome"]["exporters"]["default"]["readback"] == "parquet"


def test_empty_staged_parquet_keeps_string_identity_column(tmp_path):
    config = _task(tmp_path)
    (tmp_path / "input.json").write_text("[]")
    with Pipeline(config) as pipeline:
        run = pipeline.run()
    assert run["export"]["delivery"]["records_parquet_readback"] == {"status": "matched", "records": 0}
    result = pq.read_table(config.workspace / "output/records.parquet")
    assert result.num_rows == 0 and result.schema == pa.schema([("record_id", pa.string())])


def test_disabled_flag_does_not_claim_parquet_readback(tmp_path):
    config = _task(tmp_path, verify=False)
    with Pipeline(config) as pipeline:
        run = pipeline.run()
    assert run["status"] == "succeeded"
    assert "records_parquet_readback" not in run["export"]["delivery"]


def test_parquet_readback_requires_explicit_output_flag():
    from omnicrawler.core.export_policy import verify_records_parquet_requested

    with pytest.raises(ValueError, match="outputs.parquet"):
        verify_records_parquet_requested({"verify_records_parquet": True})


def test_mixed_types_and_nested_projection_fail_closed():
    from omnicrawler.pipeline.parquet_readback import plan_records_parquet
    from omnicrawler.pipeline.record_readback import RecordLabel

    label = RecordLabel("id", "run", "source", "item", "time")
    with pytest.raises(ValueError, match="混合类型"):
        plan_records_parquet([label, label], [{"count": True}, {"count": 1}])
    with pytest.raises(ValueError, match="嵌套"):
        plan_records_parquet([label], [{"count": {"a": 1}}])


def test_footer_limit_rejects_before_arrow_reader(tmp_path, monkeypatch):
    from omnicrawler.pipeline.parquet_readback import verify_records_parquet

    path = tmp_path / "records.parquet"
    length = 1024 * 1024 + 1
    path.write_bytes(b"PAR1" + bytes(length) + length.to_bytes(4, "little") + b"PAR1")
    monkeypatch.setattr(pq, "ParquetFile", lambda *a, **kw: pytest.fail("invalid footer reached Arrow"))
    with pytest.raises(ValueError, match="文件尾"):
        verify_records_parquet(path, ({"record_id": str}, []))


def test_unverified_prior_receipt_cannot_satisfy_enabled_readback(tmp_path, monkeypatch):
    from omnicrawler.pipeline import _exports, exporters

    config = _task(tmp_path)
    with Pipeline(config) as pipeline:
        with monkeypatch.context() as legacy:
            # Simulate a previous host which ignored this option, even if it was in config.raw.
            legacy.setattr(_exports, "verify_records_parquet_requested", lambda _: False)
            legacy.setattr(exporters, "verify_records_parquet_requested", lambda _: False)
            old = pipeline.run()
        assert "records_parquet_readback" not in old["export"]["delivery"]
        run_id = old["run_id"]
        key = run_id + ":export:default"
        original = pipeline.state.checkpoint(run_id, "export_input", key)["payload"]["fingerprint"]
        result = pipeline._run_exports(run_id)
        assert result["delivery"]["records_parquet_readback"] == {"status": "matched", "records": 2}
        checked = pipeline.state.checkpoint(run_id, "export_input", key)["payload"]["fingerprint"]
        assert checked != original
        monkeypatch.setattr(pq, "write_table", lambda *a, **kw: pytest.fail("verified receipt was not reused"))
        again = pipeline._run_exports(run_id)
        assert again["delivery"]["records_parquet_readback"] == {"status": "matched", "records": 2}


def test_null_only_and_late_columns_preserve_schema_and_nulls(tmp_path):
    from omnicrawler.pipeline.parquet_readback import plan_records_parquet, verify_records_parquet
    from omnicrawler.pipeline.record_readback import RecordLabel

    path = tmp_path / "records.parquet"
    labels = [RecordLabel(f"id{i}", "run", "source", "item", "time") for i in (1, 2)]
    plan = plan_records_parquet(labels, [{"always_null": None}, {"always_null": None, "late": 7}])
    pq.write_table(pa.table({
        "record_id": ["id1", "id2"], "source_url": ["source"] * 2,
        "record_type": ["item"] * 2, "created_at": ["time"] * 2,
        "always_null": [None, None], "late": [None, 7],
    }), path, row_group_size=1)
    verify_records_parquet(path, plan)
