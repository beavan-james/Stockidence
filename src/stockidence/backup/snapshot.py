"""A compacted, verified copy of the warehouse, taken without blocking readers.

An in-memory connection attaches the warehouse READ_ONLY and copies it into
a new file. A read-only attach takes DuckDB's shared lock, so the API's
read-only connections keep opening while the copy runs; only writers wait.
The attach replays the WAL, so committed rows that haven't been
checkpointed are in the copy, and nothing ever writes to the live file.

The copy replaces the previous one atomically (os.replace): a reader that
has the old copy open keeps reading it, and new opens get the new one.
Nothing ever opens the copy read-write.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb

from ..storage import DEFAULT_DB_PATH

SNAPSHOT_NAME = "stockidence.snapshot.duckdb"
MANIFEST_NAME = "manifest.json"
# The copy can't crowd the API out of the box's 12 GB; past the limit
# DuckDB spills to SPILL_DIR inside the snapshot directory.
MEMORY_LIMIT = "1GB"
SPILL_DIR = "spill"


class SnapshotError(RuntimeError):
    """The copy didn't match the warehouse; the previous copy is kept."""


def snapshot_dir() -> Path:
    """STOCKIDENCE_SNAPSHOT_DIR, or snapshots/ next to the warehouse file."""
    env = os.environ.get("STOCKIDENCE_SNAPSHOT_DIR")
    return Path(env) if env else Path(DEFAULT_DB_PATH).parent / "snapshots"


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(chunk):
            digest.update(block)
    return digest.hexdigest()


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str))
    os.replace(tmp, path)


def read_manifest(directory: Path) -> dict[str, Any]:
    return json.loads((directory / MANIFEST_NAME).read_text())


def _sql_path(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def _remove_db(path: Path) -> None:
    for candidate in (path, path.with_name(path.name + ".wal")):
        candidate.unlink(missing_ok=True)


def _attach_source(
    con: duckdb.DuckDBPyConnection, source: Path, max_attempts: int, base_delay: float
) -> None:
    """Attach the warehouse read-only, waiting out a writer the way
    Warehouse.connect does."""
    if not source.exists():
        raise FileNotFoundError(source)
    last_error: Exception | None = None
    for attempt in range(max_attempts):
        try:
            con.execute(f"ATTACH {_sql_path(source)} AS src (READ_ONLY)")
            return
        except duckdb.IOException as exc:  # a writer holds the lock
            last_error = exc
            time.sleep(base_delay * (attempt + 1))
    raise last_error or RuntimeError("warehouse attach failed")


def _objects(con: duckdb.DuckDBPyConnection, db: str) -> tuple[list[str], list[str]]:
    tables = con.execute(
        "SELECT schema_name || '.' || table_name FROM duckdb_tables() "
        "WHERE database_name = ? ORDER BY 1",
        [db],
    ).fetchall()
    views = con.execute(
        "SELECT schema_name || '.' || view_name FROM duckdb_views() "
        "WHERE database_name = ? AND NOT internal ORDER BY 1",
        [db],
    ).fetchall()
    return [t for (t,) in tables], [v for (v,) in views]


def _quoted(db: str, qualified: str) -> str:
    schema, name = qualified.split(".", 1)
    return f'{db}."{schema}"."{name}"'


def _count(con: duckdb.DuckDBPyConnection, db: str, qualified: str) -> int:
    (n,) = con.execute(f"SELECT count(*) FROM {_quoted(db, qualified)}").fetchone()  # type: ignore[misc]
    return int(n)


def verify_copy(con: duckdb.DuckDBPyConnection) -> dict[str, int]:
    """Row counts per table, once `dst` has every table and view of `src`
    with the same counts and every view answers. Writers are still shut out
    by the read-only attach, so `src` can't change in between."""
    src_tables, src_views = _objects(con, "src")
    dst_tables, dst_views = _objects(con, "dst")
    if src_tables != dst_tables or src_views != dst_views:
        missing = sorted(set(src_tables + src_views) - set(dst_tables + dst_views))
        raise SnapshotError(f"copy is missing {missing or 'nothing, but has extra objects'}")
    counts: dict[str, int] = {}
    for table in src_tables:
        src_rows, dst_rows = _count(con, "src", table), _count(con, "dst", table)
        if src_rows != dst_rows:
            raise SnapshotError(
                f"{table}: {src_rows} rows in the warehouse, {dst_rows} in the copy"
            )
        counts[table] = dst_rows
    for view in dst_views:
        _count(con, "dst", view)
    return counts


def take_snapshot(
    source: str | Path | None = None,
    directory: str | Path | None = None,
    *,
    taken_on: date,
    max_attempts: int = 40,
    base_delay: float = 0.2,
) -> dict[str, Any]:
    """Copy the warehouse into `directory`, verify it, swap it in and write
    its manifest. On any failure the previous copy stays and the half-built
    one is deleted. `taken_on` is the New York date the backup is filed
    under."""
    source = Path(source or DEFAULT_DB_PATH)
    directory = Path(directory or snapshot_dir())
    directory.mkdir(parents=True, exist_ok=True)
    final = directory / SNAPSHOT_NAME
    tmp = directory / (SNAPSHOT_NAME + ".tmp")
    _remove_db(tmp)

    started = time.monotonic()
    taken_at = datetime.now(UTC)
    con = duckdb.connect()  # in-memory: the warehouse is only attached
    try:
        con.execute(f"SET memory_limit = '{MEMORY_LIMIT}'")
        con.execute(f"SET temp_directory = {_sql_path(directory / SPILL_DIR)}")
        _attach_source(con, source, max_attempts, base_delay)
        con.execute(f"ATTACH {_sql_path(tmp)} AS dst")
        con.execute("COPY FROM DATABASE src TO dst")
        con.execute("CHECKPOINT dst")
        counts = verify_copy(con)
        (storage_version,) = con.execute(  # type: ignore[misc]
            "SELECT tags['storage_version'] FROM duckdb_databases() WHERE database_name = 'src'"
        ).fetchone()
    except BaseException:
        con.close()
        _remove_db(tmp)
        raise
    con.close()  # releases the shared lock before hashing

    if tmp.with_name(tmp.name + ".wal").exists():  # rows the swap would leave behind
        _remove_db(tmp)
        raise SnapshotError("the copy still has a WAL after CHECKPOINT")
    manifest = {
        "taken_on": taken_on.isoformat(),
        "taken_at": taken_at.isoformat(),
        "seconds": round(time.monotonic() - started, 1),
        "duckdb_version": duckdb.__version__,
        "storage_version": storage_version,
        "source_bytes": source.stat().st_size,
        "bytes": tmp.stat().st_size,
        "sha256": sha256_file(tmp),
        "tables": counts,
        "rows": sum(counts.values()),
    }
    os.replace(tmp, final)
    write_json_atomic(directory / MANIFEST_NAME, manifest)
    return manifest
