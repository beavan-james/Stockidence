# Warehouse Backups

The warehouse is the one piece of state that's expensive to rebuild: weeks
of backfill through rate-limited free-tier APIs. Today it has no copy
anywhere, and the site stalls whenever a long job holds DuckDB's lock. This
file is the governing spec for both fixes, which share one step:

1. **Daily snapshot and S3 backup** (build first). Once a day, a compacted,
   verified copy of the warehouse is written next to it and uploaded to S3.
2. **Snapshot fallback** (build second). When the live file is locked, the
   API reads that local copy instead of waiting.

Status (2026-11-30): Step 1 is on master (PR #34). It uploads nothing
until the bucket and the box's keys are set up (see Setup and first run).
Step 2 isn't started.

## Decisions

Agreed 2026-11-29. Sizes and costs updated 2026-11-30, when the warehouse
was 10 GB rather than the 1.5 GB they were first worked out from:

| Question | Decision |
|---|---|
| Order | Backup first. The fallback reuses the backup's local copy. |
| Fallback freshness | The daily copy: up to ~24 h old, ~28 h by the end of a Friday weekly refresh. No snapshots during a run. |
| Where | AWS S3 (off-site from Oracle; already on AWS for Route 53). Not free, about $2–3/month at 10 GB (see Cost). |
| Format | The compacted `.duckdb` file, zstd-compressed. One file restores the box, seeds the fallback and fills a laptop. |
| Retention | 14 dailies, Sunday's copy for 8 weeks, the 1st-of-month copy for 12 months: 34 copies, ~100 GB at 10 GB. |
| When | 03:15 New York time, daily. |
| Scope | The warehouse only. Dagster run history isn't backed up; schedules come back from code. |
| Proof | A CI round trip against a local fake bucket, plus one restore from S3 by hand after the first upload. |
| Alerting | `/api/health` reports the latest backup's age and flags it after 36 h. |
| AWS setup | A script in the repo that you run with your own AWS login. |

## Step 1: daily snapshot and S3 backup

### Snapshot

An in-memory DuckDB connection attaches the warehouse `READ_ONLY` and a new
file, then copies one into the other:

```sql
ATTACH '/app/data/stockidence.duckdb' AS src (READ_ONLY);
ATTACH '/app/data/snapshots/stockidence.snapshot.duckdb.tmp' AS dst;
COPY FROM DATABASE src TO dst;
CHECKPOINT dst;
```

- **Readers keep reading.** A read-only attach takes DuckDB's shared lock,
  so the API's read-only connections still open; only writers wait. Tested
  locally: another process opened the file read-only while it was held, and
  a read-write open got the usual `Could not set lock on file`.
- **No write connection.** The attach replays the WAL, so committed rows that
  haven't been checkpointed are in the copy. Nothing runs `CHECKPOINT` on the
  live file.
- **Compacted.** DuckDB files don't shrink after deletes; `COPY FROM
  DATABASE` writes only live data. On a laptop, with the October copy:
  1,493 MB in, 1,093 MB out, in 13.9 s, with all 39 tables, 5 views, 38
  primary keys and every NOT NULL intact, and row counts equal on the four
  largest tables.
- **Memory capped.** The connection sets `memory_limit = '1GB'`, so the copy
  can't crowd out the API. DuckDB streams the copy and spills to disk
  past the limit, and zstd compresses in a stream, so RAM use stays small.
- **Verified before use.** In the same session, while writers are still
  shut out, every table's row count in `dst` must match `src`, and each
  presentation view must answer a `count(*)`. If anything fails, the `.tmp`
  file is deleted, the current copy stays, and nothing is uploaded.
- **Swapped atomically.** `os.replace` moves the `.tmp` file over
  `data/snapshots/stockidence.snapshot.duckdb`. A reader that still has the
  old copy open keeps reading it; new opens get the new one. Nothing ever
  opens the copy read-write. So there's always a copy to fall back to,
  however long the next one takes. Before the first run, there's none.
- **Manifest.** `data/snapshots/manifest.json` records the snapshot time
  (UTC), the New York run date, the DuckDB version, the storage version
  (`v1.0.0+` today), source and snapshot bytes, the SHA-256 of the file, and
  every table's row count.

**On the box.** The live warehouse was 10 GB on 2026-11-30. If it compacts
like the October copy (73%), the snapshot is about 7 GB. Oracle rates
Balanced volumes at 480 KB/s per GB, about 60 MB/s on the 125 GB boot
volume. Reading 10 GB and writing 7 GB then takes about 5 minutes, or
about 2 if the warehouse is already in the page cache. These are estimates:
the first run's `warehouse_snapshot` entry records the real size and time
(see Measurements).

### Upload

A separate step that never opens DuckDB, so the shared lock is released
before any network work starts:

1. Compress the copy with zstd level 3 into `data/snapshots/upload.tmp`
   (the October copy on a laptop: 1,093 MB → 450 MB in 3.4 s on one core),
   streaming, so the whole file is never held in memory. At 10 GB, expect
   about 3 GB.
2. Upload with boto3's multipart transfer, with an S3 SHA-256 checksum.
3. Write the objects in this order, so `latest.json` never points at a
   partial upload:

```
s3://<bucket>/warehouse/daily/dt=2026-11-29/stockidence.duckdb.zst
s3://<bucket>/warehouse/daily/dt=2026-11-29/manifest.json
s3://<bucket>/warehouse/weekly/dt=2026-11-29/...    Sundays: server-side copy of the daily
s3://<bucket>/warehouse/monthly/dt=2026-12-01/...   1st of the month: same
s3://<bucket>/warehouse/latest.json                 written last
```

4. Delete `upload.tmp`, whether the upload succeeded or not, and write
   `data/snapshots/last_backup.json` (run date, key, bytes, uploaded at).

`dt` is the New York date the snapshot is taken, the same calendar as every
other schedule. A Saturday copy that waits behind the retrain until 07:30
is still filed under Saturday.

- **On failure** the step retries three times, ten minutes apart. The local
  copy has already been swapped, so the fallback is unaffected by S3
  problems.
- **Bucket unset** (laptops, CI): the step logs that it skipped the upload,
  and the snapshot is still taken. On the box, health then goes stale within
  36 h.
- **Retention** is set by S3 lifecycle rules per prefix, not by code:
  `daily/` expires after 14 days, `weekly/` after 56, `monthly/` after 365.
  Superseded versions (versioning is on) expire after 7 days.

### Job and schedule

`warehouse_backup`, 03:15 America/New_York, daily:

| Op | Pool | Holds DuckDB |
|---|---|---|
| `snapshot_warehouse_op` | `warehouse` | Read-only, for the copy and verification |
| `upload_snapshot_op` | none | Never |

- **The snapshot claims the pool** so it never lands inside a scheduled
  writer. On Saturdays and the 1st of a quarter it waits behind the retrain
  and runs around 07:30, just before `weekly_digest`, which then waits a
  few minutes for it.
- **The upload stays out of the pool**, like the summary model steps, so a
  slow upload never delays another job.
  `test_scheduled_and_retrain_ops_share_the_warehouse_pool` adds it to its
  out-of-pool set.
- **Site refreshes aren't pooled.** A `refresh_tickers` run that starts
  during the copy waits on its connection retries, 0.2 s × (1 + 2 + … + 40)
  = 164 s, then fails. At 10 GB the copy likely takes longer than that, so
  a lookup in the few minutes after 03:15 can fail to refresh. Reads aren't
  affected, and looking the ticker up again after the copy works. That's
  accepted at 03:15. If the first runs show failed refreshes, give
  `refresh_tickers` a longer wait.
- **Deploys wait for it.** `dagster_busy.py` reports busy for the few
  minutes it runs.
- **The schedule table** in NEWS_SUMMARIES.md gets a row: `warehouse_backup`
  | 03:15 daily | Briefly (read-only: readers continue, writers wait).

Each successful run also logs a Dagster `AssetMaterialization` for
`warehouse_snapshot`, with size, row total, duration and S3 key, so the UI
shows a timeline of backups.

### Health

`/api/health` keeps returning 200 with `"status": "ok"` so the deploy health
check never fails over a backup. It adds:

```json
{"status": "ok", "backup": {"last": "2026-11-29", "age_hours": 5.1, "stale": false}}
```

- It reads `last_backup.json`, never S3, so a health call costs a file read.
- It goes stale after 36 h. With no file at all, it reports
  `{"last": null, "stale": true}`.
- No bucket name or key appears in the response.

### Config

New `.env` keys (added to the README's Deploy list):

| Key | Purpose |
|---|---|
| `STOCKIDENCE_BACKUP_BUCKET` | Bucket name. Unset: no upload. |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | The write-only backup user's key (below). |
| `AWS_DEFAULT_REGION` | `us-east-1` (N. Virginia), next to the box's Oracle region, Ashburn. |
| `STOCKIDENCE_SNAPSHOT_DIR` | Optional. Defaults to `snapshots/` next to `STOCKIDENCE_DB`. |

New dependencies: `boto3` (S3) and `zstandard` (Python 3.12 has no zstd in
the standard library).

### AWS setup

`scripts/aws/setup_backup_bucket.sh` plus its policy JSON, run once by you
with your own AWS CLI login:

- **Bucket:** public access blocked, SSE-S3 default encryption, versioning on,
  the lifecycle rules above, and a bucket policy that denies non-TLS
  requests.
- **IAM user `stockidence-backup`:** `s3:PutObject`, `s3:GetObject` and
  `s3:AbortMultipartUpload` on `warehouse/*`, plus `s3:ListBucket` so a
  missing key answers 404 rather than 403 (a dated restore relies on that
  to try the next tier). It gets no delete or lifecycle permissions, so a
  compromised box can overwrite an object (and versioning keeps the old
  one) but can't erase backups. `tests/test_backup_aws.py` fails if the
  policy gains an action or the lifecycle days drift from this spec.
- **The access key** isn't created by the script. It ends by printing the one
  command that creates the key, so the secret appears only in your terminal,
  for the box's `.env`.
- **Cost** at 10 GB: if the warehouse compresses like the October copy
  (1.5 GB → 0.45 GB), each backup is about 3 GB. 34 are kept at once (14
  daily, 8 weekly, 12 monthly), so ~100 GB × $0.023 ≈ $2.30/month, plus a
  few cents in requests, and it grows with the warehouse. Superseded
  versions only build up when a day is re-run. Upload is free; a restore
  downloads about 3 GB, about $0.27 of egress.

### Restore

`python -m stockidence.backup.restore [--date YYYY-MM-DD | latest] [--to PATH] [--replace]`
is a module rather than a script, so it runs in the image, which holds the
package but not `scripts/`:

1. Download, check the SHA-256 against the manifest, decompress.
2. Open the restored file read-only and compare every table's row count with
   the manifest.
3. Refuse to overwrite an existing file unless `--replace` is given, which
   keeps the old file as `<name>.pre-restore`. A WAL next to it moves aside
   too, since DuckDB would otherwise replay it into the restored file.

A dated restore looks in `daily/`, then `weekly/`, then `monthly/`, since
dailies expire first.

On the box, stop `api`, `dagster-code`, `dagster-daemon` and
`dagster-webserver` first, then run it in a one-off container:

```bash
docker compose run --rm --no-deps dagster-code python -m stockidence.backup.restore --replace
```

On a laptop, restoring to `data/stockidence.duckdb`
replaces "copy the warehouse up" in the README's first-boot steps.

**Drill:** after the first upload, restore `latest` to a scratch path on a
laptop and open it. It needs about 15 GB free there: the 3 GB download and
the 10 GB file exist together for a moment. Record the date and how long it
took in Measurements.

### Tests

These run in CI with no AWS access. A `LocalDirBackupStore` implements the
same interface as the S3 store.

- A snapshot of a small warehouse built by `init_schema` has every table and
  view, equal row counts, and a correct manifest.
- During a snapshot, a read-only connection in another process reads, and a
  read-write one is refused. This pins down the trade-off.
- A reader holding the old copy keeps reading after the swap.
- A failed verification leaves the current copy and uploads nothing.
- Against the local store: the key layout is right, `latest.json` is written
  last, and Sunday's and the 1st's copies are made.
- A round trip (snapshot → compress → store → restore) gives equal row
  counts and a matching SHA-256.
- Definitions: the schedule is 03:15 New York time, the snapshot op is in the
  pool and the upload op isn't.
- Health reads `last_backup.json`, goes stale after 36 h, and handles a
  missing file.

### Setup and first run

My SSH session is blocked, so these are yours to run:

1. **Region.** This should print `us-ashburn-1`, which puts the bucket in
   `us-east-1`. If it doesn't, pass the nearest AWS region to the setup
   script.

   ```bash
   ssh stockidence 'curl -s -H "Authorization: Bearer Oracle" http://169.254.169.254/opc/v2/instance/ | grep -i region'
   ```

2. **Disk.**

   ```bash
   ssh stockidence 'df -h ~/Stockidence/data && free -h && ls -lh ~/Stockidence/data/stockidence.duckdb'
   ```

   The space is disk, not memory. Until the swap, yesterday's copy and the
   new `.tmp` exist side by side (about 7 GB each at 10 GB). After the
   swap, the copy and the compressed upload (about 3 GB) exist together.
   Allow 20 GB, because once step 2 lands, an API reader can keep the old
   copy on disk past the swap. Between runs, the one copy stays. 92 GB was
   free on 2026-11-30. `free -h` shows whether the warehouse fits in the
   page cache, which decides how fast the copy runs. Don't time a test copy
   on the box: one staged in `/tmp` filled its disk on 2026-11-30. The
   first run measures it.

3. **Bucket and user.** With your own AWS CLI login
   (`aws sts get-caller-identity` checks it), from the repo root:

   ```bash
   scripts/aws/setup_backup_bucket.sh <bucket-name>
   ```

4. **Key.** `aws iam create-access-key --user-name stockidence-backup`, then
   the four keys in Config go in `~/Stockidence/.env` on the box.
   Containers read `.env` only when they're created, so if you add it after
   a deploy, run `docker compose up -d` on the box while Dagster is idle.
5. **First run.** At 03:15 New York time, or launch `warehouse_backup` from
   the Dagster UI while nothing else is running. Then `/api/health` shows
   `"stale": false`, and the bucket has `warehouse/daily/dt=<date>/`.
6. **Drill.** See Restore.

### Measurements

Fill in the box column from the first run's `warehouse_snapshot` and
`warehouse_backup` entries, and the drill.

| | October copy, laptop | Box, first run |
|---|---|---|
| Live file | 1,493 MB | |
| Snapshot | 1,093 MB in 13.9 s | |
| Compressed | 450 MB in 3.4 s | |
| Upload | | |
| Restore drill | | |

### Build order

Built in this order, one commit per step, and merged in PR #34:

1. `snapshot_warehouse()`: copy, verification, swap and manifest, with tests.
2. Backup store (S3 and local dir), compression and upload, with tests.
3. The `warehouse_backup` job and schedule, definitions tests, and the
   schedule table row.
4. The `/api/health` backup field, with tests.
5. `stockidence.backup.restore`, the round-trip test, and README updates
   (keys, first boot, restore).
6. `scripts/aws/setup_backup_bucket.sh` and its policies.

## Step 2: snapshot fallback

Built once step 1 is live and the copy exists on the box. Every API read
already goes through `read_connect` in `service/warehouse.py`, so the change
is in one place:

1. **Try the live file briefly.** Give it ~1 s (about three attempts)
   instead of ~11 s. On a lock `IOException` only, open
   `data/snapshots/stockidence.snapshot.duckdb` read-only. That open never
   waits: nothing holds the copy for writing.
2. **Cap request time.** Shrink `_resilient`'s sleeps so no request can take
   the ~70 s it can today.
3. **Demo data only without a warehouse.** Serve it only when the warehouse
   file is missing, never because of a lock. Fix `is_warehouse_reachable`,
   which reports a locked file as missing today.
4. **Mark snapshot reads.** A context variable marks reads served from the
   copy, and middleware adds `X-Data-Snapshot: <run date>` to the response.
5. **No pointless refreshes.** While reads come from the copy,
   `rating_service` doesn't launch `refresh_tickers` for a ticker the copy
   already has, since the run would only queue behind the lock. A ticker
   the copy doesn't have still launches one.
6. **Tests.** While another process holds the write lock, the API answers
   from the copy within ~2 s. Demo data never appears while the file exists.

Known limits: the copy is up to ~24 h old (~28 h at the end of a Friday
weekly refresh), and during contention one page can mix live and copied
responses, panel by panel.

Still to confirm when step 2 starts (both proposed 2026-11-28):

- A locked file with no copy yet returns 503, not demo data.
- Snapshot reads are marked by the header only, with no "as of" note in the
  UI.

## Later

- Snapshot as the first step of each retrain, so one that damages data can
  be rolled back to just before it.
- A weekly job that downloads the latest backup and checks it against its
  manifest.
- Backing up `dagster_home` (run history).
- If the bill grows: a lifecycle rule that moves `monthly/` copies to S3
  Glacier Instant Retrieval after 30 days, at about a sixth of the price.
- Splitting `weekly_model_refresh` into chunked ops (the follow-up from the
  2026-11-28 pool fix), which would also let snapshots run between chunks.
