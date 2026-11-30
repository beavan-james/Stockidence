"""Uploading the day's copy: key layout, tier copies, write order, and the
S3 store's calls (BACKUPS.md, Step 1). No AWS: a directory stands in for
the bucket."""

from __future__ import annotations

import json
from datetime import date

import pytest
from botocore.exceptions import ClientError

from stockidence.backup import upload as up
from stockidence.backup.snapshot import SNAPSHOT_NAME, sha256_file, take_snapshot
from stockidence.backup.store import LocalDirBackupStore, S3BackupStore, store_from_env
from stockidence.storage import Warehouse


def _snapshot(tmp_path, day: date):
    wh = Warehouse(tmp_path / "wh.duckdb")
    wh.init_schema()
    with wh.connect() as con:
        con.execute("INSERT INTO raw.raw_quotes VALUES ('AAPL', '{}', now())")
    out = tmp_path / "snapshots"
    take_snapshot(wh.path, out, taken_on=day)
    return out


class RecordingStore(LocalDirBackupStore):
    def __init__(self, root, fail_on: str | None = None):
        super().__init__(root)
        self.writes: list[str] = []
        self.fail_on = fail_on

    def _record(self, key):
        if self.fail_on and key.endswith(self.fail_on):
            raise ConnectionError("S3 went away")
        self.writes.append(key)

    def put_file(self, path, key):
        self._record(key)
        super().put_file(path, key)

    def put_bytes(self, data, key):
        self._record(key)
        super().put_bytes(data, key)

    def copy(self, src_key, dst_key):
        self._record(dst_key)
        super().copy(src_key, dst_key)


def test_a_weekday_backup_lands_under_daily_and_latest_comes_last(tmp_path):
    out = _snapshot(tmp_path, date(2026, 11, 30))  # a Monday
    store = RecordingStore(tmp_path / "bucket")

    result = up.upload_snapshot(out, store)

    daily = "warehouse/daily/dt=2026-11-30/"
    assert store.writes == [
        daily + "stockidence.duckdb.zst",
        daily + "manifest.json",
        "warehouse/latest.json",
    ]
    manifest = json.loads(store.get_bytes(daily + "manifest.json"))
    assert manifest["compressed_sha256"] == sha256_file(
        store._path(daily + "stockidence.duckdb.zst")
    )
    assert manifest["tables"]["raw.raw_quotes"] == 1
    assert json.loads(store.get_bytes("warehouse/latest.json"))["prefix"] == daily
    last = json.loads((out / up.LAST_BACKUP_NAME).read_text())
    assert last["taken_on"] == "2026-11-30" and last["tiers"] == ["daily"]
    assert result["key"] == daily + "stockidence.duckdb.zst"
    assert not (out / up.UPLOAD_NAME).exists()


@pytest.mark.parametrize(
    ("day", "tiers"),
    [
        (date(2026, 11, 30), ["daily"]),
        (date(2026, 11, 29), ["daily", "weekly"]),  # Sunday
        (date(2026, 12, 1), ["daily", "monthly"]),  # the 1st, a Tuesday
        (date(2026, 3, 1), ["daily", "weekly", "monthly"]),  # a Sunday the 1st
    ],
)
def test_sundays_and_the_first_are_kept_longer(day, tiers):
    assert up.tiers_for(day) == tiers


def test_a_sunday_backup_is_copied_to_weekly_before_latest(tmp_path):
    out = _snapshot(tmp_path, date(2026, 11, 29))
    store = RecordingStore(tmp_path / "bucket")

    up.upload_snapshot(out, store)

    weekly = "warehouse/weekly/dt=2026-11-29/"
    assert store.writes[2:] == [
        weekly + "stockidence.duckdb.zst",
        weekly + "manifest.json",
        "warehouse/latest.json",
    ]
    assert store.exists(weekly + "stockidence.duckdb.zst")


def test_a_failed_upload_leaves_latest_and_health_alone(tmp_path):
    out = _snapshot(tmp_path, date(2026, 11, 30))
    store = RecordingStore(tmp_path / "bucket", fail_on="manifest.json")

    with pytest.raises(ConnectionError):
        up.upload_snapshot(out, store)

    assert not store.exists("warehouse/latest.json")
    assert not (out / up.LAST_BACKUP_NAME).exists()
    assert not (out / up.UPLOAD_NAME).exists()
    assert (out / SNAPSHOT_NAME).exists()  # the fallback copy stays


def test_a_copy_that_doesnt_match_its_manifest_is_not_uploaded(tmp_path):
    out = _snapshot(tmp_path, date(2026, 11, 30))
    with (out / SNAPSHOT_NAME).open("ab") as handle:
        handle.write(b"damage")
    store = RecordingStore(tmp_path / "bucket")

    with pytest.raises(RuntimeError, match="doesn't match its manifest"):
        up.upload_snapshot(out, store)
    assert store.writes == []


def test_compression_round_trips(tmp_path):
    source = tmp_path / "data.bin"
    source.write_bytes(b"warehouse page " * 50_000)
    up.compress(source, tmp_path / "data.zst")
    up.decompress(tmp_path / "data.zst", tmp_path / "back.bin")
    assert (tmp_path / "back.bin").read_bytes() == source.read_bytes()
    assert (tmp_path / "data.zst").stat().st_size < source.stat().st_size // 10


def test_the_local_store_refuses_keys_outside_its_root(tmp_path):
    with pytest.raises(ValueError):
        LocalDirBackupStore(tmp_path / "bucket").put_bytes(b"x", "../outside.json")


class FakeS3:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def put_object(self, **kwargs):
        self.calls.append(("put_object", kwargs))

    def copy_object(self, **kwargs):
        self.calls.append(("copy_object", kwargs))

    def head_object(self, **kwargs):
        if kwargs["Key"].endswith("missing"):
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        if kwargs["Key"].endswith("forbidden"):
            raise ClientError({"Error": {"Code": "403"}}, "HeadObject")
        return {}


def test_the_s3_store_checksums_writes_and_copies_server_side():
    client = FakeS3()
    store = S3BackupStore("backups", client=client)

    store.put_bytes(b"{}", "warehouse/latest.json")
    store.copy("warehouse/daily/a", "warehouse/weekly/a")

    assert client.calls == [
        (
            "put_object",
            {
                "Bucket": "backups",
                "Key": "warehouse/latest.json",
                "Body": b"{}",
                "ChecksumAlgorithm": "SHA256",
            },
        ),
        (
            "copy_object",
            {
                "Bucket": "backups",
                "Key": "warehouse/weekly/a",
                "CopySource": {"Bucket": "backups", "Key": "warehouse/daily/a"},
            },
        ),
    ]


def test_the_s3_store_tells_missing_from_forbidden():
    store = S3BackupStore("backups", client=FakeS3())
    assert store.exists("warehouse/present")
    assert not store.exists("warehouse/missing")
    with pytest.raises(ClientError):
        store.exists("warehouse/forbidden")


def test_no_bucket_means_no_store(monkeypatch):
    monkeypatch.delenv("STOCKIDENCE_BACKUP_BUCKET", raising=False)
    assert store_from_env() is None
    monkeypatch.setenv("STOCKIDENCE_BACKUP_BUCKET", "stockidence-backups")
    store = store_from_env()
    assert store is not None and store.bucket == "stockidence-backups"
