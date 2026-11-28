"""
Encoder module for Optimizarr.
Handles video transcoding using HandBrakeCLI with progress tracking.
"""
import subprocess
import shlex
import time
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Dict, Callable
import os
import signal
import platform

from app.database import db
from app.resources import resource_monitor, resource_throttler
from app.timeutil import utc_now
from app.scanner import DEFAULT_MIN_SOURCE_BPP, source_bpp, low_bitrate_reason
from app.logger import optimizarr_logger
from app.winpath import MAX_COMPONENT, fs_path
from app.handbrake import (  # noqa: F401  (re-exported)
    HB_PROGRESS_RE, HBJsonStream, parse_hb_json_progress, parse_hb_progress,
    preflight_source_check, parse_hb_encoder_list, detect_hardware_acceleration,
    handbrake_cli, handbrake_version,
)


def min_savings_percent() -> float:
    """Minimum size reduction (percent) for an encode to replace its source."""
    try:
        return max(0.0, min(90.0, float(db.get_setting('min_savings_percent', '5'))))
    except (TypeError, ValueError):
        return 5.0


# A conversion (source doesn't meet its profile) is kept even when it comes
# out bigger — the point is a uniform library, not a smaller file. Only an
# output past this multiple of the source is treated as a broken encode
# (wrong quality scale, runaway bitrate) and discarded. Real conversions on
# this library peak around 1.8x (lean H.264 at the profile's quality).
CONVERSION_SANITY_RATIO = 3.0

# A conversion past CONVERSION_SANITY_RATIO is still a working encode when
# the quality search predicted it within the ratio and it landed within this
# multiple of the prediction. Measured on 71 encodes here predicted at 1.5x
# or more: final/predicted median 0.99, 90th percentile 1.29, worst 1.57.
PREDICTION_MISS_RATIO = 1.6

# An encode whose output its drive can't hold is held for space (GLOSSARY):
# left pending, not failed, and tried again after this many minutes, by when
# finished encodes (or the user) may have freed room. Nothing ran, so it
# costs no retry.
SPACE_HOLD_MINUTES = 15
SPACE_NOTICE = "Waiting for free space"
_SPACE_LOCK = threading.Lock()


def _space_notice_prefix(drive: str) -> str:
    """How a hold's notice starts — one drive's holds are released by it."""
    return f"{SPACE_NOTICE} on {drive} —"


def _file_size(path: str) -> int:
    try:
        return os.stat(fs_path(path)).st_size
    except OSError:
        return 0


def _room_claimed(drive: str, exclude=None) -> int:
    """Bytes that running encodes on ``drive`` have claimed but not yet
    written: free space only shows what they wrote so far. qBitrr budgets
    disk space the same way, from each active download's remaining bytes."""
    claimed = 0
    for job in list(encoder_pool.active_jobs):
        claim = getattr(job, '_space_claim', None)
        if job is exclude or not claim or claim[0] != drive:
            continue
        claimed += max(0, claim[1] - _file_size(claim[2]))
    return claimed


# Finished quality searches needed before their median replaces the
# profile's own quality as the next search's starting point.
LEARNED_START_MIN_SAMPLES = 5


def learned_start_quality(database, profile_id, content_type: Optional[str],
                          default: int) -> int:
    """Where to start a file's quality search: the median result of recent
    searches for the same profile and content type (2D / 3D / live), else
    the same profile, else ``default``. Similar files converge on similar
    values (animated clips here settled near 39 at VMAF 95), and a start at
    the answer settles the search in two encodes instead of five or six."""
    import statistics
    sql = ("SELECT tq_quality FROM queue WHERE profile_id = ? AND tq_quality IS NOT NULL "
           "AND status IN ('completed', 'kept_original'){} "
           "ORDER BY completed_at DESC, id DESC LIMIT 50")
    try:
        with database.get_read_connection() as conn:
            for extra, args in ((" AND content_type = ?", (profile_id, content_type)),
                                ("", (profile_id,))):
                if extra and not content_type:
                    continue
                rows = [r[0] for r in conn.execute(sql.format(extra), args).fetchall()]
                if len(rows) >= LEARNED_START_MIN_SAMPLES:
                    return int(round(statistics.median(rows)))
    except Exception:
        pass
    return int(default)


# SVT-AV1 preset when a profile leaves it on Auto (HandBrake's own default is
# 5). Measured Nov 2026 on 6 pending files (SVT-AV1 4.1, i7-9700K) through
# the VMAF-95 target-quality search, counting search time: preset 7 freed
# 1.61 GB per encode-hour against 1.42 for preset 6, reaching 95 wherever 6
# did and within 0.4 VMAF of it on every file; finished files ~9% bigger.
# Preset 8 freed 1.69 GB/h but missed VMAF 95 on a Blu-ray rip, scored 2.2
# lower on 4K-to-1080p, and saved nothing on native 4K — off the uniform
# library's quality bar (ADR 0001), so not the default.
DEFAULT_SVT_AV1_PRESET = "7"


def effective_preset(profile) -> Optional[str]:
    """The encoder preset a profile actually runs: its own, else our Auto
    default for SVT-AV1, else None (HandBrake's default)."""
    profile = profile or {}
    preset = profile.get('preset')
    if preset:
        return str(preset)
    if str(profile.get('encoder') or '').startswith('svt_av1'):
        return DEFAULT_SVT_AV1_PRESET
    return None


def bitrate_cap_encopts(hb_encoder: str, kbps: int) -> Optional[str]:
    """Encoder option string capping video bitrate at ``kbps``, or None
    when HandBrake gives no per-encoder way to (hardware encoders)."""
    if not kbps:
        return None
    if hb_encoder.startswith('svt_av1'):
        return f"mbr={kbps}"      # SVT-AV1 capped CRF
    if hb_encoder.startswith(('x264', 'x265')):
        return f"vbv-maxrate={kbps}:vbv-bufsize={kbps * 2}"
    return None


