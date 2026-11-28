"""Encode history, speed learning and statistics."""
from typing import List, Dict


class HistoryMixin:
    """Database methods: encode history, speed learning and statistics."""

    # History and Statistics
    # Optional speed metrics (migration 15); NULL when not supplied.
    _SPEED_METRIC_COLUMNS = ('src_width', 'src_height', 'src_fps', 'src_codec',
                             'src_bit_depth', 'src_bitrate_kbps', 'concurrent_jobs',
                             'tq_search_seconds', 'profile_fingerprint')

    def add_history(self, **kwargs) -> int:
        """Add a history record."""
        metrics = tuple(kwargs.get(c) for c in self._SPEED_METRIC_COLUMNS)
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"""
                INSERT INTO history (file_path, profile_name, original_size_bytes, new_size_bytes,
                                     savings_bytes, encoding_time_seconds, codec, container,
                                     duration_seconds, preprocessed, pre_work_mpf,
                                     {', '.join(self._SPEED_METRIC_COLUMNS)})
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?{', ?' * len(self._SPEED_METRIC_COLUMNS)})
            """, (
                kwargs.get('file_path'),
                kwargs.get('profile_name'),
                kwargs.get('original_size_bytes', 0),
                kwargs.get('new_size_bytes', 0),
                kwargs.get('savings_bytes', 0),
                kwargs.get('encoding_time_seconds', 0),
                kwargs.get('codec'),
                kwargs.get('container'),
                kwargs.get('duration_seconds', 0),
                1 if kwargs.get('preprocessed') else 0,
                kwargs.get('pre_work_mpf', 0) or 0,
            ) + metrics)
            # A new result can move a band's output ratio: learn afresh.
            self._output_ratio_cache = None
            return cursor.lastrowid
    
    # Sanity bounds for plain-encode speed ratios. History rows written
    # before encode time was measured around the HandBrake phase alone
    # include upscale phases / thermal pauses / sleep (ratios up to ~4900×);
    # the median absorbs most of that, the clamp catches the rest.
    _RATIO_MIN = 0.05
    _RATIO_MAX = 100.0
    # Upscale/stereo rows above this are dropped, not clamped: they are
    # legacy wall-clock times (a 34s clip "taking" 46h, a 700s one 35 days),
    # not speeds. There are too few upscale rows for a median to outvote
    # them, and a clamped 100× still sinks every upscale in Fastest First,
    # so none ever runs to correct it. The slowest real job (×4 to 4K at
    # ~1 fps, then encoding 16× the pixels) is well under this; the one
    # upscale timed by the pause-aware clock ran at 4.1×.
    _PRE_RATIO_MAX = 100.0
    # Profiles sharing a codec still differ ~2.5× in speed (preset, quality,
    # filters): Nov 2026, two AV1 profiles ran at 0.32× and 0.82× realtime.
    _MIN_PROFILE_SAMPLES = 5
    # Plain-encode medians use only each group's latest encodes. Replaying
    # Oct 15–Nov 27 2026 history, the last 50 per profile cut the typical
    # estimate error from 1.87× to 1.49× (last 200: 1.64×; all-time: worse),
    # because speed shifts with presets and hardware. Each finished encode
    # re-sorts the queue (queue_maintenance.after_encode), so this follows.
    _RECENT_SAMPLES = 50

    def get_encode_speed_stats(self) -> Dict:
        """Encode speed ratios learned from history.

        Ratio = encode seconds per second of video (2.0 means a 1-hour video
        takes ~2 hours). Grouped by target codec since speed differs wildly
        between e.g. NVENC H.265 and software AV1. Uses the MEDIAN of per-row
        ratios, not the mean — a single polluted row (machine slept, legacy
        wall-clock timing) shifts a mean arbitrarily far but barely moves a
        median. Only rows with a known duration count.

        Preprocessed jobs (AI upscale / stereo phases) are their own group:
        their times are many× a plain encode and would poison the plain-encode
        numbers, but as a separate ratio they make fastest/slowest-first rank
        upscale items realistically.

        Plain encodes are also grouped by profile id, which is the better
        predictor once a profile has a few encodes behind it.

        Returns {'overall': float|None, 'by_codec': {codec: float},
                 'by_profile': {profile_id: float}, 'samples': int, 'preprocessed': float|None,
                 'preprocessed_samples': int,
                 'pre_seconds_per_mpf': float|None, 'pre_mpf_samples': int}.
        """
        import statistics as _stats
        from app.scanner import source_work_mpf, profile_speed_fingerprint
        with self.get_read_connection() as conn:
            cursor = conn.cursor()
            # History stores the profile's NAME at encode time; the queue
            # holds its id. Join on the name so a queue item can look up its
            # own profile's speed (a renamed profile starts learning afresh).
            cursor.execute("""
                SELECT h.codec, COALESCE(h.preprocessed, 0) AS preprocessed,
                       COALESCE(h.pre_work_mpf, 0) AS pre_work_mpf,
                       h.encoding_time_seconds, h.duration_seconds, p.id AS profile_id,
                       h.src_width, h.src_height, h.src_fps, h.profile_fingerprint,
                       h.tq_search_seconds,
                       CAST(h.encoding_time_seconds AS REAL) / h.duration_seconds AS ratio
                FROM history h
                LEFT JOIN profiles p ON p.name = h.profile_name
                WHERE h.encoding_time_seconds > 0 AND h.duration_seconds > 0
                ORDER BY h.id
            """)
            rows = cursor.fetchall()
            cursor.execute("SELECT * FROM profiles")
            current_fp = {p['id']: profile_speed_fingerprint(dict(p))
                          for p in cursor.fetchall()}
            plain_by_codec: Dict[str, list] = {}
            plain_by_profile: Dict[int, list] = {}
            spmpf_by_profile: Dict[int, list] = {}
            tq_by_profile: Dict[int, list] = {}
            plain_all: list = []
            pre_all: list = []
            pre_mpf: list = []
            for row in rows:
                if row['preprocessed']:
                    if row['ratio'] > self._PRE_RATIO_MAX:
                        continue
                    pre_all.append(row['ratio'])
                    # Seconds of AI work per megapixel-frame — the only figure
                    # that transfers between an upscale of a 480p short and one
                    # of a 4K feature. Duration-based ratios do not.
                    if row['pre_work_mpf'] > 0:
                        pre_mpf.append(row['encoding_time_seconds'] / row['pre_work_mpf'])
                else:
                    plain_by_codec.setdefault(row['codec'] or '', []).append(row['ratio'])
                    # Encoded under settings the profile no longer has: says
                    # nothing about its speed today (NULL = before tracking).
                    stale = (row['profile_fingerprint'] is not None and
                             row['profile_fingerprint'] != current_fp.get(row['profile_id']))
                    if row['profile_id'] is not None and not stale:
                        plain_by_profile.setdefault(row['profile_id'], []).append(row['ratio'])
                        # Seconds per source megapixel-frame, when the encode
                        # recorded its source size (migration 15 onward).
                        work = source_work_mpf({
                            'width': row['src_width'], 'height': row['src_height'],
                            'framerate': row['src_fps'],
                            'duration': row['duration_seconds']})
                        if work > 0:
                            spmpf_by_profile.setdefault(row['profile_id'], []).append(
                                row['encoding_time_seconds'] / work)
                        if (row['tq_search_seconds'] or 0) > 0:
                            tq_by_profile.setdefault(row['profile_id'], []).append(
                                row['tq_search_seconds'])
                    plain_all.append(row['ratio'])

        def _clamped_median(ratios):
            # Rows come oldest-first: only the latest few speak for today's
            # presets and hardware.
            recent = ratios[-self._RECENT_SAMPLES:]
            return max(self._RATIO_MIN, min(self._RATIO_MAX, _stats.median(recent)))

        by_codec = {codec: _clamped_median(r) for codec, r in plain_by_codec.items()}
        # A profile needs a few encodes before its own median beats the
        # codec's; until then the codec figure stands in.
        by_profile = {pid: _clamped_median(r) for pid, r in plain_by_profile.items()
                      if len(r) >= self._MIN_PROFILE_SAMPLES}
        # Per-pixel speed beats the per-second ratio once a profile has a few
        # encodes that recorded their source size (4K60 vs 480p24 is ~50×).
        by_profile_spmpf = {pid: _stats.median(r[-self._RECENT_SAMPLES:])
                            for pid, r in spmpf_by_profile.items()
                            if len(r) >= self._MIN_PROFILE_SAMPLES}
        overall = _clamped_median(plain_all) if plain_all else None
        preprocessed = _stats.median(pre_all) if pre_all else None
        return {
            'overall': overall,
            'by_codec': by_codec,
            'by_profile': by_profile,
            'by_profile_spmpf': by_profile_spmpf,
            # Quality-search seconds per item, for profiles with a VMAF target
            # (only current-settings rows, so switching it off clears this).
            'by_profile_tq_seconds': {pid: _stats.median(r[-self._RECENT_SAMPLES:])
                                      for pid, r in tq_by_profile.items() if len(r) >= 3},
            'samples': len(plain_all),
            'preprocessed': preprocessed,
            'preprocessed_samples': len(pre_all),
            'pre_seconds_per_mpf': _stats.median(pre_mpf) if pre_mpf else None,
            'pre_mpf_samples': len(pre_mpf),
        }

    # Size learning leaves out encodes finished before this date: until then
    # a conversion that came out bigger was discarded (1b986ea, ADR 0001)
    # and never reached history, so those rows overstate savings.
    SIZE_LEARNING_SINCE = '2026-10-20'
    _OUTPUT_RATIO_TTL = 600.0

    def get_output_ratio_stats(self) -> Dict:
        """Output size / source size of plain encodes, by source-bitrate band
        (scanner.bitrate_band of the whole file's Mbps).

        Returns {'by_profile': {(profile_id, band): (ratio, n)},
                 'by_codec': {(target_codec, band): (ratio, n)}}, where ratio
        is the band's total output bytes / total source bytes (whole files,
        audio included): what predicts the bytes a queue will free. A
        profile counts only encodes made under its current settings, as for
        speed. Cached for a few minutes; add_history clears it.
        """
        import time as _time
        from app.scanner import bitrate_band, profile_speed_fingerprint
        cached = getattr(self, '_output_ratio_cache', None)
        if cached and _time.monotonic() - cached[0] < self._OUTPUT_RATIO_TTL:
            return cached[1]
        with self.get_read_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT h.codec, h.original_size_bytes, h.new_size_bytes,
                       h.duration_seconds, h.profile_fingerprint, p.id AS profile_id
                FROM history h
                LEFT JOIN profiles p ON p.name = h.profile_name
                WHERE COALESCE(h.preprocessed, 0) = 0
                  AND h.original_size_bytes > 0 AND h.new_size_bytes > 0
                  AND h.duration_seconds > 0 AND h.completed_at >= ?
            """, (self.SIZE_LEARNING_SINCE,))
            rows = cursor.fetchall()
            cursor.execute("SELECT * FROM profiles")
            current_fp = {p['id']: profile_speed_fingerprint(dict(p))
                          for p in cursor.fetchall()}
        sums: Dict[str, Dict] = {'by_profile': {}, 'by_codec': {}}
        for row in rows:
            band = bitrate_band(row['original_size_bytes'] * 8
                                / row['duration_seconds'] / 1e6)
            keys = [('by_codec', (row['codec'] or '', band))]
            stale = (row['profile_fingerprint'] is not None and
                     row['profile_fingerprint'] != current_fp.get(row['profile_id']))
            if row['profile_id'] is not None and not stale:
                keys.append(('by_profile', (row['profile_id'], band)))
            for group, key in keys:
                acc = sums[group].setdefault(key, [0, 0, 0])
                acc[0] += row['new_size_bytes']
                acc[1] += row['original_size_bytes']
                acc[2] += 1
        stats = {group: {key: (acc[0] / acc[1], acc[2]) for key, acc in d.items()}
                 for group, d in sums.items()}
        self._output_ratio_cache = (_time.monotonic(), stats)
        return stats

    def get_pending_duration_by_codec(self) -> List[Dict]:
        """Sum of video durations for pending queue items, per target codec
        and profile.

        Feeds the total-queue-ETA estimate: each group's duration is
        multiplied by its profile's (else codec's) encode speed ratio. ``unknown_count`` is
        the number of items whose duration is unrecorded (no ETA possible).
        """
        with self.get_read_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT COALESCE(json_extract(target_specs, '$.codec'), '') AS codec,
                       profile_id,
                       CASE WHEN COALESCE(json_extract(upscale_plan, '$.enabled'), 0)
                              OR COALESCE(json_extract(stereo_plan, '$.enabled'), 0)
                            THEN 1 ELSE 0 END AS preprocessed,
                       COALESCE(SUM(CASE WHEN duration_seconds > 0
                           THEN duration_seconds ELSE 0 END), 0) AS total_duration,
                       SUM(CASE WHEN duration_seconds IS NULL OR duration_seconds <= 0
                           THEN 1 ELSE 0 END) AS unknown_count
                FROM queue
                WHERE status = 'pending'
                GROUP BY 1, 2, 3
            """)
            return [dict(row) for row in cursor.fetchall()]

    def get_pending_preprocessed_items(self, profile_ids=()) -> List[Dict]:
        """Pending queue items the total-queue ETA must price one at a time.

        Always: items with an AI upscale or stereo phase (cost follows output
        pixels, not runtime). Plus every video item of ``profile_ids`` —
        profiles whose learned speed is per-pixel or adds a quality-search
        cost, which a summed duration can't express.
        """
        ids = [int(p) for p in profile_ids]
        by_profile = (f" OR (profile_id IN ({','.join('?' * len(ids))})"
                      " AND COALESCE(media_kind, 'video') = 'video')") if ids else ""
        with self.get_read_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"""
                SELECT id, profile_id, duration_seconds, current_specs, target_specs,
                       upscale_plan, stereo_plan, tq_quality
                FROM queue
                WHERE status = 'pending'
                  AND (COALESCE(json_extract(upscale_plan, '$.enabled'), 0)
                       OR COALESCE(json_extract(stereo_plan, '$.enabled'), 0){by_profile})
            """, ids)
            return [dict(row) for row in cursor.fetchall()]

    def get_stats_dashboard(self, days: int = 30) -> Dict:
        """Get comprehensive statistics for the dashboard."""
        with self.get_read_connection() as conn:
            cursor = conn.cursor()
            
            # Overall totals
            cursor.execute("""
                SELECT COUNT(*) as total,
                       COALESCE(SUM(original_size_bytes), 0) as total_original,
                       COALESCE(SUM(new_size_bytes), 0) as total_new,
                       COALESCE(SUM(savings_bytes), 0) as total_saved,
                       COALESCE(SUM(encoding_time_seconds), 0) as total_time,
                       COALESCE(AVG(CASE WHEN original_size_bytes > 0
                           THEN (savings_bytes * 100.0 / original_size_bytes) ELSE 0 END), 0) as avg_savings_pct,
                       COALESCE(AVG(encoding_time_seconds), 0) as avg_encode_seconds,
                       COALESCE(AVG(CASE WHEN duration_seconds > 0 AND encoding_time_seconds > 0
                           THEN duration_seconds * 1.0 / encoding_time_seconds END), 0) as avg_speed_x
                FROM history
                WHERE completed_at >= datetime('now', ?)
            """, (f'-{days} days',))
            totals = dict(cursor.fetchone())
            
            # Daily breakdown (last N days)
            cursor.execute("""
                SELECT DATE(completed_at) as date,
                       COUNT(*) as files,
                       COALESCE(SUM(savings_bytes), 0) as saved,
                       COALESCE(SUM(encoding_time_seconds), 0) as time_seconds
                FROM history 
                WHERE completed_at >= datetime('now', ?)
                GROUP BY DATE(completed_at)
                ORDER BY date
            """, (f'-{days} days',))
            daily = [dict(row) for row in cursor.fetchall()]
            
            # Codec breakdown (within selected period)
            cursor.execute("""
                SELECT COALESCE(codec, 'unknown') as codec,
                       COUNT(*) as count,
                       COALESCE(SUM(savings_bytes), 0) as saved
                FROM history
                WHERE completed_at >= datetime('now', ?)
                GROUP BY codec ORDER BY count DESC
            """, (f'-{days} days',))
            codecs = [dict(row) for row in cursor.fetchall()]
            
            # Recent history (last 20)
            cursor.execute("""
                SELECT * FROM history ORDER BY completed_at DESC LIMIT 20
            """)
            recent = [dict(row) for row in cursor.fetchall()]
            
            result = {
                'totals': totals,
                'daily': daily,
                'codecs': codecs,
                'recent': recent,
            }
        # Attached OUTSIDE the with block: get_encode_speed_stats opens its
        # own connection, and get_connection's lock is NOT reentrant —
        # calling it nested deadlocks the whole Database instance.
        # All-time speed ratios (same numbers the ETA estimator uses).
        result['encode_speed'] = self.get_encode_speed_stats()
        return result
    
    def clear_history_file_names(self) -> int:
        """Anonymize file paths in history while preserving all statistical data."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE history SET file_path = 'cleared' WHERE file_path != 'cleared'"
            )
            return cursor.rowcount

    def purge_history(self) -> int:
        """Delete all history records. Stats will reset to zero."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM history")
            count = cursor.fetchone()[0]
            cursor.execute("DELETE FROM history")
            return count
