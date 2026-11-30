"""Compress the day's copy and upload it with its manifest.

Never opens DuckDB: the copy is a finished file by now, so the shared lock
is long released before any network work starts. Objects are written in
an order that keeps ``latest.json`` from pointing at a partial upload:

    warehouse/daily/dt=<date>/stockidence.duckdb.zst
    warehouse/daily/dt=<date>/manifest.json
    warehouse/weekly/dt=<date>/...    Sundays: server-side copy of the daily
    warehouse/monthly/dt=<date>/...   the 1st of the month: the same
    warehouse/latest.json             last

Retention is the bucket's lifecycle rules per prefix (scripts/aws), not
this code: the backup user can't delete anything.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import zstandard

from .snapshot import SNAPSHOT_NAME, read_manifest, sha256_file, write_json_atomic
from .store import BackupStore

PREFIX = "warehouse"
OBJECT_NAME = "stockidence.duckdb.zst"
MANIFEST_KEY_NAME = "manifest.json"
LATEST_KEY = f"{PREFIX}/latest.json"
UPLOAD_NAME = "upload.tmp"
LAST_BACKUP_NAME = "last_backup.json"
ZSTD_LEVEL = 3


def backup_prefix(tier: str, day: date | str) -> str:
    return f"{PREFIX}/{tier}/dt={day}/"


def tiers_for(day: date) -> list[str]:
    """daily always; weekly on Sundays; monthly on the 1st."""
    tiers = ["daily"]
    if day.weekday() == 6:
        tiers.append("weekly")
    if day.day == 1:
        tiers.append("monthly")
    return tiers


def compress(source: Path, target: Path) -> None:
    """zstd level 3, one thread, streamed: the file is never held in memory."""
    cctx = zstandard.ZstdCompressor(level=ZSTD_LEVEL, write_checksum=True)
    with source.open("rb") as fin, target.open("wb") as fout:
        cctx.copy_stream(fin, fout, size=source.stat().st_size)


def decompress(source: Path, target: Path) -> None:
    with source.open("rb") as fin, target.open("wb") as fout:
        zstandard.ZstdDecompressor().copy_stream(fin, fout)


def upload_snapshot(directory: Path, store: BackupStore) -> dict[str, Any]:
    """Upload the copy in `directory` under its manifest's date. Refuses a
    copy whose SHA-256 doesn't match its manifest (another snapshot swapped
    in meanwhile, or a damaged file)."""
    manifest = read_manifest(directory)
    copy = directory / SNAPSHOT_NAME
    if sha256_file(copy) != manifest["sha256"]:
        raise RuntimeError("the copy on disk doesn't match its manifest; not uploading it")

    day = date.fromisoformat(manifest["taken_on"])
    daily = backup_prefix("daily", day)
    packed = directory / UPLOAD_NAME
    try:
        compress(copy, packed)
        uploaded = {
            **manifest,
            "compressed_bytes": packed.stat().st_size,
            "compressed_sha256": sha256_file(packed),
            "key": daily + OBJECT_NAME,
        }
        store.put_file(packed, daily + OBJECT_NAME)
    finally:
        packed.unlink(missing_ok=True)
    store.put_bytes(
        json.dumps(uploaded, indent=2, sort_keys=True).encode(), daily + MANIFEST_KEY_NAME
    )

    tiers = tiers_for(day)
    for tier in tiers[1:]:
        for name in (OBJECT_NAME, MANIFEST_KEY_NAME):
            store.copy(daily + name, backup_prefix(tier, day) + name)

    uploaded_at = datetime.now(UTC).isoformat()
    pointer = {"taken_on": manifest["taken_on"], "prefix": daily, "uploaded_at": uploaded_at}
    store.put_bytes(json.dumps(pointer, indent=2).encode(), LATEST_KEY)

    write_json_atomic(
        directory / LAST_BACKUP_NAME,
        {
            "taken_on": manifest["taken_on"],
            "key": uploaded["key"],
            "tiers": tiers,
            "compressed_bytes": uploaded["compressed_bytes"],
            "uploaded_at": uploaded_at,
        },
    )
    return {**uploaded, "tiers": tiers, "uploaded_at": uploaded_at}
