"""Round trip: snapshot -> compress -> store -> restore, and the checks that
keep a bad backup from replacing a good file (BACKUPS.md, Restore)."""

from __future__ import annotations

import json
from datetime import date

import duckdb
import pytest

from stockidence.backup import restore as rs
from stockidence.backup.snapshot import take_snapshot
from stockidence.backup.store import LocalDirBackupStore
from stockidence.backup.upload import upload_snapshot
from stockidence.storage import Warehouse


def _backed_up(tmp_path, day: date = date(2026, 11, 29), quotes: int = 2):
    wh = Warehouse(tmp_path / "wh.duckdb")
    wh.init_schema()
    with wh.connect() as con:
        for i in range(quotes):
            con.execute("INSERT INTO raw.raw_quotes VALUES (?, '{}', now())", [f"T{i}"])
    store = LocalDirBackupStore(tmp_path / "bucket")
    take_snapshot(wh.path, tmp_path / "snapshots", taken_on=day)
    upload_snapshot(tmp_path / "snapshots", store)
    return store


def _quotes(path) -> int:
    with duckdb.connect(str(path), read_only=True) as con:
        return con.execute("SELECT count(*) FROM raw.raw_quotes").fetchone()[0]


def test_the_latest_backup_restores_with_every_row(tmp_path):
    store = _backed_up(tmp_path)
    dest = tmp_path / "laptop" / "stockidence.duckdb"

    done = rs.restore(store, dest)

    assert _quotes(dest) == 2
    assert done["taken_on"] == "2026-11-29"
    with duckdb.connect(str(dest), read_only=True) as con:
        assert con.execute("SELECT count(*) FROM mart.confidence_ratings").fetchone() == (0,)
    assert sorted(p.name for p in dest.parent.iterdir()) == ["stockidence.duckdb"]


def test_an_existing_file_is_kept_unless_replace_is_given(tmp_path):
    store = _backed_up(tmp_path)
    dest = tmp_path / "stockidence.duckdb"
    duckdb.connect(str(dest)).execute("CREATE TABLE mine (x INT)").close()

    with pytest.raises(FileExistsError):
        rs.restore(store, dest)

    rs.restore(store, dest, replace=True)
    assert _quotes(dest) == 2
    with duckdb.connect(str(tmp_path / "stockidence.duckdb.pre-restore"), read_only=True) as con:
        assert con.execute("SELECT count(*) FROM mine").fetchone() == (0,)


def test_a_stale_wal_is_moved_aside_not_replayed(tmp_path):
    store = _backed_up(tmp_path)
    dest = tmp_path / "stockidence.duckdb"
    wal = tmp_path / "stockidence.duckdb.wal"
    wal.write_bytes(b"left over from the old file")

    rs.restore(store, dest)

    assert not wal.exists()
    assert (tmp_path / "stockidence.duckdb.pre-restore.wal").exists()
    assert _quotes(dest) == 2


def test_a_damaged_download_replaces_nothing(tmp_path):
    store = _backed_up(tmp_path)
    key = "warehouse/daily/dt=2026-11-29/stockidence.duckdb.zst"
    with store._path(key).open("ab") as handle:
        handle.write(b"bitrot")
    dest = tmp_path / "stockidence.duckdb"
    dest.write_bytes(b"the good file")

    with pytest.raises(rs.RestoreError, match="download"):
        rs.restore(store, dest, replace=True)

    assert dest.read_bytes() == b"the good file"
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("stockidence")) == [
        "stockidence.duckdb"
    ]


def test_a_count_that_disagrees_with_the_manifest_replaces_nothing(tmp_path):
    store = _backed_up(tmp_path)
    key = "warehouse/daily/dt=2026-11-29/manifest.json"
    manifest = json.loads(store.get_bytes(key))
    manifest["tables"]["raw.raw_quotes"] = 99
    store.put_bytes(json.dumps(manifest).encode(), key)

    with pytest.raises(rs.RestoreError, match="raw.raw_quotes: 2 rows restored, 99"):
        rs.restore(store, tmp_path / "stockidence.duckdb")
    assert not (tmp_path / "stockidence.duckdb").exists()


def test_a_dated_restore_falls_back_to_the_weekly_copy(tmp_path):
    store = _backed_up(tmp_path, day=date(2026, 11, 29))  # a Sunday
    # the daily has expired by the bucket's lifecycle rule
    for name in ("stockidence.duckdb.zst", "manifest.json"):
        store._path(f"warehouse/daily/dt=2026-11-29/{name}").unlink()

    assert rs.find_backup(store, "2026-11-29") == "warehouse/weekly/dt=2026-11-29/"
    rs.restore(store, tmp_path / "stockidence.duckdb", day="2026-11-29")
    with pytest.raises(LookupError):
        rs.find_backup(store, "2026-11-28")


def test_the_command_needs_a_bucket(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("STOCKIDENCE_BACKUP_BUCKET", raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    assert rs.main(["--to", str(tmp_path / "x.duckdb")]) == 2
    assert "STOCKIDENCE_BACKUP_BUCKET" in capsys.readouterr().err
