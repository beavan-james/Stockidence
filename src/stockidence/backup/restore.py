"""Download a backup, check it, and put it in place.

    python -m stockidence.backup.restore [--date YYYY-MM-DD | latest] [--to PATH] [--replace]

The download must match its manifest's SHA-256, before and after
decompressing, and every table's row count must match the manifest, before
anything is moved. An existing file is only replaced with --replace, and is
kept as <name>.pre-restore. Its WAL moves aside too: left in place, DuckDB
would replay it into the restored file.

On the box, stop api, dagster-code, dagster-daemon and dagster-webserver
first, then run it in a one-off container (BACKUPS.md, Restore).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import duckdb

from ..storage import DEFAULT_DB_PATH
from .snapshot import sha256_file
from .store import BackupStore, store_from_env
from .upload import LATEST_KEY, MANIFEST_KEY_NAME, OBJECT_NAME, backup_prefix, decompress

TIERS = ("daily", "weekly", "monthly")


class RestoreError(RuntimeError):
    """The backup didn't check out; nothing was moved."""


def find_backup(store: BackupStore, day: str = "latest") -> str:
    """The prefix holding `day`'s backup: latest.json's, or the first tier
    that still keeps that date (dailies expire after 14 days)."""
    if day == "latest":
        return json.loads(store.get_bytes(LATEST_KEY))["prefix"]
    for tier in TIERS:
        prefix = backup_prefix(tier, day)
        if store.exists(prefix + MANIFEST_KEY_NAME):
            return prefix
    raise LookupError(f"no backup kept for {day}")


def check_counts(path: Path, expected: dict[str, int]) -> None:
    with duckdb.connect(str(path), read_only=True) as con:
        for table, rows in expected.items():
            schema, name = table.split(".", 1)
            (found,) = con.execute(f'SELECT count(*) FROM "{schema}"."{name}"').fetchone()  # type: ignore[misc]
            if found != rows:
                raise RestoreError(f"{table}: {found} rows restored, {rows} in the manifest")


def _sidecar(path: Path, suffix: str) -> Path:
    return path.with_name(path.name + suffix)


def restore(
    store: BackupStore, dest: Path, *, day: str = "latest", replace: bool = False
) -> dict[str, Any]:
    dest = Path(dest)
    if dest.exists() and not replace:
        raise FileExistsError(f"{dest} exists; pass --replace to keep it as .pre-restore")
    prefix = find_backup(store, day)
    manifest = json.loads(store.get_bytes(prefix + MANIFEST_KEY_NAME))

    dest.parent.mkdir(parents=True, exist_ok=True)
    packed, unpacked = _sidecar(dest, ".restore.zst"), _sidecar(dest, ".restore")
    try:
        store.get_file(prefix + OBJECT_NAME, packed)
        if sha256_file(packed) != manifest["compressed_sha256"]:
            raise RestoreError("the download doesn't match its manifest")
        decompress(packed, unpacked)
        packed.unlink()
        if sha256_file(unpacked) != manifest["sha256"]:
            raise RestoreError("the decompressed file doesn't match its manifest")
        check_counts(unpacked, manifest["tables"])

        if dest.exists():
            os.replace(dest, _sidecar(dest, ".pre-restore"))
        wal = _sidecar(dest, ".wal")
        if wal.exists():
            os.replace(wal, _sidecar(dest, ".pre-restore.wal"))
        os.replace(unpacked, dest)
    finally:
        for leftover in (packed, unpacked, _sidecar(unpacked, ".wal")):
            leftover.unlink(missing_ok=True)
    return {**manifest, "prefix": prefix, "restored_to": str(dest)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Restore the warehouse from its S3 backup.")
    parser.add_argument("--date", default="latest", help="YYYY-MM-DD, or latest (default)")
    parser.add_argument("--to", default=DEFAULT_DB_PATH, help="where to put it (STOCKIDENCE_DB)")
    parser.add_argument("--replace", action="store_true", help="replace an existing file")
    args = parser.parse_args(argv)

    from dotenv import load_dotenv

    from ..config import repo_root

    load_dotenv(repo_root() / ".env")  # bucket and keys, on a laptop
    store = store_from_env()
    if store is None:
        print("STOCKIDENCE_BACKUP_BUCKET is not set", file=sys.stderr)
        return 2
    try:
        done = restore(store, Path(args.to), day=args.date, replace=args.replace)
    except (FileExistsError, LookupError, RestoreError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(
        f"restored the {done['taken_on']} backup ({done['rows']} rows, "
        f"{len(done['tables'])} tables) to {done['restored_to']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
