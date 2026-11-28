"""How well did the encode-time estimator predict real encodes?

Replays plain (non-upscale) history rows through scanner.estimate_item_seconds
the way the app saw them: each encode is predicted from the history before
it, then learned from, as the app does after every encode. Prints predicted
vs actual time per encode plus the typical error factor. --cold predicts the
whole range from the history before it instead.

    "/c/Python314/python.exe" .claude/skills/library-stats/estimate_accuracy.py --from 6582
    ... --from 6582 --to 6607 --at 66908d7     # the estimator as of a commit
    ... --since 2026-11-27                       # by completed_at (UTC)

Never touches data/optimizarr.db or the repo: it backs the live DB up to a
temp copy and runs the chosen code (working tree by default) from a temp dir.
"""
import argparse
import json
import math
import os
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]


def _prepare(args) -> int:
    work = Path(tempfile.mkdtemp(prefix="est-acc-"))
    try:
        live = sqlite3.connect(f"file:{REPO / 'data' / 'optimizarr.db'}?mode=ro", uri=True)
        copy_path = work / "copy.db"
        dst = sqlite3.connect(copy_path)
        live.backup(dst)
        live.close()
        if args.since:
            row = dst.execute("SELECT min(id) FROM history WHERE completed_at >= ?",
                              (args.since,)).fetchone()
            if row[0] is None:
                print(f"No history rows completed on or after {args.since}.")
                return 1
            args.start = row[0]
        if args.start is None:
            print("Give --from ID or --since DATE.")
            return 1
        # The range to score, then trim history to what was known before it.
        rows = [dict(zip([d[0] for d in cur.description], r)) for cur in
                [dst.execute("SELECT h.*, p.id AS profile_id FROM history h "
                             "LEFT JOIN profiles p ON p.name = h.profile_name "
                             "WHERE h.id >= ? AND h.id <= ? ORDER BY h.id",
                             (args.start, args.end or 10**12))] for r in cur]
        dst.execute("DELETE FROM history WHERE id >= ?", (args.start,))
        dst.commit()
        dst.close()
        (work / "rows.json").write_text(json.dumps(rows))

        code = work / "code"
        code.mkdir()
        if args.at:
            archive = subprocess.run(["git", "-C", str(REPO), "archive", args.at, "app"],
                                     check=True, capture_output=True).stdout
            subprocess.run(["tar", "-x", "-C", str(code)], input=archive, check=True)
        else:
            shutil.copytree(REPO / "app", code / "app")
        env = dict(os.environ, OPTIMIZARR_DB_PATH=str(copy_path), PYTHONPATH=str(code),
                   PYTHONIOENCODING="utf-8")
        cmd = [sys.executable, __file__, "--score", str(work / "rows.json")]
        return subprocess.run(cmd + (["--cold"] if args.cold else []),
                              cwd=code, env=env, stderr=subprocess.DEVNULL).returncode
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _learn(h: dict):
    """Put a scored encode back into the copy's history, as the app did."""
    con = sqlite3.connect(os.environ["OPTIMIZARR_DB_PATH"])
    cols = [r[1] for r in con.execute("PRAGMA table_info(history)")]
    keep = [c for c in cols if c in h]
    con.execute(f"INSERT INTO history ({', '.join(keep)}) VALUES ({', '.join('?' * len(keep))})",
                [h[c] for c in keep])
    con.commit()
    con.close()


def _score(rows_path: str, cold: bool) -> int:
    from app.database import db
    from app.scanner import estimate_item_seconds
    rows = json.loads(Path(rows_path).read_text())
    stats = db.get_encode_speed_stats()
    errors = []
    for h in rows:
        if not cold:
            stats = db.get_encode_speed_stats()
            _learn(h)   # after predicting it below; stats were read first
        if h.get("preprocessed") or not h.get("duration_seconds"):
            continue   # upscale/3D plans aren't kept in history
        searched = h.get("tq_search_seconds")
        item = {
            "file_path": h["file_path"], "file_size_bytes": h["original_size_bytes"],
            "profile_id": h["profile_id"], "duration_seconds": h["duration_seconds"],
            "target_specs": {"codec": h["codec"]},
            # No search ran → the item already had its quality.
            "tq_quality": None if searched is not None else 1,
            "current_specs": {"duration": h["duration_seconds"], "width": h["src_width"],
                              "height": h["src_height"], "framerate": h["src_fps"],
                              "codec": h["src_codec"]},
        }
        predicted = estimate_item_seconds(item, stats) or 0.0
        actual = (h["encoding_time_seconds"] or 0) + (searched or 0)
        if predicted <= 0 or actual <= 0:
            continue
        errors.append(abs(math.log(predicted / actual)))
        res = f"{h['src_width']}x{h['src_height']}@{h['src_fps'] or 0:.0f}" if h["src_width"] else "?"
        print(f"{h['id']:>6} {str(h['completed_at'])[:16]} {(h['profile_name'] or '').strip()[:16]:16} "
              f"{res:14} pred {predicted / 3600:5.2f}h  actual {actual / 3600:5.2f}h  "
              f"x{predicted / actual:4.2f}  {Path(h['file_path']).name[:40]}")
    if not errors:
        print("No plain encodes with a duration in that range.")
        return 1
    print(f"\n{len(errors)} encodes, ids {rows[0]['id']}-{rows[-1]['id']}: typical error "
          f"x{math.exp(statistics.median(errors)):.2f} (median |log pred/actual|)")
    return 0


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--from", dest="start", type=int, help="first history id to score")
    p.add_argument("--to", dest="end", type=int, help="last history id (default: latest)")
    p.add_argument("--since", help="score rows completed on/after this UTC date instead")
    p.add_argument("--at", help="git commit whose estimator to use (default: working tree)")
    p.add_argument("--cold", action="store_true",
                   help="don't learn from encodes inside the range")
    p.add_argument("--score", help=argparse.SUPPRESS)
    a = p.parse_args()
    sys.exit(_score(a.score, a.cold) if a.score else _prepare(a))