class EncodingJob:
    """Represents a single video encoding job."""
    
    def __init__(self, queue_item_id: int, profile: Dict, resource_limits: Optional[Dict] = None):
        self.queue_item_id = queue_item_id
        self.profile = profile
        self.process: Optional[subprocess.Popen] = None
        # Active pre-phase subprocess (ffmpeg/upscaler) — registered by the
        # upscale pipeline so stop() can kill it; HandBrake uses self.process.
        self.pipeline_process: Optional[subprocess.Popen] = None
        self.progress = 0.0
        self.is_paused = False
        self.paused_reason = None
        self.monitoring_thread = None
        self.stop_monitoring = False
        self._manually_stopped = False
        # Honest encode timing: monotonic clock around the HandBrake phase
        # only, minus time spent thermally paused. The old completed_at −
        # started_at wall clock swallowed upscale phases and pauses, teaching
        # the speed learner ratios like 4800× realtime.
        self._hb_started_monotonic: Optional[float] = None
        self._paused_seconds = 0.0
        self._paused_at_monotonic: Optional[float] = None
        self._preprocessed = False
        # Ways the source falls short of the profile (scanner.unmet_targets);
        # a source that meets it is only re-encoded if that saves space.
        self._unmet: list = []
        # Non-fatal fallbacks this job took, saved to queue.notice so a
        # finished row says "upscale failed — encoded without it" instead of
        # looking like a normal success (RTX VSR failed silently for weeks).
        self._notices: list = []
        # Megapixel-frames of AI work actually performed, recorded to history
        # so the estimator learns seconds-per-megapixel-frame. Stays 0 unless
        # an upscale genuinely ran — a failed upscale that fell back to a
        # plain encode must not teach that the work was free.
        self._upscale_work_mpf = 0.0
        # Speed metrics for history (see _speed_metrics)
        self._tq_search_seconds = None
        self._concurrent_jobs = None
        # Set when start() left the item pending because its drive is too
        # full (see _held_for_space); the pool then moves straight on.
        self.held_for_space = False
        # (drive, bytes needed, output path) once the space check passed:
        # what this encode still has to write is set aside for the others.
        self._space_claim: Optional[tuple] = None

        # Resource limits — temperature-first defaults
        self.resource_limits = resource_limits or {
            'enable_throttling': True,
            'nice_level': 10,
            # Primary triggers (temperature)
            'pause_on_cpu_temp': True,
            'cpu_temp_threshold': 85.0,
            'pause_on_gpu_temp': True,
            'gpu_temp_threshold': 83.0,
            # Secondary triggers (optional)
            'pause_on_memory': False,
            'memory_threshold': 85.0,
            'pause_on_cpu_usage': False,
            'cpu_usage_threshold': 95.0,
        }
        
        # Get queue item details
        self.queue_item = db.get_queue_item(queue_item_id)
        
        if not self.queue_item:
            raise ValueError(f"Queue item {queue_item_id} not found")
    
    def build_command(self, input_override: str = None, size_override=None,
                      output_override: str = None, quality_override: int = None,
                      video_only: bool = False) -> list:
        """Build HandBrakeCLI command from profile settings.
        
        Args:
            input_override: If provided, use this path as the input instead of
                            the queue item's file_path (used for upscaled temp files).
            size_override: (width, height) to scale to when the profile sets no
                           resolution — an upscale whose model overshot the
                           requested factor is brought down here.
            output_override / quality_override / video_only: used by the
                           target-quality search to encode short samples
                           with the profile's real settings at a candidate
                           quality, without audio, subtitles or chapters.
        """
        input_file = input_override if input_override else self.queue_item['file_path']
        original_file = self.queue_item['file_path']

        # Determine container format and output extension
        container = self.profile.get('container', 'mkv')
        container_map = {
            'mkv': {'ext': '.mkv', 'format': 'av_mkv'},
            'mp4': {'ext': '.mp4', 'format': 'av_mp4'},
            'webm': {'ext': '.webm', 'format': 'av_webm'},
        }
        container_info = container_map.get(container, container_map['mkv'])

        # Output always goes next to the ORIGINAL file, not the temp upscale file
        original_path = Path(original_file)
        output_ext = container_info['ext']
        output_file = output_override or str(
            original_path.parent / f"{original_path.stem}_optimized{output_ext}")

        # Base command. --json emits structured Progress/scan blocks instead
        # of the human text lines — exact progress/fps/ETA, immune to output
        # format drift between HandBrake versions.
        cmd = [handbrake_cli(), '--json', '-i', input_file, '-o', output_file]

        # Container format
        cmd.extend(['--format', container_info['format']])
        
        # ---- Encoder Selection (HW accel + 10-bit/HDR) ----
        hb_encoder = self.select_encoder()
        cmd.extend(['--encoder', hb_encoder])

        # Hardware DECODING (independent of the encoder choice): NVDEC/QSV
        # offloads source decode to the GPU, freeing CPU for software encoders
        # like SVT-AV1. HandBrake falls back to software decoding on its own
        # for sources the hardware can't handle.
        if self.profile.get('hw_accel_enabled'):
            hw = detect_hardware_acceleration()
            if hw.get('nvidia'):
                cmd.extend(['--enable-hw-decoding', 'nvdec'])
            elif hw.get('intel'):
                cmd.extend(['--enable-hw-decoding', 'qsv'])
        
        # Quality — per-file value from the target-quality search when one ran
        quality = quality_override
        if quality is None:
            quality = getattr(self, '_tq_quality', None) or self.profile['quality']
        cmd.extend(['--quality', str(quality)])
        
        # Preset (Auto = our measured default for SVT-AV1, HandBrake's otherwise)
        preset = self.profile.get('preset')
        if not preset and hb_encoder.startswith('svt_av1'):
            preset = DEFAULT_SVT_AV1_PRESET
        if preset:
            cmd.extend(['--encoder-preset', str(preset)])
        
        # Resolution — a CEILING: --width/--height upscaled smaller sources
        # to the profile size (a 720p file came out 1080p and bigger).
        if self.profile.get('resolution'):
            width, height = self.profile['resolution'].split('x')
            cmd.extend(['--maxWidth', width, '--maxHeight', height])
        elif size_override:
            cmd.extend(['--width', str(size_override[0]),
                        '--height', str(size_override[1])])
        
        # Framerate
        if self.profile.get('framerate'):
            # Peak-limited: caps faster sources, never frame-doubles slower ones
            cmd.extend(['--rate', str(self.profile['framerate']), '--pfr'])
        else:
            # Variable framerate (preserve source)
            cmd.append('--vfr')
        
        if video_only:
            # Samples for the VMAF search: no audio/subs, and no auto-crop —
            # cropping a sample changes its geometry, so VMAF would compare
            # shifted pixels (a 1918-wide encode of a 1920 reference scored
            # ~70 regardless of quality).
            cmd.extend(['--audio', 'none', '--subtitle', 'none', '--crop-mode', 'none'])
        else:
            # ---- Audio Handling ----
            cmd.extend(self._build_audio_args())
            # ---- Subtitle Handling ----
            cmd.extend(self._build_subtitle_args())
        
        # ---- Video Filters ----
        filter_args = self._build_filter_args()
        if video_only:
            # The sample's --crop-mode none above must win (see there).
            filter_args = [a for a in filter_args if not a.startswith('--crop-mode')]
        cmd.extend(filter_args)
        
        # ---- Chapter Markers ----
        if self.profile.get('chapter_markers', True) and not video_only:
            cmd.append('--markers')
        
        # Film-grain mode. Grain is noise to an encoder: preserving it eats
        # bits, smoothing it looks plasticky. SVT-AV1 can strip it and
        # re-synthesise it on playback (film-grain=N); x265 has a grain tune.
        # All --encopts go in ONE flag: HandBrake keeps only the last one.
        encopts = []
        grain = int(self.profile.get('film_grain') or 0)
        if not grain and self.queue_item.get('content_type') == 'live':
            # Optional grain synthesis for files classified as live action
            # (Settings -> Content Detection; off by default)
            try:
                grain = int(db.get_setting('auto_film_grain_live', '0') or 0)
            except (TypeError, ValueError):
                grain = 0
        if grain > 0:
            if hb_encoder.startswith('svt_av1'):
                encopts.append(f'film-grain={min(grain, 50)}:film-grain-denoise=0')
            elif hb_encoder.startswith('x265'):
                # x265's grain tune segfaults HandBrake 1.10.x with the
                # ultrafast/superfast presets (verified; fixed in 1.11.2).
                crashy = ((self.profile.get('preset') or '') in ('ultrafast', 'superfast')
                          and handbrake_version() < (1, 11))
                if not crashy:
                    cmd.extend(['--encoder-tune', 'grain'])

        cap = int(self.profile.get('max_bitrate_kbps') or 0)
        cap_opts = bitrate_cap_encopts(hb_encoder, cap)
        if cap_opts:
            encopts.append(cap_opts)
        elif cap:
            optimizarr_logger.app_logger.warning(
                "%s has no bitrate cap option in HandBrake — the %d kbps limit "
                "isn't enforced for this encode", hb_encoder, cap)
            self._note(f"Bitrate cap not enforced — {hb_encoder} has no cap option")
        if encopts:
            cmd.extend(['--encopts', ':'.join(encopts)])

        # (two_pass is intentionally not emitted: HandBrake's --multi-pass
        # only applies to average-bitrate encodes and every profile here is
        # constant-quality --quality, so it did nothing but imply otherwise.)
        
        # Custom arguments (always last so they can override).
        # shlex keeps quoted values intact (--encoder-options "a=1:b=2 c") but
        # POSIX-mode would eat backslashes in bare Windows paths — so only use
        # it when the string actually contains quotes.
        if self.profile.get('custom_args'):
            raw_args = self.profile['custom_args']
            if '"' in raw_args or "'" in raw_args:
                try:
                    custom_args = shlex.split(raw_args)
                except ValueError:
                    custom_args = raw_args.split()
            else:
                custom_args = raw_args.split()
            cmd.extend(custom_args)
        
        return cmd
    
    def _build_audio_args(self) -> list:
        """Build audio arguments based on audio handling strategy."""
        strategy = self.profile.get('audio_handling', 'preserve_all')
        audio_codec = self.profile.get('audio_codec', 'aac')
        
        # Map our codec names to HandBrake names
        hb_audio_map = {
            'aac': 'av_aac',
            'opus': 'opus',
            'ac3': 'ac3',
            'flac': 'flac24',
            'passthrough': 'copy',
        }
        hb_codec = hb_audio_map.get(audio_codec, 'av_aac')
        
        if strategy == 'preserve_all':
            # Keep all audio tracks, passthrough originals
            return [
                '--audio', '1,2,3,4,5,6,7,8,9,10',
                '--aencoder', 'copy',
                '--audio-fallback', 'av_aac',
            ]
        
        elif strategy == 'keep_primary':
            # Keep only first track, encode with selected codec
            if audio_codec == 'passthrough':
                return ['--audio', '1', '--aencoder', 'copy']
            return ['--audio', '1', '--aencoder', hb_codec]
        
        elif strategy == 'stereo_mixdown':
            # Downmix to stereo AAC
            return [
                '--audio', '1',
                '--aencoder', 'av_aac',
                '--ab', '192',
                '--mixdown', 'stereo',
            ]
        
        elif strategy == 'hd_plus_aac':
            # Keep original HD audio + add AAC stereo fallback
            return [
                '--audio', '1,1',
                '--aencoder', 'copy,av_aac',
                '--audio-fallback', 'av_aac',
                '--ab', '0,192',
                '--mixdown', ',stereo',
            ]
        
        elif strategy == 'high_quality':
            # Single high-quality AAC at 256kbps
            return [
                '--audio', '1',
                '--aencoder', 'av_aac',
                '--ab', '256',
                '--mixdown', 'stereo',
            ]
        
        else:
            # Fallback: basic single track
            if audio_codec == 'passthrough':
                return ['--audio', '1', '--aencoder', 'copy']
            return ['--audio', '1', '--aencoder', hb_codec]
    
    def _build_subtitle_args(self) -> list:
        """Build subtitle arguments based on subtitle handling strategy."""
        strategy = self.profile.get('subtitle_handling', 'none')
        container = self.profile.get('container', 'mkv')
        
        if strategy == 'preserve_all':
            args = ['--subtitle', '1,2,3,4,5,6,7,8,9,10']
            if container == 'mp4':
                # MP4 has limited subtitle support
                args.append('--subtitle-default=none')
            return args
        
        elif strategy == 'keep_english':
            return [
                '--subtitle-lang-list', 'eng',
                '--all-subtitles',
            ]
        
        elif strategy == 'burn_in':
            return [
                '--subtitle', '1',
                '--subtitle-burned',
            ]
        
        elif strategy == 'foreign_scan':
            return [
                '--subtitle', 'scan',
                '--subtitle-forced',
            ]
        
        elif strategy == 'none':
            # No subtitle flags = no subtitles in output
            return []
        
        return []
    
    def _build_filter_args(self) -> list:
        """Video filter arguments from the profile: "filters" is deinterlace
        + auto-crop; denoise is its own option because NLMeans is costly —
        measured on a 1080p clip here, 229 s with it vs 85 s without (the
        output was ~15% smaller, since denoised video compresses better)."""
        filters = []
        if self.profile.get('enable_filters'):
            # Comb detection + decomb (for interlaced content)
            filters.extend(['--comb-detect', '--decomb'])
        if self.profile.get('denoise'):
            filters.append('--nlmeans=light')
        if self.profile.get('enable_filters'):
            # Auto crop (remove black bars)
            filters.append('--crop-mode=auto')
        return filters
    
    def _get_hw_encoder(self, current_encoder: str) -> Optional[str]:
        """Map the profile's codec to a hardware encoder HandBrake offers.

        HandBrake only lists a hardware encoder when the installed GPU can
        actually run it (e.g. nvenc_av1 is absent on pre-RTX-40 cards), so
        its encoder list is the authority — AV1 now goes to NVENC/QSV/VCN
        on GPUs that support it. If the list couldn't be read, fall back to
        the codecs every GPU generation supports (H.264/H.265).
        """
        hw = detect_hardware_acceleration()
        names = set(hw.get('encoder_names') or [])
        codec = self.profile.get('codec', 'av1')

        for vendor, prefix in (('nvidia', 'nvenc'), ('intel', 'qsv'),
                               ('amd', 'vce'), ('apple', 'vt')):
            if not hw.get(vendor):
                continue
            candidate = f"{prefix}_{codec}"
            if names:
                if candidate in names:
                    return candidate
            elif codec in ('h264', 'h265'):
                return candidate

        # No hardware encoder for this codec — keep the software encoder
        return None

    def source_video_info(self) -> Dict:
        """Bit depth / HDR info for the ORIGINAL source (cached per job).

        Scan-queued items carry it in current_specs; webhook/sync items only
        have Sonarr/Radarr's codec+resolution, so probe once here.
        """
        if getattr(self, '_source_info', None) is not None:
            return self._source_info
        specs = self.queue_item.get('current_specs') or {}
        if isinstance(specs, str):
            import json as _json
            try:
                specs = _json.loads(specs)
            except ValueError:
                specs = {}
        if 'bit_depth' in specs:
            info = specs
        else:
            try:
                from app.scanner import scanner
                info = scanner.probe_video_color(self.queue_item['file_path'])
            except Exception:
                info = {}
        self._source_info = info
        return info

    def select_encoder(self) -> str:
        """Choose the HandBrake encoder name for this job.

        1. Hardware encoder if the profile enables it and one exists.
        2. 10-bit: when the source is HDR or >8-bit, use the encoder's
           ``_10bit`` variant — an 8-bit encode of an HDR source drops the
           HDR metadata and comes out washed out. H.264 is left alone (10-bit
           H.264 barely plays anywhere and can't carry HDR anyway).
        3. A ``*_10bit`` encoder HandBrake doesn't offer falls back to its
           8-bit base rather than failing the encode.
        """
        encoder = self.profile['encoder']
        if self.profile.get('hw_accel_enabled'):
            encoder = self._get_hw_encoder(encoder) or encoder

        names = set(detect_hardware_acceleration().get('encoder_names') or [])
        base = encoder[:-6] if encoder.endswith('_10bit') else encoder
        info = self.source_video_info()
        wants_10bit = (encoder.endswith('_10bit') or bool(info.get('hdr'))
                       or (info.get('bit_depth') or 8) > 8)
        is_h264 = base == 'x264' or base.endswith('h264')

        chosen = encoder
        if wants_10bit and not is_h264:
            ten = f"{base}_10bit"
            if not names or ten in names:
                chosen = ten
            else:
                chosen = base
        if names and chosen not in names and chosen.endswith('_10bit'):
            chosen = chosen[:-6]

        if chosen != self.profile['encoder']:
            reason = []
            if info.get('hdr'):
                reason.append('HDR source')
            elif (info.get('bit_depth') or 8) > 8:
                reason.append(f"{info.get('bit_depth')}-bit source")
            if self.profile.get('hw_accel_enabled') and not chosen.startswith(
                    self.profile['encoder'].replace('_10bit', '')):
                reason.append('hardware acceleration')
            try:
                from app.logger import optimizarr_logger
                optimizarr_logger.app_logger.info(
                    "Encoder %s -> %s (%s)", self.profile['encoder'], chosen,
                    ', '.join(reason) or 'availability')
            except Exception:
                pass
        if info.get('hdr') and is_h264:
            try:
                from app.logger import optimizarr_logger
                optimizarr_logger.app_logger.warning(
                    "HDR source encoded with an H.264 profile — HDR will be lost: %s",
                    self.queue_item.get('file_path'))
            except Exception:
                pass
        return chosen
    
    def _monitor_resources(self):
        """Background thread to monitor resources and pause/resume if needed."""
        optimizarr_logger.app_logger.info("  Starting resource monitoring thread...")
        
        while not self.stop_monitoring and self.process and self.process.poll() is None:
            time.sleep(5)  # Check every 5 seconds
            
            if not self.resource_limits.get('enable_throttling'):
                continue
            
            # Build kwargs matching ResourceMonitor.check_thresholds() signature
            throttle_kwargs = {
                'pause_on_cpu_temp':    self.resource_limits.get('pause_on_cpu_temp', True),
                'cpu_temp_threshold':   self.resource_limits.get('cpu_temp_threshold', 85.0),
                'pause_on_gpu_temp':    self.resource_limits.get('pause_on_gpu_temp', True),
                'gpu_temp_threshold':   self.resource_limits.get('gpu_temp_threshold', 83.0),
                'pause_on_memory':      self.resource_limits.get('pause_on_memory', False),
                'memory_threshold':     self.resource_limits.get('memory_threshold', 85.0),
                'pause_on_cpu_usage':   self.resource_limits.get('pause_on_cpu_usage', False),
                'cpu_usage_threshold':  self.resource_limits.get('cpu_usage_threshold', 95.0),
            }
            
            # Check if we should pause
            should_pause, reason = resource_throttler.should_pause_encoding(**throttle_kwargs)
            
            if should_pause and not self.is_paused:
                optimizarr_logger.app_logger.info(f"\n⏸ Pausing encoding: {reason}")
                self.pause(reason)
            elif not should_pause and self.is_paused:
                optimizarr_logger.app_logger.info(f"\n▶ Resuming encoding (resources available)")
                self.resume()
            
            # Update resource usage in database
            if self.process:
                process_resources = resource_monitor.get_process_resources(self.process.pid)
                if process_resources:
                    db.update_queue_item(
                        self.queue_item_id,
                        current_cpu_percent=process_resources['cpu_percent'],
                        current_memory_mb=process_resources['memory_mb']
                    )

    def _note(self, text: str):
        notes = self.__dict__.setdefault('_notices', [])
        if text not in notes:
            notes.append(text)

    def _notice_text(self) -> Optional[str]:
        return "; ".join(getattr(self, '_notices', None) or []) or None

    def _held_for_space(self, source_path: str) -> bool:
        """Hold the job when the source's drive can't take its output.

        The encode writes {stem}_optimized beside the source before replacing
        it, so on a full drive it fails partway, hours in. It needs room for
        twice the larger of the source and the predicted output — the room
        Smart sort requires (queue_maintenance._SMART_OUTPUT_HEADROOM): 95%
        of encodes since Oct 2026 came out under 2.04x the source. Room that
        other running encodes on the drive have yet to write is set aside
        first. Without enough, the item stays pending with a notice and is
        tried again after SPACE_HOLD_MINUTES, or as soon as an encode on the
        drive finishes, whatever the queue order. Upscale/3D temp space is
        checked by those pipelines. Returns True when held; a size or drive
        that can't be read lets the job go on to the source check.
        """
        import shutil
        from app.devlog import devlog
        from app.queue_maintenance import _SMART_OUTPUT_HEADROOM, _drive_of

        size = _file_size(source_path)
        if not size:
            return False                 # missing/unreadable: the pre-flight says so
        saved = self.queue_item.get('estimated_savings_bytes') or 0
        needed = max(size, size - saved) * _SMART_OUTPUT_HEADROOM
        drive = _drive_of(source_path)
        src = Path(source_path)
        ext = {'mkv': '.mkv', 'mp4': '.mp4', 'webm': '.webm'}.get(
            self.profile.get('container', 'mkv'), '.mkv')
        out = str(src.parent / f"{src.stem}_optimized{ext}")
        # A leftover _optimized from an interrupted run is overwritten by this
        # encode, so its bytes are room too; a complete one is adopted and
        # needs no room at all.
        leftover = _file_size(out)

        # One check at a time, so two encodes dispatched together can't both
        # count the same free space.
        with _SPACE_LOCK:
            try:
                free = shutil.disk_usage(drive).free
            except OSError:
                return False
            room = free + leftover - _room_claimed(drive, exclude=self)
            if room >= needed or (leftover and self._finished_output_on_disk()):
                self._space_claim = (drive, needed, out)
                if (self.queue_item.get('notice') or '').startswith(SPACE_NOTICE):
                    db.update_queue_item(self.queue_item_id, notice=None)
                return False

        gb = 1_000_000_000
        msg = (f"{_space_notice_prefix(drive)} the encode may need "
               f"{needed / gb:.1f} GB and {max(room, 0) / gb:.1f} GB is available. "
               f"Tried again when an encode on the drive finishes, or every "
               f"{SPACE_HOLD_MINUTES} minutes.")
        retry_at = (utc_now() + timedelta(minutes=SPACE_HOLD_MINUTES)).strftime(
            '%Y-%m-%d %H:%M:%S')
        db.update_queue_item(self.queue_item_id, status='pending', notice=msg,
                             retry_after=retry_at)
        self.held_for_space = True
        # Debug, not info: a full drive holds hundreds of files per pass.
        optimizarr_logger.app_logger.debug("Held for space: %s — %s", src.name, msg)
        devlog('enc_space_hold', id=self.queue_item_id, f=src.name,
               need=int(needed), room=int(room))
        return True

    def _unmet_targets(self) -> list:
        """What the source falls short of in this profile (see
        scanner.unmet_targets). Webhook/sync rows only carry Sonarr/Radarr's
        summary, so missing framerate/bitrate is probed."""
        import json as _json
        from app.scanner import profile_targets, unmet_targets
        specs = self.queue_item.get('current_specs') or {}
        if isinstance(specs, str):
            try:
                specs = _json.loads(specs)
            except ValueError:
                specs = {}
        if not specs.get('framerate') or not specs.get('bit_rate'):
            try:
                from app.scanner import scanner as _scanner
                specs = {**specs, **(_scanner._probe_with_ffprobe(
                    self.queue_item['file_path']) or {})}
            except Exception:
                pass
        return unmet_targets(specs, profile_targets(self.profile))

    def _refresh_stale_specs(self, source_path: str):
        """Re-probe the source when the queued specs can't be trusted.

        Bit depth/HDR, the low-bitrate skip and the truncation check all read
        current_specs. Specs taken from embedded cover art (an older scan bug)
        or from a file that has since been replaced would encode an HDR
        source as 8-bit SDR or judge a good output truncated. The background
        queue check fixes these too, but a job can start before it gets there.
        """
        from app.queue_maintenance import needs_reprobe
        try:
            size = os.path.getsize(source_path)
            if not needs_reprobe(self.queue_item, size):
                return
            from app.scanner import scanner
            specs = scanner.analyze_file(source_path)
        except Exception:
            return
        if not specs or specs.get('codec', 'unknown') == 'unknown':
            return
        import json as _json
        optimizarr_logger.app_logger.info(
            "Queued specs for %s were stale — re-probed (%s %s)",
            Path(source_path).name, specs.get('codec'), specs.get('resolution'))
        self.queue_item['current_specs'] = specs
        self.queue_item['file_size_bytes'] = size
        self.queue_item['duration_seconds'] = specs.get('duration', 0)
        self._source_info = None
        db.update_queue_item(self.queue_item_id, current_specs=_json.dumps(specs),
                             file_size_bytes=size,
                             duration_seconds=specs.get('duration', 0))

    def _source_already_at_target(self, input_path: str, upscale_plan: Dict) -> bool:
        """True when the file on disk no longer needs the planned upscale.

        The plan was decided at scan time from the queue row's specs, which
        can be stale (file replaced since) or wrong (older scans read embedded
        cover art as the video: a 1080p file queued as "960x540 png" spent a
        projected 45 hours AI-upscaling to 4K). Re-probe the real stream and
        apply the scanner's own eligibility rule before burning GPU days.
        """
        from app.upscaler import _get_video_info
        height = _get_video_info(input_path).get('height', 0)
        target = upscale_plan.get('target_height') or 0
        if not height or not target or height < target * 0.85:
            return False
        optimizarr_logger.app_logger.warning(
            "Skipping planned upscale of %s — source is already %dp (target %dp; "
            "the queued specs were stale)", Path(input_path).name, height, target)
        return True

    def _note_concurrency(self):
        """Remember the most video jobs seen running alongside this one:
        parallel encodes share the CPU/GPU and each runs slower."""
        try:
            from app.encoder_pool import _is_photo_job
            running = sum(1 for j in encoder_pool.active_jobs if not _is_photo_job(j))
        except Exception:
            return
        self._concurrent_jobs = max(getattr(self, '_concurrent_jobs', None) or 0,
                                    running) or None

    def _speed_metrics(self, specs: dict) -> dict:
        """What drove this encode's speed, for history (migration 15)."""
        from app.scanner import profile_speed_fingerprint

        def _num(key, cast):
            try:
                value = cast(specs.get(key) or 0)
            except (TypeError, ValueError):
                return None
            return value if value > 0 else None

        bit_rate = _num('bit_rate', float)
        if getattr(self, '_hb_started_monotonic', None) is not None:
            self._note_concurrency()   # jobs that started mid-encode count too
        return {
            'src_width': _num('width', int),
            'src_height': _num('height', int),
            'src_fps': _num('framerate', float),
            'src_codec': specs.get('codec') or None,
            'src_bit_depth': _num('bit_depth', int),
            'src_bitrate_kbps': bit_rate / 1000 if bit_rate else None,
            'concurrent_jobs': getattr(self, '_concurrent_jobs', None),
            'tq_search_seconds': getattr(self, '_tq_search_seconds', None),
            'profile_fingerprint': profile_speed_fingerprint(self.profile),
        }

    def _run_target_quality(self) -> Optional[str]:
        """Pick this file's encoder quality from the profile's VMAF target.

        Sets self._tq_quality. Returns 'skip' when the samples predict the
        encode won't shrink the file enough (item marked kept_original).
        Any failure falls back to the profile's fixed quality.
        """
        from app.logger import optimizarr_logger
        from app import target_quality as tq
        target = float(self.profile.get('target_vmaf') or 0)
        cached = self.queue_item.get('tq_quality')
        if cached:
            self._tq_quality = int(cached)
            return None
        hb_encoder = self.select_encoder()
        if tq.quality_range(hb_encoder) is None:
            return None
        info = self.source_video_info()
        if info.get('hdr'):
            return None   # VMAF isn't meaningful for PQ/HLG
        source = self.queue_item['file_path']
        try:
            from app.scanner import scanner as _scanner
            specs = _scanner._probe_with_ffprobe(source) or {}
        except Exception:
            specs = {}
        duration = float(specs.get('duration') or 0)
        width, height = int(specs.get('width') or 0), int(specs.get('height') or 0)

        def register(proc):
            self.pipeline_process = proc

        def encode_sample(ref, q, out):
            cmd = self.build_command(input_override=str(ref), output_override=str(out),
                                     quality_override=q, video_only=True)
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    stdin=subprocess.DEVNULL)
            register(proc)
            try:
                return proc.wait() == 0
            finally:
                register(None)

        db.update_queue_item(self.queue_item_id, phase='analyze', phase_progress=0.0,
                             phase_eta_seconds=0)
        result = tq.find_quality(
            source=source, duration=duration, width=width, height=height,
            hb_encoder=hb_encoder,
            start_quality=learned_start_quality(
                db, self.profile.get('id') or self.queue_item.get('profile_id'),
                self.queue_item.get('content_type'), int(self.profile['quality'])),
            target=target, encode_sample=encode_sample, register=register,
            progress=lambda pct: db.update_queue_item(self.queue_item_id,
                                                      phase_progress=round(pct, 1)),
            # Must convert anyway (doesn't meet the profile)? Same target as
            # every other file, whatever the size — up to the sanity ratio,
            # past which the finished encode would be thrown away. (The
            # samples are video only, so this is a little stricter than the
            # whole-file check.)
            convert=bool(self._unmet),
            max_ratio=CONVERSION_SANITY_RATIO if self._unmet else None)
        if self._manually_stopped:
            return None
        if not result:
            if duration >= tq.MIN_DURATION and width > 0:
                self._note("Quality search failed — used the profile's fixed quality")
            return None
        self._tq_quality = int(result['quality'])
        db.update_queue_item(self.queue_item_id, tq_quality=self._tq_quality,
                             tq_vmaf=result['vmaf'], tq_xpsnr=result.get('xpsnr'),
                             tq_size_ratio=result.get('size_ratio'))
        if result.get('size_capped'):
            how = f", capped at {CONVERSION_SANITY_RATIO:g}x the source's size"
            self._note(f"Quality capped by size — VMAF {result['vmaf'] or 0:.1f} instead of "
                       f"{target:g}; reaching it would make the file over "
                       f"{CONVERSION_SANITY_RATIO:g}x its size")
        elif result.get('plateau'):
            how = ", source's quality ceiling"
            self._note(f"VMAF {result['vmaf'] or 0:.1f} instead of {target:g} — the "
                       f"source's own quality is the limit; better settings only grew the file")
        elif not result['met_target']:
            how = ", best reachable"
        else:
            how = ""
        optimizarr_logger.app_logger.info(
            "Target VMAF %.1f: using quality %d (VMAF %.2f, XPSNR %s%s) for %s", target,
            self._tq_quality, result['vmaf'] or 0,
            f"{result['xpsnr']:.2f} dB" if result.get('xpsnr') else "n/a",
            how, Path(source).name)

        ratio = result.get('size_ratio')
        min_pct = min_savings_percent()
        if ratio is not None and ratio > 1 - min_pct / 100.0 and not self._unmet:
            msg = (f"Skipped — at VMAF {target:g} the video would be {ratio * 100:.0f}% "
                   f"of its current size (needs ≥{min_pct:g}% savings)")
            db.update_queue_item(self.queue_item_id, status='kept_original', progress=0.0,
                                 phase=None, phase_progress=0.0, error_message=msg)
            optimizarr_logger.app_logger.info("%s: %s", Path(source).name, msg)
            return 'skip'
        return None

    def _low_bitrate_skip_reason(self) -> Optional[str]:
        """Reason to skip a plain encode of a low-bitrate source, else None."""
        import json as _json
        for key in ('upscale_plan', 'stereo_plan'):
            raw = self.queue_item.get(key)
            try:
                plan = _json.loads(raw) if isinstance(raw, str) else (raw or {})
            except ValueError:
                plan = {}
            if plan.get('enabled'):
                return None
        try:
            min_bpp = float(db.get_setting('min_source_bpp', str(DEFAULT_MIN_SOURCE_BPP)))
        except (TypeError, ValueError):
            min_bpp = DEFAULT_MIN_SOURCE_BPP
        if min_bpp <= 0:
            return None
        specs = self.queue_item.get('current_specs') or {}
        if isinstance(specs, str):
            try:
                specs = _json.loads(specs)
            except ValueError:
                specs = {}
        if source_bpp(specs) is None:
            # Webhook/sync items only carry Sonarr/Radarr's summary — probe
            try:
                from app.scanner import scanner as _scanner
                specs = _scanner._probe_with_ffprobe(self.queue_item['file_path']) or {}
            except Exception:
                return None
        return low_bitrate_reason(specs, min_bpp)

    def start(self, progress_callback: Optional[Callable[[float], None]] = None):
        """
        Start the encoding job.

        Three-phase pipeline (each phase optional):
          1. Stereo conversion (iw3 2D→3D or ffmpeg 3D→2D)
          2. AI upscale (Real-ESRGAN / etc.)
          3. HandBrake encode

        Progress mapping:
          - All 3 phases: stereo 0-25%, upscale 25-50%, HandBrake 50-100%
          - 2 phases:     pre-process 0-50%, HandBrake 50-100%
          - HandBrake only: 0-100%

        Args:
            progress_callback: Function to call with progress updates (0.0-100.0)
        """
        import json as _json

        from app.logger import optimizarr_logger
        from app.devlog import devlog

        # ── Pre-flight: validate the source before committing any work ──────
        # Files can vanish (deleted/moved after queueing) or be unreadable
        # (incomplete downloads, corrupt sources). HandBrake fails identically
        # for both ("unrecognized file type"), so catch them here instead of
        # burning retries on a file that can never encode.
        source_path = self.queue_item['file_path']

        # ── Pre-flight: room on the drive for the output ────────────────────
        # First, because a full drive holds every queued file on it each time
        # the hold runs out, and a stat is far cheaper than the probe below.
        if self._held_for_space(source_path):
            return False

        problem = preflight_source_check(source_path)
        if problem == 'missing':
            optimizarr_logger.app_logger.warning(
                "Source file no longer exists — removing from queue: %s",
                source_path)
            devlog('enc_gone', id=self.queue_item_id, f=Path(source_path).name)
            db.delete_queue_item(self.queue_item_id)
            return False
        if problem is not None:
            # Non-invasive quarantine: the file stays exactly where it is;
            # only the queue row is flagged. Re-check from the UI re-probes it.
            optimizarr_logger.app_logger.warning(
                "Quarantined (not encodable): %s — %s", source_path, problem)
            devlog('enc_quarantine', id=self.queue_item_id,
                   f=Path(source_path).name, why=problem[:120])
            db.update_queue_item(
                self.queue_item_id,
                status='quarantined',
                error_message=problem,
                progress=0.0,
                retry_after=None,
            )
            return False

        # ── Pre-flight: the encode's file name must be able to exist ────────
        # Long paths are handled (app.winpath), but NTFS still caps a single
        # file name at 255 characters, and the temp output adds "_optimized".
        # HandBrake would fail on it every retry; say why once instead.
        _src = Path(source_path)
        _ext = {'mkv': '.mkv', 'mp4': '.mp4', 'webm': '.webm'}.get(
            self.profile.get('container', 'mkv'), '.mkv')
        _temp_name = f"{_src.stem}_optimized{_ext}"
        if len(_temp_name) > MAX_COMPONENT:
            msg = (f"File name is too long to encode: the temporary output "
                   f"{_temp_name[:40]}… would be {len(_temp_name)} characters, "
                   f"over the {MAX_COMPONENT}-character limit for one file name. "
                   f"Shorten the name by {len(_temp_name) - MAX_COMPONENT} "
                   f"characters (rename the file) and re-queue.")
            optimizarr_logger.app_logger.warning("Skipping %s — %s", _src.name, msg)
            devlog('enc_name_too_long', id=self.queue_item_id, n=len(_temp_name))
            db.update_queue_item(
                self.queue_item_id, status='failed', progress=0.0,
                phase=None, phase_progress=0.0, phase_eta_seconds=0,
                error_message=msg, retry_after=None)
            return False

        self._refresh_stale_specs(source_path)
        self._unmet = self._unmet_targets()
        if self._unmet:
            optimizarr_logger.app_logger.info(
                "%s doesn't meet its profile (%s) — encoding regardless of savings",
                Path(source_path).name, "; ".join(self._unmet))

        # ── Pre-flight: is the source worth re-encoding at all? ────────────
        # Low bits-per-pixel sources mostly come out the same size or bigger
        # (see scanner.DEFAULT_MIN_SOURCE_BPP); skip them before spending an
        # encode. Jobs that upscale/convert to 3D are exempt.
        reason = None if self._unmet else self._low_bitrate_skip_reason()
        if reason:
            optimizarr_logger.app_logger.info("%s: %s", Path(source_path).name, reason)
            devlog('enc_skip_bpp', id=self.queue_item_id, f=Path(source_path).name)
            db.update_queue_item(
                self.queue_item_id, status='kept_original', progress=0.0,
                phase=None, phase_progress=0.0, phase_eta_seconds=0,
                error_message=reason, retry_after=None)
            return False

        # ── Pre-flight: destination name must be free ───────────────────────
        # When the profile changes container (.mp4 source → .mkv output) the
        # encode has to land on a name we don't own. Catching a collision here
        # costs a stat() instead of the hours of encoding it would take to hit
        # the same wall in _finalize_encoding.
        _src = Path(source_path)
        _ext = {'mkv': '.mkv', 'mp4': '.mp4', 'webm': '.webm'}.get(
            self.profile.get('container', 'mkv'), '.mkv')
        _dest = _src.parent / f"{_src.stem}{_ext}"
        if (os.path.normcase(str(_dest)) != os.path.normcase(str(_src))
                and _dest.exists()):
            msg = (f"Destination already exists: {_dest.name}. Another file "
                   f"already occupies the encoded name — remove or rename it "
                   f"(they are usually duplicates — see Duplicates) and "
                   f"re-queue.")
            optimizarr_logger.app_logger.warning(
                "Skipping %s — destination %s already exists",
                _src.name, _dest.name)
            devlog('enc_collision', id=self.queue_item_id, f=_src.name,
                   dest=_dest.name)
            db.update_queue_item(
                self.queue_item_id,
                status='failed',
                progress=0.0,
                phase=None,
                phase_progress=0.0,
                phase_eta_seconds=0,
                error_message=msg,
                retry_after=None,
            )
            return False

        db.update_queue_item(
            self.queue_item_id,
            status='processing', notice=None,
            started_at=utc_now().strftime('%Y-%m-%d %H:%M:%S')
        )

        self._job_started_monotonic = time.monotonic()
        devlog('enc_start', id=self.queue_item_id,
               f=Path(self.queue_item['file_path']).name,
               c=self.profile.get('codec'))

        # ── Determine input file (may be replaced by stereo/upscaled version) ─
        original_input = self.queue_item['file_path']
        encode_input   = original_input       # may be overridden below
        stereo_temp    = None                 # path to clean up after encode
        upscale_temp   = None                 # path to clean up after encode
        upscale_info: Dict = {}               # filled by the upscale pipeline

        # ── Parse plans ──────────────────────────────────────────────────────
        stereo_plan_raw = self.queue_item.get('stereo_plan')
        if stereo_plan_raw:
            try:
                stereo_plan = _json.loads(stereo_plan_raw) if isinstance(stereo_plan_raw, str) else stereo_plan_raw
            except Exception:
                stereo_plan = {}
        else:
            stereo_plan = {}

        upscale_plan_raw = self.queue_item.get('upscale_plan')
        if upscale_plan_raw:
            try:
                upscale_plan = _json.loads(upscale_plan_raw) if isinstance(upscale_plan_raw, str) else upscale_plan_raw
            except Exception:
                upscale_plan = {}
        else:
            upscale_plan = {}

        has_stereo  = stereo_plan.get('enabled', False)
        has_upscale = upscale_plan.get('enabled', False)
        if has_upscale and self._source_already_at_target(original_input, upscale_plan):
            has_upscale = False
        self._preprocessed = bool(has_stereo or has_upscale)

        # ── A finished encode from an earlier run: use it ────────────────────
        if not self._preprocessed and self._finished_output_on_disk():
            optimizarr_logger.app_logger.info(
                "%s: a complete encode from an earlier run is already on disk "
                "— finalizing it instead of encoding again",
                Path(original_input).name)
            devlog('enc_adopt', id=self.queue_item_id, f=Path(original_input).name)
            self._adopted = True
            self._finalize_encoding()
            return True

        # ── Calculate progress ranges per phase ──────────────────────────────
        # Three phases: stereo → upscale → handbrake
        # Each active phase gets an equal share of the pre-handbrake half,
        # and HandBrake always gets the final 50%.
        pre_phases = int(has_stereo) + int(has_upscale)
        if pre_phases == 2:
            stereo_start, stereo_end   = 0.0, 25.0
            upscale_start, upscale_end = 25.0, 50.0
        elif pre_phases == 1:
            stereo_start, stereo_end   = 0.0, 50.0    # only if has_stereo
            upscale_start, upscale_end = 0.0, 50.0    # only if has_upscale
        else:
            stereo_start = stereo_end = 0.0
            upscale_start = upscale_end = 0.0

        hb_start = 50.0 if pre_phases > 0 else 0.0
        hb_range = 50.0 if pre_phases > 0 else 100.0

        # ── Stereo phase ─────────────────────────────────────────────────────
        if has_stereo:
            from app.stereo import run_stereo_pipeline, cleanup_stereo_workdir

            s_mode       = stereo_plan.get('mode', '2d_to_3d')
            s_format     = stereo_plan.get('format', 'half_sbs')
            s_divergence = stereo_plan.get('divergence', 2.0)
            s_convergence = stereo_plan.get('convergence', 0.5)
            s_depth_model = stereo_plan.get('depth_model', 'Any_V2_S')

            optimizarr_logger.app_logger.info(
                "Stereo phase: %s (%s → %s)", original_input, s_mode, s_format
            )

            s_range = stereo_end - stereo_start

            db.update_queue_item(self.queue_item_id, phase='stereo',
                                 phase_progress=0.0, phase_eta_seconds=0)

            def _stereo_progress(pct: float, eta: Optional[float] = None):
                mapped = stereo_start + (pct / 100.0) * s_range
                self.progress = mapped
                db.update_queue_item(
                    self.queue_item_id, progress=mapped, phase='stereo',
                    phase_progress=pct,
                    phase_eta_seconds=int(eta) if eta and eta > 0 else 0,
                )
                if progress_callback:
                    progress_callback(mapped)

            stereo_path = run_stereo_pipeline(
                input_path=original_input,
                mode=s_mode,
                stereo_format=s_format,
                divergence=s_divergence,
                convergence=s_convergence,
                depth_model=s_depth_model,
                progress_callback=_stereo_progress,
            )

            if stereo_path:
                encode_input = stereo_path
                stereo_temp  = stereo_path
                optimizarr_logger.app_logger.info(
                    "Stereo complete — continuing from temp: %s", stereo_path
                )
            else:
                optimizarr_logger.app_logger.warning(
                    "Stereo conversion failed for %s — encoding original file instead",
                    original_input,
                )
                self._note("3D conversion failed — encoded without it")

        if self._manually_stopped:
            # Stopped during the stereo phase — don't start an upscale/encode
            if stereo_temp:
                from app.stereo import cleanup_stereo_workdir
                cleanup_stereo_workdir(stereo_temp)
            return False

        # ── Upscale phase ────────────────────────────────────────────────────
        if has_upscale:
            from app.upscaler import run_upscale_pipeline, cleanup_upscale_workdir

            upscaler_key = upscale_plan.get('upscaler_key', 'realesrgan')
            model        = upscale_plan.get('model', 'realesrgan-x4plus')
            factor       = upscale_plan.get('factor', 2)
            if upscaler_key == 'auto':
                # "Auto per file": animated -> Real-CUGAN Pro, live -> RTX VSR
                # (or the engines chosen in Settings -> Content Detection)
                from app import content_classifier as cc
                ctype = cc.ensure_classified(self.queue_item)
                upscaler_key, model = cc.auto_choice(ctype)
                optimizarr_logger.app_logger.info(
                    "Auto upscaler: %s is %s -> %s %s", Path(encode_input).name,
                    ctype or "unclassified", upscaler_key, model)
                if ctype in (None, 'uncertain'):
                    self._note(f"Content type {'unknown' if ctype is None else 'uncertain'} "
                               f"— auto upscaler used the live-action engine ({upscaler_key})")

            optimizarr_logger.app_logger.info(
                "Upscale phase: %s (×%d, model=%s)", encode_input, factor, model
            )

            u_range = upscale_end - upscale_start
            db.update_queue_item(self.queue_item_id, phase='upscale',
                                 phase_progress=0.0, phase_eta_seconds=0,
                                 current_fps=0, eta_seconds=0)

            def _upscale_progress(pct: float, eta: Optional[float] = None):
                mapped = upscale_start + (pct / 100.0) * u_range
                self.progress = mapped
                # eta_seconds is the row's overall "time left" figure. During
                # the upscale that IS the upscale's ETA plus the encode still
                # to come; the encode part is unknowable until HandBrake
                # starts, so report the AI time and let the phase bar label it.
                db.update_queue_item(
                    self.queue_item_id, progress=mapped, phase='upscale',
                    phase_progress=pct,
                    phase_eta_seconds=int(eta) if eta and eta > 0 else 0,
                    eta_seconds=int(eta) if eta and eta > 0 else 0,
                )
                if progress_callback:
                    progress_callback(mapped)

            def _register_pipeline_proc(proc):
                self.pipeline_process = proc

            upscaled_path = run_upscale_pipeline(
                input_path=encode_input,
                upscaler_key=upscaler_key,
                model=model,
                factor=factor,
                progress_callback=_upscale_progress,
                register_process=_register_pipeline_proc,
                result_info=upscale_info,
            )

            if self._manually_stopped:
                # Stopped mid-upscale — don't fall through and encode anyway
                if stereo_temp:
                    from app.stereo import cleanup_stereo_workdir
                    cleanup_stereo_workdir(stereo_temp)
                return False

            if upscaled_path:
                encode_input  = upscaled_path
                upscale_temp  = upscaled_path
                try:
                    from app.scanner import upscale_work_mpf
                    self._upscale_work_mpf = upscale_work_mpf(
                        self.queue_item.get('current_specs'), upscale_plan)
                except Exception:
                    self._upscale_work_mpf = 0.0
                optimizarr_logger.app_logger.info(
                    "Upscale complete — encoding from temp: %s", upscaled_path
                )
            else:
                optimizarr_logger.app_logger.warning(
                    "Upscale failed for %s — encoding original file instead",
                    original_input,
                )
                self._note(f"AI upscale ({upscaler_key} {model}) failed — encoded without "
                           f"upscaling; see the log")

        # ── Target quality: choose --quality from a VMAF goal (plain encodes) ─
        if not self._preprocessed and float(self.profile.get('target_vmaf') or 0) > 0:
            searched = not self.queue_item.get('tq_quality')
            tq_started = time.monotonic()
            if self._run_target_quality() == 'skip':
                return False
            if searched:
                # Runs before the encode clock starts: learned separately so
                # Fastest First can add it to items that still need a search.
                self._tq_search_seconds = round(time.monotonic() - tq_started, 1)

        # ── Build HandBrake command (encode_input may be stereo/upscaled) ────
        cmd = self.build_command(input_override=encode_input,
                                 size_override=upscale_info.get('target_size'))
        optimizarr_logger.log_handbrake_start(original_input, cmd)

        try:
            self._hb_started_monotonic = time.monotonic()
            self._note_concurrency()
            db.update_queue_item(self.queue_item_id, phase='encode',
                                 phase_progress=0.0, phase_eta_seconds=0,
                                 eta_seconds=0)
            self.process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                encoding='utf-8',
                errors='replace',
            )

            if self.resource_limits.get('nice_level'):
                resource_throttler.set_process_priority(
                    self.process.pid,
                    self.resource_limits['nice_level']
                )

            if self.resource_limits.get('enable_throttling'):
                self.monitoring_thread = threading.Thread(
                    target=self._monitor_resources, daemon=True
                )
                self.monitoring_thread.start()

            last_lines = []  # Keep last 20 lines for diagnostics
            last_db_write = 0.0
            json_stream = HBJsonStream()

            for line in self.process.stdout:
                line_stripped = line.rstrip()
                if line_stripped:
                    last_lines.append(line_stripped)
                    if len(last_lines) > 20:
                        last_lines.pop(0)
                    optimizarr_logger.log_handbrake_output(line_stripped)

                # Primary: structured --json Progress blocks. Fallback: the
                # legacy "Encoding: task…" regex (older HandBrake or a custom
                # build without JSON output).
                parsed = None
                block = json_stream.feed(line_stripped)
                if block:
                    parsed = parse_hb_json_progress(block[0], block[1])
                if parsed is None:
                    parsed = parse_hb_progress(line)
                if parsed:
                    hb_pct, fps, hb_eta = parsed
                    # Remap HandBrake 0-100 → hb_start to hb_start+hb_range
                    self.progress = hb_start + (hb_pct / 100.0) * hb_range

                    # Throttle DB writes to ~every 2s: HandBrake emits many
                    # progress lines per second and each update_queue_item
                    # takes the global write lock, starving UI reads.
                    now = time.monotonic()
                    if now - last_db_write >= 2.0:
                        last_db_write = now
                        fields = {'progress': self.progress,
                                  'phase': 'encode',
                                  'phase_progress': hb_pct}
                        if fps is not None:
                            fields['current_fps'] = fps
                        if hb_eta is not None:
                            fields['eta_seconds'] = hb_eta
                            fields['phase_eta_seconds'] = hb_eta
                        db.update_queue_item(self.queue_item_id, **fields)

                    if progress_callback:
                        progress_callback(self.progress)

            return_code = self.process.wait()

            if return_code == 0:
                self._finalize_encoding()
                return True
            else:
                # stop() already set status='cancelled' — don't overwrite it
                if self._manually_stopped:
                    return False

                # Include last HandBrake output in error for diagnostics
                tail = '\n'.join(last_lines[-5:]) if last_lines else '(no output captured)'
                optimizarr_logger.log_handbrake_error(
                    original_input,
                    f"HandBrakeCLI exited with code {return_code}\n{tail}"
                )
                final_status = self._handle_failure(
                    f"HandBrakeCLI exited with code {return_code}: {tail[:200]}"
                )
                # Only notify on permanent failure, not on auto-retry
                if final_status == 'failed':
                    try:
                        from app.notifications import notify_encode_failed
                        notify_encode_failed(original_input, f"Exit code {return_code}", self.profile.get('name', ''))
                    except Exception:
                        pass
                return False

        except Exception as e:
            if self._manually_stopped:
                return False
            optimizarr_logger.log_handbrake_error(original_input, str(e))
            final_status = self._handle_failure(str(e))
            if final_status == 'failed':
                try:
                    from app.notifications import notify_encode_failed
                    notify_encode_failed(original_input, str(e), self.profile.get('name', ''))
                except Exception:
                    pass
            return False

        finally:
            # Clean up stereo temp file/directory
            if stereo_temp:
                from app.stereo import cleanup_stereo_workdir
                cleanup_stereo_workdir(stereo_temp)
            # Clean up upscale temp file/directory
            if upscale_temp:
                from app.upscaler import cleanup_upscale_workdir
                cleanup_upscale_workdir(upscale_temp)
    
    def _diagnose_short_output(self, input_path, out_duration: float,
                               source_duration: float, tolerance: float):
        """Work out WHY the encode came out shorter than the source's duration.

        A container's duration is the length of its longest track, not the
        length of its picture. WEB-DL mkvs routinely carry a subtitle track
        that runs a minute past the last video frame, so a perfectly complete
        encode reads as "88s short" against the container. Failing those threw
        away good encodes and left whole seasons stuck.

        So instead of trusting the declared duration, ask the source directly
        whether it holds any picture past the point the encode ends:

          'ok'          — it does not. The encode is complete; the container
                          duration was simply counting a longer sidecar track.
          'bad_source'  — it does not, but the source's own VIDEO stream
                          claimed it should. The source file is damaged or
                          incomplete (truncated download): no encode of it can
                          ever be whole.
          'truncated'   — it does. HandBrake stopped early (disk full mid-mux,
                          bad source tail), or we could not verify either way.
                          Keep the original.

        Returns (verdict, message).
        """
        from app.scanner import probe_last_video_pts, probe_declared_video_duration

        short_by = source_duration - out_duration
        # Start a little before the output ends so a stream whose final packet
        # lands just shy of the reported duration still registers.
        real_end = probe_last_video_pts(
            str(input_path), start_seconds=out_duration - 10)

        if real_end is None:
            return 'truncated', (
                f"Output duration {out_duration:.0f}s is shorter than source "
                f"{source_duration:.0f}s and the source could not be re-probed "
                f"to confirm — output kept out of the library and original "
                f"file kept")

        if real_end > out_duration + tolerance:
            return 'truncated', (
                f"Output duration {out_duration:.0f}s is shorter than source "
                f"{source_duration:.0f}s — the source really does hold video "
                f"through {real_end:.0f}s, so the encode stopped "
                f"{real_end - out_duration:.0f}s early; original file kept")

        declared = probe_declared_video_duration(str(input_path))
        if declared and real_end < declared - tolerance:
            return 'bad_source', (
                f"Source file is damaged: its video stream declares "
                f"{declared:.0f}s but the file only contains picture through "
                f"{real_end:.0f}s. The encode is not at fault — re-download "
                f"this file. Original left untouched.")

        return 'ok', (
            f"source container claims {source_duration:.0f}s but its video "
            f"ends at {real_end:.0f}s (a longer subtitle/metadata track "
            f"inflates the container duration); encode is complete at "
            f"{out_duration:.0f}s, {short_by:.0f}s of the claim was never "
            f"picture")

    def _source_duration(self) -> float:
        """The source's runtime in seconds from its queued specs, 0 if unknown."""
        specs = self.queue_item.get('current_specs')
        if isinstance(specs, str):
            try:
                import json as _cjson
                specs = _cjson.loads(specs)
            except (ValueError, TypeError):
                specs = {}
        duration = 0.0
        if isinstance(specs, dict):
            duration = float(specs.get('duration') or 0)
        return duration or float(self.queue_item.get('duration_seconds') or 0)

    def _finished_output_on_disk(self) -> bool:
        """Whether {stem}_optimized from an earlier run is a whole encode on
        this profile. Finalize used to miss outputs past 260 characters and
        fail the row, leaving the finished encode behind. Anything partial
        or off-profile is left for HandBrake to overwrite."""
        from app.scanner import scanner as _probe_scanner, profile_targets, unmet_targets
        src = Path(self.queue_item['file_path'])
        ext = {'mkv': '.mkv', 'mp4': '.mp4', 'webm': '.webm'}.get(
            self.profile.get('container', 'mkv'), '.mkv')
        out_fs = Path(fs_path(src.parent / f"{src.stem}_optimized{ext}"))
        source_duration = self._source_duration()
        if source_duration <= 0 or not out_fs.exists():
            return False
        try:
            specs = _probe_scanner.analyze_file(str(out_fs)) or {}
        except Exception:
            return False
        out_duration = float(specs.get('duration') or 0)
        # Same tolerance as finalize's truncation check
        tolerance = max(5.0, source_duration * 0.02)
        if out_duration <= 0 or abs(out_duration - source_duration) > tolerance:
            return False
        return not unmet_targets(specs, profile_targets(self.profile))

    def _finalize_encoding(self):
        """Replace original file with encoded version and update database."""
        from app.logger import optimizarr_logger
        from app.devlog import devlog

        input_path = Path(self.queue_item['file_path'])

        # Finalizing is its own phase, and not a quick one: it re-probes the
        # output with ffprobe and moves a multi-GB file. Without a marker the
        # row just sat at 100% looking hung.
        db.update_queue_item(self.queue_item_id, phase='finalize',
                             phase_progress=0.0, phase_eta_seconds=0,
                             current_fps=0, eta_seconds=0)

        # Determine output extension based on container format
        container = self.profile.get('container', 'mkv')
        ext_map = {'mkv': '.mkv', 'mp4': '.mp4', 'webm': '.webm'}
        output_ext = ext_map.get(container, '.mkv')
        output_path = input_path.parent / f"{input_path.stem}_optimized{output_ext}"
        # File operations use the long-path form (app.winpath): past 260
        # characters a plain exists() is False for a file that is there.
        # The plain paths stay for the database, logs and messages.
        src_fs = Path(fs_path(input_path))
        out_fs = Path(fs_path(output_path))

        if not out_fs.exists():
            # Diagnostic: list files in the directory that match the stem
            try:
                nearby = [f.name for f in src_fs.parent.iterdir()
                          if input_path.stem in f.name and f.name != input_path.name]
            except Exception:
                nearby = []
            diag = f"Expected: {output_path}"
            if nearby:
                diag += f" | Found nearby: {', '.join(nearby[:5])}"
            else:
                diag += " | No matching files found in directory"
            optimizarr_logger.app_logger.error("Output file not found: %s", diag)

            db.update_queue_item(
                self.queue_item_id,
                status='failed',
                error_message=f"Output file not found after encoding. {diag}"
            )
            optimizarr_logger.log_handbrake_error(
                str(input_path), 'Output file not found after encoding'
            )
            return

        # Get file sizes
        original_size = src_fs.stat().st_size
        new_size = out_fs.stat().st_size
        savings = original_size - new_size

        # ── Sanity-check the output BEFORE deleting the original ──────────
        # HandBrake can exit 0 with a truncated file (disk full mid-mux, bad
        # source tail). Deleting the original is irreversible, so compare
        # durations first. A shorter output is only a SUSPICION — container
        # durations lie — so _diagnose_short_output re-probes the source
        # before anything is thrown away.
        source_duration = self._source_duration()
        if source_duration > 0:
            try:
                from app.scanner import scanner as _probe_scanner
                out_specs = _probe_scanner.analyze_file(str(out_fs)) or {}
                out_duration = float(out_specs.get('duration') or 0)
            except Exception:
                out_duration = 0.0
            # Tolerance: 5s or 2% of runtime, whichever is larger. Only fail
            # when we could actually measure the output (ffprobe available).
            tolerance = max(5.0, source_duration * 0.02)
            if out_duration > 0 and out_duration < source_duration - tolerance:
                verdict, msg = self._diagnose_short_output(
                    input_path, out_duration, source_duration, tolerance)

                if verdict == 'ok':
                    # Container duration was overstated; the encode holds
                    # everything the source actually had. Carry on.
                    optimizarr_logger.app_logger.info(
                        "Short output accepted for %s: %s", input_path.name, msg)
                    devlog('enc_shortok', id=self.queue_item_id,
                           f=input_path.name, out=round(out_duration),
                           claimed=round(source_duration))
                else:
                    optimizarr_logger.app_logger.error(
                        "%s for %s: %s",
                        'Damaged source' if verdict == 'bad_source'
                        else 'Truncated output',
                        input_path.name, msg)
                    try:
                        out_fs.unlink()
                    except OSError:
                        pass
                    db.update_queue_item(
                        self.queue_item_id,
                        # A damaged source can never encode fully, so retrying
                        # it is wasted GPU time — quarantine keeps the file
                        # untouched and takes it out of rotation instead.
                        status=('quarantined' if verdict == 'bad_source'
                                else 'failed'),
                        phase=None,
                        phase_progress=0.0,
                        phase_eta_seconds=0,
                        retry_after=None,
                        error_message=msg,
                    )
                    optimizarr_logger.log_handbrake_error(str(input_path), msg)
                    return

        # ── Keep the original if the encode isn't worth it ─────────────────
        # A source that already meets its profile is only replaced when the
        # encode is meaningfully smaller: low-bitrate sources often come out
        # LARGER at a fixed CRF (this install's history: 899 of ~5,000 plain
        # encodes grew, +94 GB). A source that DOESN'T meet it (wrong codec,
        # over a resolution/framerate/bitrate ceiling) is replaced even if it
        # grew: the goal is every file on the profile's codec and quality, and
        # holding conversions to "don't grow" left the leanest sources either
        # unconverted or encoded worse than the rest. Only an implausible
        # blow-up (CONVERSION_SANITY_RATIO) is discarded as a broken encode.
        # Upscale/3D jobs are exempt — growth is the point there.
        if not self._preprocessed and original_size > 0:
            change = (new_size - original_size) / original_size * 100
            if self._unmet:
                ratio = new_size / original_size
                predicted = (db.get_queue_item(self.queue_item_id) or {}).get('tq_size_ratio')
                # The samples predict size from 30 s of video, so a file the
                # search placed under the ratio can land a little over it.
                # That matches the prediction — only a result far past it
                # (or past the ratio with no prediction) is a broken encode.
                foreseen = (predicted is not None and predicted <= CONVERSION_SANITY_RATIO
                            and ratio <= predicted * PREDICTION_MISS_RATIO)
                rejected = ratio > CONVERSION_SANITY_RATIO and not foreseen
                rule = (f"doesn't meet the profile ({'; '.join(self._unmet)}), but more "
                        f"than {CONVERSION_SANITY_RATIO:g}x its size"
                        + (f" and {ratio / predicted:.1f}x what the quality search predicted"
                           if predicted else "")
                        + " means the encode went wrong")
            else:
                min_pct = min_savings_percent()
                rejected = savings < original_size * (min_pct / 100.0)
                rule = f"already meets the profile, so needs ≥{min_pct:g}% savings"
            if rejected:
                try:
                    out_fs.unlink()
                except OSError:
                    pass
                msg = (f"Kept original — re-encode was {change:+.1f}% "
                       f"({new_size / 1024**2:.0f} MB vs {original_size / 1024**2:.0f} MB); "
                       f"source {rule}")
                # Judged just now under the current policy: without the stamp
                # the conformance sweep re-queued it at once, and the cached
                # quality made the same encode with the same result.
                from app.queue_maintenance import conformance_stamp
                db.update_queue_item(
                    self.queue_item_id, status='kept_original', progress=100.0,
                    phase=None, phase_progress=0.0, phase_eta_seconds=0,
                    eta_seconds=0, current_fps=0, error_message=msg,
                    notice=self._notice_text(),
                    conformance_checked=conformance_stamp(self.profile),
                    completed_at=utc_now().strftime('%Y-%m-%d %H:%M:%S'))
                optimizarr_logger.app_logger.info("%s: %s", input_path.name, msg)
                from app.devlog import devlog
                devlog('kept_original', id=self.queue_item_id, pct=round(change, 1))
                return

        # Calculate encoding duration for the speed learner, minus thermal
        # pauses.Plain encodes: HandBrake phase only. Preprocessed jobs
        # (upscale/stereo): the whole pipeline — their true cost IS the
        # multi-hour AI phase, and they're learned as a separate group so
        # they can't pollute the plain-encode ratios.
        encoding_time = 0
        phase_start = (getattr(self, '_job_started_monotonic', None)
                       if self._preprocessed else self._hb_started_monotonic)
        if phase_start is not None:
            paused = self._paused_seconds
            if self._paused_at_monotonic is not None:
                paused += time.monotonic() - self._paused_at_monotonic
            encoding_time = max(0, int(time.monotonic() - phase_start - paused))
        else:
            # Fallback (shouldn't happen): legacy wall-clock from started_at
            started_at = self.queue_item.get('started_at')
            if started_at:
                try:
                    start_dt = datetime.strptime(started_at, '%Y-%m-%d %H:%M:%S')
                    encoding_time = int((utc_now() - start_dt).total_seconds())
                except (ValueError, TypeError):
                    encoding_time = 0
        if getattr(self, '_adopted', False):
            encoding_time = 0   # encoded in an earlier run: no speed sample

        final_path = input_path.parent / f"{input_path.stem}{output_ext}"
        final_fs = Path(fs_path(final_path))
        # Same name as the source when the container didn't change.
        # normcase because Windows paths are case-insensitive.
        in_place = (os.path.normcase(str(final_path))
                    == os.path.normcase(str(input_path)))

        # A container change lands the encode on a name we don't own. If a
        # DIFFERENT file already holds it — typically the same title already
        # present as .mkv next to the .mp4 — claiming it would destroy a file
        # nobody asked us to touch. Refuse, and keep the source: the old order
        # (unlink source, THEN rename) had already deleted the original by
        # this point, so the failed rename left only the _optimized temp,
        # which the orphan sweeper then deleted as well. That path lost files.
        if not in_place and final_fs.exists():
            msg = (f"Destination already exists: {final_path.name}. Another "
                   f"file already occupies the encoded name, so the original "
                   f"was kept and nothing was overwritten. Remove or rename "
                   f"the existing file (they are usually duplicates — see "
                   f"Duplicates) and re-queue.")
            optimizarr_logger.app_logger.error(
                "Destination collision for %s: %s already exists — original kept",
                input_path.name, final_path.name)
            # Our own output is redundant now; the source is still intact.
            self._cleanup_partial_output()
            db.update_queue_item(
                self.queue_item_id,
                status='failed',
                phase=None,
                phase_progress=0.0,
                phase_eta_seconds=0,
                error_message=msg,
            )
            optimizarr_logger.log_handbrake_error(str(input_path), msg)
            return

        try:
            if in_place:
                # Atomic overwrite of the source — no window in which neither
                # the original nor the encode exists.
                os.replace(out_fs, final_fs)
            else:
                # Move the encode into place FIRST, drop the source only once
                # it is safely there. rename() (not replace()) so a file that
                # appeared since the check above still can't be clobbered.
                out_fs.rename(final_fs)
                try:
                    src_fs.unlink()
                except OSError as unlink_err:
                    # Encode is in place and correct; only the old container
                    # lingers. Worth a warning, not a failure.
                    optimizarr_logger.app_logger.warning(
                        "Encoded %s but could not remove the original %s: %s",
                        final_path.name, input_path.name, unlink_err)

            # Update queue item
            db.update_queue_item(
                self.queue_item_id,
                status='completed',
                notice=self._notice_text(),
                progress=100.0,
                current_fps=0,
                eta_seconds=0,
                phase=None,
                phase_progress=0.0,
                phase_eta_seconds=0,
                completed_at=utc_now().strftime('%Y-%m-%d %H:%M:%S')
            )

            # The drive just got room back: files held for space on it are
            # tried now rather than when their hold runs out.
            try:
                from app.queue_maintenance import _drive_of
                db.release_space_holds(_space_notice_prefix(_drive_of(str(final_path))))
            except Exception as e:
                optimizarr_logger.app_logger.warning("Space holds not released: %s", e)

            # Tell Sonarr/Radarr the file changed (size, codec, maybe its
            # extension) so they rescan instead of showing stale info.
            try:
                from app.arr_paths import refresh_in_background
                refresh_in_background(str(final_path))
            except Exception as e:
                optimizarr_logger.app_logger.warning("Arr refresh not started: %s", e)

            # Add to history — use db.add_history so all fields are populated
            # Extract video duration from current_specs for encode speed tracking
            specs = self.queue_item.get('current_specs', {})
            if isinstance(specs, str):
                try:
                    import json as _json
                    specs = _json.loads(specs)
                except (ValueError, TypeError):
                    specs = {}
            video_duration = specs.get('duration', 0)

            db.add_history(
                file_path=str(final_path),
                profile_name=self.profile['name'],
                original_size_bytes=original_size,
                new_size_bytes=new_size,
                savings_bytes=savings,
                encoding_time_seconds=encoding_time,
                codec=self.profile.get('codec'),
                container=container,
                duration_seconds=video_duration,
                preprocessed=self._preprocessed,
                pre_work_mpf=self._upscale_work_mpf,
                **self._speed_metrics(specs),
            )

            devlog('enc_done', id=self.queue_item_id, f=final_path.name,
                   s=encoding_time, sv=savings)

            # Log completion
            savings_pct = (savings / original_size * 100) if original_size > 0 else 0
            optimizarr_logger.log_handbrake_complete(str(input_path), {
                "original_size_mb": original_size / (1024 ** 2),
                "new_size_mb": new_size / (1024 ** 2),
                "savings_percent": savings_pct,
                "duration_seconds": encoding_time,
            })

            # Fire notification
            try:
                from app.notifications import notify_encode_complete
                notify_encode_complete(
                    str(input_path), original_size, new_size,
                    savings, encoding_time, self.profile['name']
                )
            except Exception:
                pass

        except Exception as e:
            optimizarr_logger.log_handbrake_error(str(input_path), str(e))
            db.update_queue_item(
                self.queue_item_id,
                status='failed',
                error_message=f"Finalization error: {e}"
            )
    
    def pause(self, reason: str = None):
        """Pause the encoding job.
        
        On Linux/macOS: uses SIGSTOP/SIGCONT for true process suspension.
        On Windows: SIGSTOP is not available; we use psutil to suspend the
        process tree instead (suspend all child processes too).
        """
        if self.process and not self.is_paused:
            try:
                if platform.system() == "Windows":
                    # Windows: suspend via psutil process tree
                    import psutil
                    try:
                        parent = psutil.Process(self.process.pid)
                        for child in parent.children(recursive=True):
                            child.suspend()
                        parent.suspend()
                    except psutil.NoSuchProcess:
                        pass
                else:
                    # Linux/macOS: SIGSTOP
                    self.process.send_signal(signal.SIGSTOP)

                self.is_paused = True
                self.paused_reason = reason
                self._paused_at_monotonic = time.monotonic()

                db.update_queue_item(
                    self.queue_item_id,
                    status='paused',
                    paused_reason=reason
                )
                from app.devlog import devlog
                devlog('throttle', a='pause', why=(reason or '')[:80])
                optimizarr_logger.app_logger.info(f"⏸ Paused: {reason}")
            except Exception as e:
                optimizarr_logger.app_logger.error(f"✗ Error pausing: {e}")

    def resume(self):
        """Resume a paused encoding job."""
        if self.process and self.is_paused:
            try:
                if platform.system() == "Windows":
                    import psutil
                    try:
                        parent = psutil.Process(self.process.pid)
                        for child in parent.children(recursive=True):
                            child.resume()
                        parent.resume()
                    except psutil.NoSuchProcess:
                        pass
                else:
                    self.process.send_signal(signal.SIGCONT)

                self.is_paused = False
                self.paused_reason = None
                if self._paused_at_monotonic is not None:
                    self._paused_seconds += time.monotonic() - self._paused_at_monotonic
                    self._paused_at_monotonic = None

                db.update_queue_item(
                    self.queue_item_id,
                    status='processing',
                    paused_reason=None
                )
                from app.devlog import devlog
                devlog('throttle', a='resume')
                optimizarr_logger.app_logger.info(f"▶ Resumed encoding")
            except Exception as e:
                optimizarr_logger.app_logger.error(f"✗ Error resuming: {e}")
    
    def _cleanup_partial_output(self):
        """Remove the partial _optimized.* output file if it exists.

        Used on manual stop and on failure — a half-written HandBrake output
        is useless and would otherwise linger next to the source file.
        """
        try:
            original_path = Path(self.queue_item['file_path'])
            container = self.profile.get('container', 'mkv')
            ext_map = {'mkv': '.mkv', 'mp4': '.mp4', 'webm': '.webm'}
            output_ext = ext_map.get(container, '.mkv')
            temp_out = Path(fs_path(
                original_path.parent / f"{original_path.stem}_optimized{output_ext}"))
            if not temp_out.exists():
                return
            # Windows doesn't release the file handle the instant the process
            # is killed (WinError 32: file in use). Retry a few times before
            # giving up so the partial output doesn't linger.
            for attempt in range(5):
                try:
                    temp_out.unlink()
                    optimizarr_logger.app_logger.info(f"🗑 Removed partial output: {temp_out.name}")
                    return
                except PermissionError:
                    time.sleep(0.5)
                except FileNotFoundError:
                    return
            optimizarr_logger.app_logger.warning(f"⚠ Could not remove partial output (still locked): {temp_out.name}")
        except Exception as e:
            optimizarr_logger.app_logger.warning(f"⚠ Could not remove partial output: {e}")

    def _handle_failure(self, error_message: str) -> str:
        """Apply retry logic on encode failure.

        Reads ``max_retries`` (default 3). If the item is under the limit it is
        re-queued as 'pending' with an incremented retry_count; otherwise it is
        marked 'failed' permanently. Also cleans up the partial output file.
        Returns the resulting status ('pending' or 'failed').
        """
        from app.logger import optimizarr_logger
        from app.devlog import devlog

        self._cleanup_partial_output()

        try:
            max_retries = int(db.get_setting('max_retries', '3'))
        except (ValueError, TypeError):
            max_retries = 3

        # Re-read retry_count from DB — self.queue_item may be stale
        current = db.get_queue_item(self.queue_item_id) or {}
        retry_count = current.get('retry_count', 0) or 0

        if retry_count < max_retries:
            new_count = retry_count + 1
            # Exponential backoff so a transient failure doesn't burn every
            # retry in seconds: 60s, 120s, 240s … capped at 30 min.
            delay = min(60 * (2 ** (new_count - 1)), 1800)
            retry_at = (utc_now() + timedelta(seconds=delay)).strftime(
                '%Y-%m-%d %H:%M:%S')
            db.update_queue_item(
                self.queue_item_id,
                status='pending',
                retry_count=new_count,
                retry_after=retry_at,
                progress=0.0,
                current_fps=0,
                eta_seconds=0,
                phase=None,
                phase_progress=0.0,
                phase_eta_seconds=0,
                error_message=f"Retry {new_count}/{max_retries} in {delay}s: {error_message[:180]}",
            )
            optimizarr_logger.app_logger.warning(
                "Encode failed (item %s) — retry %d/%d in %ds",
                self.queue_item_id, new_count, max_retries, delay
            )
            devlog('enc_retry', id=self.queue_item_id, n=new_count,
                   delay=delay, err=error_message[:150])
            return 'pending'

        db.update_queue_item(
            self.queue_item_id,
            status='failed',
            current_fps=0,
            eta_seconds=0,
            phase=None,
            phase_progress=0.0,
            phase_eta_seconds=0,
            error_message=error_message[:500],
        )
        optimizarr_logger.app_logger.error(
            "Encode failed permanently (item %s) after %d retries",
            self.queue_item_id, retry_count
        )
        devlog('enc_fail', id=self.queue_item_id, n=retry_count,
               err=error_message[:150])
        return 'failed'

    def stop(self, mark_cancelled: bool = True):
        """Stop the encoding job.

        Kills the full HandBrakeCLI process tree via psutil (terminate() only
        kills the parent; child processes survive on Windows) and cleans up the
        partial output file.

        Args:
            mark_cancelled: When True (manual stop) the item is set to
                'cancelled'. When False (server shutdown) the status is left
                untouched so startup recovery can re-queue it as 'pending'.
        """
        self._manually_stopped = True
        self.stop_monitoring = True
        if self.monitoring_thread and self.monitoring_thread.is_alive():
            self.monitoring_thread.join(timeout=2)

        # Kill any pre-phase subprocess (ffmpeg extraction/reassembly or the
        # AI upscaler). Without this, stopping during the upscale phase left
        # the upscaler running as a GPU-burning orphan — there is no HandBrake
        # process yet at that point, so the block below had nothing to kill.
        pipeline_proc = self.pipeline_process
        if pipeline_proc is not None and pipeline_proc.poll() is None:
            try:
                import psutil as _psutil
                try:
                    parent = _psutil.Process(pipeline_proc.pid)
                    for child in parent.children(recursive=True):
                        child.kill()
                    parent.kill()
                except _psutil.NoSuchProcess:
                    pass
            except Exception:
                try:
                    pipeline_proc.kill()
                except Exception:
                    pass

        if self.process:
            try:
                import psutil as _psutil
                try:
                    parent = _psutil.Process(self.process.pid)
                    for child in parent.children(recursive=True):
                        child.kill()
                    parent.kill()
                except _psutil.NoSuchProcess:
                    pass
                try:
                    self.process.wait(timeout=10)
                except Exception:
                    pass
            except Exception as e:
                # psutil unavailable or process already gone — fall back
                try:
                    self.process.terminate()
                    self.process.wait(timeout=5)
                except Exception:
                    pass
                optimizarr_logger.app_logger.warning(f"⚠ psutil kill failed, used terminate(): {e}")

        self._cleanup_partial_output()

        if mark_cancelled:
            db.update_queue_item(
                self.queue_item_id,
                status='cancelled',
                current_fps=0,
                eta_seconds=0,
                phase=None,
                phase_progress=0.0,
                phase_eta_seconds=0,
                error_message='Manually stopped'
            )
            from app.devlog import devlog
            devlog('enc_cancel', id=self.queue_item_id)
            optimizarr_logger.app_logger.info("⏹ Encoding cancelled")
        else:
            optimizarr_logger.app_logger.info("⏹ Encoding interrupted (will resume on next start)")


# EncoderPool lives in app.encoder_pool (imported last: it needs EncodingJob)
from app.encoder_pool import EncoderPool  # noqa: E402

# Global encoder pool instance
encoder_pool = EncoderPool(max_concurrent=1)
