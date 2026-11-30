"""The bucket setup in scripts/aws agrees with the code that writes to it:
the lifecycle rules cover every tier upload.py writes, and the backup user
can read and write backups but never delete them (BACKUPS.md, AWS setup)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from stockidence.backup.upload import LATEST_KEY, PREFIX

AWS = Path(__file__).resolve().parents[1] / "scripts" / "aws"


def _json(name: str) -> dict:
    return json.loads((AWS / name).read_text())


def test_each_tier_expires_as_agreed():
    rules = {r["Filter"]["Prefix"]: r for r in _json("lifecycle.json")["Rules"]}
    days = {
        tier: rules[f"{PREFIX}/{tier}/"]["Expiration"]["Days"]
        for tier in ("daily", "weekly", "monthly")
    }
    assert days == {"daily": 14, "weekly": 56, "monthly": 365}
    assert rules[LATEST_KEY]["NoncurrentVersionExpiration"]["NoncurrentDays"] == 7
    assert all(r["Status"] == "Enabled" for r in rules.values())


def test_the_backup_user_cannot_delete_or_change_retention():
    statements = _json("backup-user-policy.json")["Statement"]
    actions = {
        action
        for s in statements
        for action in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])
    }
    assert actions == {"s3:PutObject", "s3:GetObject", "s3:AbortMultipartUpload", "s3:ListBucket"}
    objects = next(s for s in statements if "s3:PutObject" in s["Action"])
    assert objects["Resource"] == f"arn:aws:s3:::__BUCKET__/{PREFIX}/*"


def test_the_bucket_refuses_plain_http():
    (deny,) = _json("bucket-policy.json")["Statement"]
    assert deny["Effect"] == "Deny"
    assert deny["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}


def test_the_setup_script_parses():
    subprocess.run(["bash", "-n", str(AWS / "setup_backup_bucket.sh")], check=True)
