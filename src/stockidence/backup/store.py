"""Where backups live. S3 on the box; a local directory in tests.

Both stores take the same keys, so the layout in upload.py is tested
without AWS. Keys look like S3 keys either way:
``warehouse/daily/dt=2026-11-29/stockidence.duckdb.zst``.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Protocol


class BackupStore(Protocol):
    def put_file(self, path: Path, key: str) -> None: ...

    def put_bytes(self, data: bytes, key: str) -> None: ...

    def copy(self, src_key: str, dst_key: str) -> None: ...

    def get_file(self, key: str, path: Path) -> None: ...

    def get_bytes(self, key: str) -> bytes: ...

    def exists(self, key: str) -> bool: ...


class S3BackupStore:
    """One bucket. Credentials and region come from boto3's usual chain:
    AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_DEFAULT_REGION in .env on
    the box, your own AWS login on a laptop."""

    def __init__(self, bucket: str, client: Any = None) -> None:
        self.bucket = bucket
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            import boto3  # only the backup job and restore need it

            self._client = boto3.client("s3")
        return self._client

    def put_file(self, path: Path, key: str) -> None:
        # multipart for large files; S3 checks every part's SHA-256
        self.client.upload_file(
            str(path), self.bucket, key, ExtraArgs={"ChecksumAlgorithm": "SHA256"}
        )

    def put_bytes(self, data: bytes, key: str) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ChecksumAlgorithm="SHA256")

    def copy(self, src_key: str, dst_key: str) -> None:
        """Server-side: nothing is downloaded. One request up to 5 GB."""
        self.client.copy_object(
            Bucket=self.bucket, Key=dst_key, CopySource={"Bucket": self.bucket, "Key": src_key}
        )

    def get_file(self, key: str, path: Path) -> None:
        self.client.download_file(self.bucket, key, str(path))

    def get_bytes(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def exists(self, key: str) -> bool:
        from botocore.exceptions import ClientError

        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return False
            raise
        return True


class LocalDirBackupStore:
    """A directory standing in for the bucket: keys become relative paths."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if not path.is_relative_to(self.root.resolve()):
            raise ValueError(f"key escapes the store: {key}")
        return path

    def _target(self, key: str) -> Path:
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def put_file(self, path: Path, key: str) -> None:
        shutil.copyfile(path, self._target(key))

    def put_bytes(self, data: bytes, key: str) -> None:
        self._target(key).write_bytes(data)

    def copy(self, src_key: str, dst_key: str) -> None:
        shutil.copyfile(self._path(src_key), self._target(dst_key))

    def get_file(self, key: str, path: Path) -> None:
        shutil.copyfile(self._path(key), path)

    def get_bytes(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()


def store_from_env() -> S3BackupStore | None:
    """The S3 store named by STOCKIDENCE_BACKUP_BUCKET; None when unset
    (laptops, CI), where the snapshot is still taken but not uploaded."""
    bucket = os.environ.get("STOCKIDENCE_BACKUP_BUCKET", "").strip()
    return S3BackupStore(bucket) if bucket else None
