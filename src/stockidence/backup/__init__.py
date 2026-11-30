"""Daily warehouse snapshot, its S3 backup and restore (BACKUPS.md).

snapshot — compacted, verified local copy of the warehouse
store    — where backups live: S3, or a local directory for tests
upload   — compress the copy and upload it with its manifest
restore  — download a backup, check it and put it in place
status   — the latest backup's age, for /api/health
"""
