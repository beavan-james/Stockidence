"""/api/health reports the latest backup's age (BACKUPS.md, Health)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from stockidence.api.app import app
from stockidence.backup.status import LAST_BACKUP_NAME, backup_status

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def _record(directory, uploaded_at: datetime) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / LAST_BACKUP_NAME).write_text(
        json.dumps(
            {
                "taken_on": "2026-11-30",
                "key": "warehouse/daily/dt=2026-11-30/stockidence.duckdb.zst",
                "uploaded_at": uploaded_at.isoformat(),
            }
        )
    )


def test_a_recent_backup_is_fresh(tmp_path):
    _record(tmp_path, NOW - timedelta(hours=5))
    assert backup_status(tmp_path, NOW) == {"last": "2026-11-30", "age_hours": 5.0, "stale": False}


def test_a_backup_older_than_36_hours_is_stale(tmp_path):
    _record(tmp_path, NOW - timedelta(hours=37))
    assert backup_status(tmp_path, NOW)["stale"] is True


def test_no_backup_yet_or_an_unreadable_record_is_stale(tmp_path):
    assert backup_status(tmp_path, NOW) == {"last": None, "age_hours": None, "stale": True}
    (tmp_path / LAST_BACKUP_NAME).write_text("{not json")
    assert backup_status(tmp_path, NOW)["stale"] is True


def test_health_stays_ok_and_shows_no_bucket_details(tmp_path, monkeypatch):
    monkeypatch.setenv("STOCKIDENCE_SNAPSHOT_DIR", str(tmp_path))
    client = TestClient(app)

    body = client.get("/api/health").json()
    assert body == {"status": "ok", "backup": {"last": None, "age_hours": None, "stale": True}}

    _record(tmp_path, datetime.now(UTC))
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["backup"]["stale"] is False
    assert "warehouse/" not in response.text
