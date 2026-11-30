"""The daily snapshot: a compacted, verified copy of the warehouse that the
site can keep reading while it's taken (BACKUPS.md, Step 1)."""

from __future__ import annotations

import subprocess
import sys
from datetime import date

import duckdb
import pytest

from stockidence.backup import snapshot as snap
from stockidence.storage import Warehouse

DAY = date(2026, 11, 29)


def _warehouse(tmp_path, quotes: int = 3) -> Warehouse:
    wh = Warehouse(tmp_path / "wh.duckdb")
    wh.init_schema()
    with wh.connect() as con:
        for i in range(quotes):
            con.execute(
                "INSERT INTO raw.raw_quotes VALUES (?, '{}', now())",
                [f"T{i}"],
            )
    return wh


def _open_in_child(path, *, read_only: bool) -> str:
    """Open `path` from another process, as the API (read-only) or a
    pipeline writer would, and report what happened."""
    code = (
        "import duckdb, sys\n"
        "try:\n"
        f"    duckdb.connect({str(path)!r}, read_only={read_only}).execute('SELECT 1')\n"
        "    print('ok')\n"
        "except duckdb.IOException:\n"
        "    print('locked')\n"
    )
    child = subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True)
    return child.stdout.strip()


def test_the_copy_has_every_table_view_and_row(tmp_path):
    wh = _warehouse(tmp_path)
    out = tmp_path / "snapshots"

    manifest = snap.take_snapshot(wh.path, out, taken_on=DAY)

    copy = out / snap.SNAPSHOT_NAME
    with duckdb.connect(str(copy), read_only=True) as con:
        tables = con.execute("SELECT count(*) FROM duckdb_tables()").fetchone()[0]
        assert con.execute("SELECT count(*) FROM raw.raw_quotes").fetchone() == (3,)
        # the presentation views resolve inside the copy, as the API reads them
        assert con.execute("SELECT count(*) FROM mart.confidence_ratings").fetchone() == (0,)
    with wh.connect(read_only=True) as con:
        assert con.execute("SELECT count(*) FROM duckdb_tables()").fetchone()[0] == tables
    assert manifest["tables"]["raw.raw_quotes"] == 3
    assert len(manifest["tables"]) == tables
    assert manifest["taken_on"] == "2026-11-29"
    assert manifest["sha256"] == snap.sha256_file(copy)
    assert manifest["bytes"] == copy.stat().st_size
    assert snap.read_manifest(out) == manifest
    assert not (out / (snap.SNAPSHOT_NAME + ".tmp")).exists()


def test_rows_still_in_the_wal_are_in_the_copy(tmp_path):
    wh = _warehouse(tmp_path, quotes=0)
    con = duckdb.connect(str(wh.path))
    con.execute("SET wal_autocheckpoint = '1TB'")
    con.execute("PRAGMA disable_checkpoint_on_shutdown")
    con.execute("INSERT INTO raw.raw_quotes VALUES ('LATE', '{}', now())")
    con.close()
    assert wh.path.with_name(wh.path.name + ".wal").exists()

    manifest = snap.take_snapshot(wh.path, tmp_path / "snapshots", taken_on=DAY)

    assert manifest["tables"]["raw.raw_quotes"] == 1
    # the snapshot never checkpoints the live file
    assert wh.path.with_name(wh.path.name + ".wal").exists()


def test_readers_keep_reading_while_writers_wait(tmp_path):
    """The snapshot holds the warehouse the way take_snapshot attaches it:
    the API's read-only opens go through, a writer is refused."""
    wh = _warehouse(tmp_path)
    con = duckdb.connect()
    snap._attach_source(con, wh.path, max_attempts=1, base_delay=0)
    try:
        assert _open_in_child(wh.path, read_only=True) == "ok"
        assert _open_in_child(wh.path, read_only=False) == "locked"
    finally:
        con.close()
    assert _open_in_child(wh.path, read_only=False) == "ok"


def test_a_writer_is_waited_for_then_reported(tmp_path):
    wh = _warehouse(tmp_path)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"import duckdb, time; c = duckdb.connect({str(wh.path)!r}); print('ready', flush=True); time.sleep(30)",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "ready"
        with pytest.raises(duckdb.IOException):
            snap.take_snapshot(
                wh.path, tmp_path / "snapshots", taken_on=DAY, max_attempts=2, base_delay=0.01
            )
    finally:
        holder.kill()
        holder.wait()
    assert not (tmp_path / "snapshots" / (snap.SNAPSHOT_NAME + ".tmp")).exists()


def test_a_reader_of_the_old_copy_keeps_reading_after_the_swap(tmp_path):
    wh = _warehouse(tmp_path, quotes=1)
    out = tmp_path / "snapshots"
    snap.take_snapshot(wh.path, out, taken_on=DAY)
    reader = duckdb.connect(str(out / snap.SNAPSHOT_NAME), read_only=True)
    with wh.connect() as con:
        con.execute("INSERT INTO raw.raw_quotes VALUES ('NEW', '{}', now())")

    snap.take_snapshot(wh.path, out, taken_on=date(2026, 11, 30))

    try:
        assert reader.execute("SELECT count(*) FROM raw.raw_quotes").fetchone() == (1,)
    finally:
        reader.close()
    with duckdb.connect(str(out / snap.SNAPSHOT_NAME), read_only=True) as fresh:
        assert fresh.execute("SELECT count(*) FROM raw.raw_quotes").fetchone() == (2,)


def test_a_failed_check_keeps_the_previous_copy(tmp_path, monkeypatch):
    wh = _warehouse(tmp_path)
    out = tmp_path / "snapshots"
    before = snap.take_snapshot(wh.path, out, taken_on=DAY)

    def mismatch(con):
        raise snap.SnapshotError("raw.raw_quotes: 3 rows in the warehouse, 2 in the copy")

    monkeypatch.setattr(snap, "verify_copy", mismatch)
    with pytest.raises(snap.SnapshotError):
        snap.take_snapshot(wh.path, out, taken_on=date(2026, 11, 30))

    assert snap.sha256_file(out / snap.SNAPSHOT_NAME) == before["sha256"]
    assert snap.read_manifest(out) == before
    assert not (out / (snap.SNAPSHOT_NAME + ".tmp")).exists()


def test_verify_copy_reports_a_missing_row(tmp_path):
    wh = _warehouse(tmp_path)
    copy = tmp_path / "copy.duckdb"
    con = duckdb.connect()
    con.execute(f"ATTACH '{wh.path}' AS src (READ_ONLY)")
    con.execute(f"ATTACH '{copy}' AS dst")
    con.execute("COPY FROM DATABASE src TO dst")
    con.execute("DELETE FROM dst.raw.raw_quotes WHERE ticker = 'T0'")
    with pytest.raises(snap.SnapshotError, match="raw.raw_quotes: 3 rows"):
        snap.verify_copy(con)
    con.close()


def test_the_snapshot_directory_defaults_next_to_the_warehouse(monkeypatch):
    monkeypatch.delenv("STOCKIDENCE_SNAPSHOT_DIR", raising=False)
    monkeypatch.setattr(snap, "DEFAULT_DB_PATH", "/app/data/stockidence.duckdb")
    assert str(snap.snapshot_dir()) == "/app/data/snapshots"
    monkeypatch.setenv("STOCKIDENCE_SNAPSHOT_DIR", "/elsewhere")
    assert str(snap.snapshot_dir()) == "/elsewhere"
