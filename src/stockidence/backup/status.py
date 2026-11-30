"""How old the latest backup is, for /api/health.

Reads the small file the upload writes after a backup lands, never S3, so a
health check costs one file read. Reports only the date and age: no bucket
or key leaves the box through this.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .snapshot import snapshot_dir

LAST_BACKUP_NAME = "last_backup.json"
# A day's backup plus room for one that waited behind a retrain.
STALE_AFTER = timedelta(hours=36)


def backup_status(directory: Path | None = None, now: datetime | None = None) -> dict[str, Any]:
    directory = Path(directory or snapshot_dir())
    now = now or datetime.now(UTC)
    try:
        last = json.loads((directory / LAST_BACKUP_NAME).read_text())
        taken_on = str(last["taken_on"])
        uploaded_at = datetime.fromisoformat(last["uploaded_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return {"last": None, "age_hours": None, "stale": True}
    age = now - uploaded_at
    return {
        "last": taken_on,
        "age_hours": round(age.total_seconds() / 3600, 1),
        "stale": age > STALE_AFTER,
    }
