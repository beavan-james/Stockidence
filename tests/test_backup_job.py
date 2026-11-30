"""The warehouse_backup job: its schedule, its pool use, and a run end to end
against a directory standing in for the bucket (BACKUPS.md, Step 1)."""

from __future__ import annotations

import json

import pytest
from dagster import DagsterInstance

from stockidence import definitions
from stockidence.backup.store import LocalDirBackupStore
from stockidence.backup.upload import LAST_BACKUP_NAME, LATEST_KEY
from stockidence.storage import Warehouse


def test_the_backup_runs_at_0315_new_york_daily():
    (schedule,) = [s for s in definitions.defs.schedules if s.name == "warehouse_backup_schedule"]
    assert schedule.job_name == "warehouse_backup"
    assert schedule.cron_schedule == "15 3 * * *"
    assert schedule.execution_timezone == "America/New_York"


def test_the_snapshot_takes_the_pool_and_the_upload_does_not():
    job = definitions.defs.resolve_job_def("warehouse_backup")
    nodes = job.graph.node_dict
    assert list(nodes) == ["snapshot_warehouse_op", "upload_snapshot_op"]
    assert nodes["snapshot_warehouse_op"].definition.pool == definitions.WAREHOUSE_POOL
    assert nodes["upload_snapshot_op"].definition.pool is None
    assert nodes["upload_snapshot_op"].definition.retry_policy.max_retries == 3


def _run(tmp_path):
    wh = Warehouse(tmp_path / "wh.duckdb")
    wh.init_schema()
    job = definitions.defs.resolve_job_def("warehouse_backup")
    config = {"db_path": str(wh.path), "snapshot_dir": str(tmp_path / "snapshots")}
    return job.execute_in_process(
        run_config={"ops": {"snapshot_warehouse_op": {"config": config}}},
        instance=DagsterInstance.ephemeral(),
    )


@pytest.mark.integration
def test_a_run_uploads_the_copy_and_records_it(tmp_path, monkeypatch):
    bucket = LocalDirBackupStore(tmp_path / "bucket")
    monkeypatch.setattr(definitions, "store_from_env", lambda: bucket)

    result = _run(tmp_path)

    assert result.success
    out = result.output_for_node("upload_snapshot_op")
    assert out["uploaded"] is True and out["key"].endswith("stockidence.duckdb.zst")
    assert bucket.exists(out["key"]) and bucket.exists(LATEST_KEY)
    assert json.loads((tmp_path / "snapshots" / LAST_BACKUP_NAME).read_text())["key"] == out["key"]
    materialized = {e.asset_key.to_user_string() for e in result.get_asset_materialization_events()}
    assert materialized == {"warehouse_snapshot", "warehouse_backup"}


@pytest.mark.integration
def test_without_a_bucket_the_copy_is_kept_and_nothing_uploaded(tmp_path, monkeypatch):
    monkeypatch.setattr(definitions, "store_from_env", lambda: None)

    result = _run(tmp_path)

    assert result.success
    assert result.output_for_node("upload_snapshot_op")["uploaded"] is False
    assert (tmp_path / "snapshots" / "stockidence.snapshot.duckdb").exists()
    assert not (tmp_path / "snapshots" / LAST_BACKUP_NAME).exists()
