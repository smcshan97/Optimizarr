# Optimizarr — open work

Ordered by priority. Each item ends on what "done" looks like. Strike items through (or delete them) when they ship, with the commit.

## 1. Check Smart sort's savings guesses against real results

Smart sort ranks by space freed ÷ encode time. The time half is measured (`estimate_accuracy.py`: x1.18 typical error once it learns, on the 26 encodes of 2026-11-27/28). The savings half never has been, and the one bad overnight pick was a savings miss: *Taimanin asagi 2*, 1080p60 H.264 at ~3.9 Mbps, took 2.0 h to free 0.05 GB (3.4%).

- Add `--savings` to `.claude/skills/library-stats/estimate_accuracy.py`: predicted vs actual bytes freed per encode, rebuilt from history (`original_size_bytes`, `duration_seconds`, `src_*`, profile).
- Score the flat table (before `6fbc634`) against the learned per-bitrate-band ratios (`6fbc634`, `scanner.learned_output_ratio`) on the same rows, with learning after each encode.
- Report typical error per bitrate band (`scanner.SIZE_BANDS_MBPS`), and whether the learned version would have ranked Taimanin below the savers that ran after it.

**Done when:** both estimators' savings error is quoted per band; any band where the learned ratio is worse than the table has a fix or a written reason it stays.

## 2. Keep pixel-based speed through a profile change

After a profile edit (or the Auto preset 6 → 7 change in `cc73b44`), the profile's old encodes stop counting and its estimate falls back to the per-second codec ratio, which ignores resolution, until 5 new encodes land. Meanwhile 4K60 files look ~10× cheaper than they are (*persistent-evil-desires* 0.20 h vs ~1.9 h) and jump the Smart order.

- Try: while a profile has fewer than 5 fresh samples, use its stale per-pixel speed (shape right, scale ~15% off) instead of the per-second fallback.
- Measure with `estimate_accuracy.py --from 6582` under the change; ship only if it beats x1.51.

**Done when:** the replay number is in the commit, either way.

## 3. Full codebase audit: efficiency, integrity, standards

A ranked findings report first, then fixes one at a time (each with a test, per `tdd`). Hot spots by size: `encoder.py` (2,143 lines), `upscaler.py` (1,412), `scanner.py` (1,207), `api/system_routes.py` (1,010), `web/static/js/app/queue.js` (931), `api/queue_routes.py`, `queue_maintenance.py`.

**Efficiency**
- Request paths that block the event loop or run per-item DB queries (N+1) on the 3,000+ row queue; time `/queue`, `/stats`, the queue ETA and `apply_sort` on a copy of the live DB.
- Work repeated after every encode (`after_encode` → `revalidate_queue` + full re-sort, `get_encode_speed_stats` with no cache) and anything re-probing files that haven't changed.
- Front-end polling and re-render cost on the queue page.

**Integrity**
- The replace-the-source path: an interrupted or failed finish never loses or half-replaces a source, and partial `_optimized` outputs are always cleaned up.
- DB consistency on the live data (read-only): orphaned history/queue rows, items stuck `processing`, rows whose file is gone, `current_specs` JSON that doesn't parse, profiles referenced by name that no longer exist (history joins on `profile_name`).
- Migrations 1–15 replay cleanly on a copy of the live DB and on an empty one.
- Error paths that swallow exceptions (`except Exception: pass`) where a failure should be visible.

**Standards**
- Code and UI use `GLOSSARY.md` terms; every keep/skip/replace rule matches ADR 0001/0002 (`encode-policy`).
- Dead code, duplicate helpers, settings read without the `optimizarr-setting` wiring.
- Test gaps on the riskiest seams (finalize/replace, held-for-space, migrations).
- No guardrail runs today: no CI workflow, no linter or pre-commit config. Propose the cheapest one (e.g. a GitHub Action running `pytest`, plus `ruff`).
- Stale docs: `NEXT_SESSION.md` still says 74 tests (now 389) and predates rounds 2–3; refresh or retire it.
- Security pass (`security-review`): auth, webhook keys, path handling on file endpoints.

Skills: `improve-codebase-architecture` (ranked report), `code-review` / `simplify`, `security-review`, `library-stats` for live numbers.

**Done when:** a findings report ranks every issue found by impact, with file:line and a measured number where one applies; the user picks which to fix; each fix ships with a test and the suite green.
