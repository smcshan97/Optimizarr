---
name: library-stats
description: Measure Optimizarr's real library from its live database — use when a decision, threshold or code comment needs numbers (growth rates, kept-original reasons, codec mix, target-quality results, encode speed) instead of guesses.
---

# Library stats

The live database is `data/optimizarr.db` (SQLite; gitignored). The app may be running against it, so open it **read-only** every time — a write here edits the user's real queue:

```bash
PYTHONIOENCODING=utf-8 "/c/Python314/python.exe" - <<'EOF'
import sqlite3
c = sqlite3.connect('file:data/optimizarr.db?mode=ro', uri=True)
c.row_factory = sqlite3.Row
# queries here
EOF
```

Get columns from the database itself (`pragma table_info(queue)`), not from memory — migrations add them often. The tables that answer most questions:

- `queue` — one row per file. `status` (pending / processing / completed / kept_original / failed / quarantined / cancelled), `current_specs` and `target_specs` (JSON), `file_size_bytes`, `error_message` (the human reason a file was kept/skipped), `tq_quality` / `tq_vmaf` / `tq_xpsnr`, `content_type`, `notice`.
- `history` — one row per finished encode: `original_size_bytes`, `new_size_bytes`, `encoding_time_seconds`, `codec`, `duration_seconds`, `preprocessed` (1 = upscale/3D).
- `profiles` — what each profile asks for (`codec`, `quality`, `target_vmaf`, `max_bitrate_kbps`, …).
- `settings` — key/value app settings.

Useful starting queries:

```sql
-- why files were kept as the original: messages start with per-file
-- numbers, so group on the rule after "source " (or the skip reason)
SELECT CASE WHEN instr(error_message, '; source ') > 0
            THEN substr(error_message, instr(error_message, '; source ') + 2)
            ELSE substr(error_message, 1, 40) END AS reason, count(*)
  FROM queue WHERE status = 'kept_original' GROUP BY reason ORDER BY 2 DESC;

-- size change of plain encodes, by output codec
SELECT codec, count(*), avg(new_size_bytes * 1.0 / original_size_bytes) AS ratio,
       sum(new_size_bytes > original_size_bytes) AS grew
  FROM history WHERE preprocessed = 0 AND original_size_bytes > 0 GROUP BY codec;

-- source codec mix of the pending queue
SELECT json_extract(current_specs, '$.codec') AS codec, count(*),
       avg(json_extract(current_specs, '$.bit_rate')) / 1e6 AS avg_mbps
  FROM queue WHERE status = 'pending' GROUP BY codec ORDER BY 2 DESC;
```

## Checking the running app

For "is X working since last night?", read the app's own record next to the DB:

- **Logs**: `logs/optimizarr.log` (rotated `.1`, `.2`…) holds boots (`Optimizarr v… starting`), `Transcode complete: … % space saved`, `Recovered N interrupted item(s)` and queue checks; `logs/devlog.jsonl` holds per-job events. Log times are **local**; DB timestamps (`completed_at`, `started_at`) are **UTC**, five hours ahead in winter.
- **Which code it runs**: compare the process start time with commit times — a commit made after the boot isn't running yet.
  ```powershell
  Get-CimInstance Win32_Process -Filter "name='python.exe'" | Select ProcessId,CreationDate
  ```
  ```bash
  git log -8 --format='%h %ci %s'
  ```
- **Replaying app logic** (a sort, an estimate) on live data: never import `app` against `data/optimizarr.db` — module init can write. Back the DB up to a scratch copy and point the app at it, from the repo root:
  ```bash
  "/c/Python314/python.exe" -c "import sqlite3; s=sqlite3.connect('file:data/optimizarr.db?mode=ro',uri=True); d=sqlite3.connect('$SCRATCH/live.db'); s.backup(d)"
  OPTIMIZARR_DB_PATH="$SCRATCH/live.db" PYTHONPATH=. "/c/Python314/python.exe" - <<'EOF'
  from app.database import db
  from app import queue_maintenance as qm
  EOF
  ```
  For the code an older boot ran: `git archive <sha> app | tar -x -C "$SCRATCH/old"`, then run from there with `PYTHONPATH=.`.
- **Encode-time estimates**: `estimate_accuracy.py` (beside this file) scores predicted vs actual for a history range, learning after each encode as the app does — `--from ID` or `--since DATE`, `--at SHA` for an older estimator, `--cold` to predict from earlier history only. Replaying encodes made under different profile settings (e.g. an old Auto preset) scores the fallback estimator, since those rows no longer count for the profile.

## Reporting

Give the query alongside the result, with the row count and date range it covers, so a number quoted in a commit or code comment ("measured on this library: …") can be re-run later. Say when a sample is small (the history table can be thin after a reset).
