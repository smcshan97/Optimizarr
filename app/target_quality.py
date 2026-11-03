"""
Target-quality encoding: pick the encoder quality per file from a VMAF goal.

The ab-av1 approach: cut a few short samples from the source (stream copy,
so they start on keyframes and serve as an exact VMAF reference), encode
them at a candidate quality with the profile's real settings, score them
with VMAF against the samples, and binary-search the quality value. The
result is the most compression that still meets the target score — so a
clean Blu-ray and a noisy TV rip each get the setting they need instead of
one fixed CRF for everything.

The same samples also predict the output size, so a file that already meets
its profile and wouldn't shrink enough is skipped before the full encode. A
file that must be converted (it doesn't meet its profile) gets the same
target as every other file even if that makes it bigger: the goal is a
library at one codec and one quality level, not the smallest file. (Squeezing
conversions to "don't grow" gave lean 1.8 Mbps H.264 sources — the median
queued file here — visibly worse quality than the rest of the library.)

XPSNR is scored in the same pass and logged/stored next to VMAF: VMAF can be
inflated by sharpening, XPSNR (ISO/IEC 23002-7) is a plain perceptually
weighted PSNR, so a big disagreement between them is worth a look.
"""
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from app.logger import optimizarr_logger

SAMPLE_COUNT = 3
SAMPLE_SECONDS = 10
MIN_DURATION = 60           # shorter files just use the profile quality
MAX_ITERATIONS = 6

# HandBrake --quality ranges searched per encoder family (higher = smaller,
# lower quality for all of these). VideoToolbox runs the other way and is
# not supported.
_RANGES = (
    ("svt_av1", (15, 55)),
    ("x265", (14, 34)),
    ("x264", (14, 34)),
    ("nvenc", (15, 40)),
    ("qsv", (15, 40)),
    ("vce", (15, 40)),
)

_CREATION = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def quality_range(hb_encoder: str) -> Optional[Tuple[int, int]]:
    for prefix, rng in _RANGES:
        if hb_encoder.startswith(prefix):
            return rng
    return None


def sample_starts(duration: float, count: int = SAMPLE_COUNT,
                  length: int = SAMPLE_SECONDS) -> List[float]:
    """Evenly spread sample start times, avoiding the very start and end."""
    usable = max(0.0, duration - length)
    return [round(usable * (i + 1) / (count + 1), 2) for i in range(count)]


def cut_samples(source: str, work: Path, duration: float,
                register: Callable) -> List[Path]:
    """Stream-copy video-only samples (keyframe-aligned) from the source."""
    paths = []
    for i, start in enumerate(sample_starts(duration)):
        out = work / f"sample_{i}.mkv"
        cmd = ["ffmpeg", "-v", "error", "-y", "-ss", str(start), "-i", source,
               "-t", str(SAMPLE_SECONDS), "-map", "0:V:0", "-c", "copy", str(out)]
        if _run(cmd, register, timeout=300) == 0 and out.exists() and out.stat().st_size:
            paths.append(out)
    return paths


def vmaf_score(distorted: Path, reference: Path, width: int, height: int,
               register: Callable) -> Optional[float]:
    """Mean VMAF only (see quality_scores)."""
    return quality_scores(distorted, reference, width, height, register)[0]


def quality_scores(distorted: Path, reference: Path, width: int, height: int,
                   register: Callable) -> Tuple[Optional[float], Optional[float]]:
    """(mean VMAF, XPSNR luma dB) of ``distorted`` against ``reference`` in
    one decode (scaled to the reference size; both compared as 10-bit so bit
    depth doesn't skew it).

    XPSNR alone is scored at 8-bit: FFmpeg's 10-bit xpsnr (N-121464 build)
    returns 2-5 dB on some content — portrait phone clips here — where 8-bit
    gives 29-37 and PSNR ~41; on normal content the two agree within 0.6 dB.

    Frames are paired by ORDER, not timestamp: libvmaf syncs on pts, and
    HandBrake re-times irregular source timestamps slightly, which paired
    neighbouring frames and dragged scores down (88.6 vs 92.7 measured).
    """
    threads = max(1, (os.cpu_count() or 4) // 2)
    graph = (f"[0:v]scale={width}:{height}:flags=bicubic,format=yuv420p10le,"
             f"setpts=N/(25*TB),split[d][d2];"
             f"[1:v]format=yuv420p10le,setpts=N/(25*TB),split[r][r2];"
             f"[d2]format=yuv420p[d8];[r2]format=yuv420p[r8];"
             f"[d][r]libvmaf=n_threads={threads};[d8][r8]xpsnr")
    proc = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-i", str(distorted), "-i", str(reference),
         "-lavfi", graph, "-f", "null", "-"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", creationflags=_CREATION)
    register(proc)
    try:
        _, err = proc.communicate(timeout=1800)
    finally:
        register(None)
    m = re.search(r"VMAF score:\s*([\d.]+)", err or "")
    x = re.search(r"XPSNR\s+y:\s*([\d.]+)", err or "")
    return (float(m.group(1)) if m else None, float(x.group(1)) if x else None)


def _run(cmd: list, register: Callable, timeout: int) -> int:
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, creationflags=_CREATION)
    register(proc)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        return -1
    finally:
        register(None)


# VMAF lost per quality step, assumed until a file has two measured points.
# Measured searches here fall 0.15-0.4 per step; the middle keeps the first
# jump from overshooting badly either way.
DEFAULT_VMAF_SLOPE = 0.25
MAX_FIRST_STEP = 12

# Below the target, a step that buys less than this many VMAF points per
# doubling of the output — and under one point in all — is the source's own
# ceiling: lean H.264 makes VMAF demand its blocking and noise back, so better
# quality only buys file size. Measured on this library's searches (629 pairs
# of failing points near the target): median ~3 points per doubling, the
# bottom 13% under 1.5; the "grew 3x" conversions sat at 1.1-1.6.
PLATEAU_VMAF_PER_DOUBLING = 1.5
PLATEAU_MAX_GAIN = 1.0

# ln(size) lost per quality step, assumed until the size search has two
# points (measured here: quartiles 0.062 / 0.069 / 0.077).
DEFAULT_SIZE_SLOPE = 0.07
SIZE_CAP_ITERATIONS = 3


def _plateau(older: Tuple, newer: Tuple) -> bool:
    """Whether going from ``older`` to the bigger ``newer`` (both short of the
    target) bought too little VMAF for its size."""
    gain = newer[0] - older[0]
    if older[1] <= 0 or newer[1] <= older[1]:
        return False
    return gain < PLATEAU_MAX_GAIN and gain / math.log2(newer[1] / older[1]) < PLATEAU_VMAF_PER_DOUBLING


def _cap_size(evaluate: Callable, seen: Dict, chosen: int, hi: int,
              max_ratio: float) -> int:
    """Best quality (smallest q above ``chosen``) whose predicted size stays
    within ``max_ratio``. ln(size) is close to linear in q, so each guess is
    interpolated between the nearest over- and under-cap points. Falls back
    to the smallest output seen when none fits within the budget."""
    for _ in range(SIZE_CAP_ITERATIONS + 1):
        over = max(q for q in seen if seen[q][1] > max_ratio)
        under = [q for q in seen if q > over and seen[q][1] <= max_ratio]
        if under and min(under) - over <= 1:
            return min(under)
        if over >= hi:
            break
        r_over = math.log(seen[over][1])
        if under:
            u = min(under)
            slope = (r_over - math.log(seen[u][1])) / (u - over)
        else:
            u, slope = hi + 1, DEFAULT_SIZE_SLOPE
        guess = over + math.ceil((r_over - math.log(max_ratio)) / max(slope, 1e-6))
        guess = max(over + 1, min(u - 1, hi, guess))
        if guess in seen or _ == SIZE_CAP_ITERATIONS:
            break
        res = evaluate(guess)
        if res is None:
            break
        seen[guess] = res
    fits = [q for q in seen if q > chosen and seen[q][1] <= max_ratio]
    return min(fits) if fits else max(seen)


def _next_guess(seen: Dict, best_ok: Optional[int], worst_fail: Optional[int],
                lo: int, hi: int, target: float) -> int:
    """Next quality to try: where the VMAF curve is predicted to cross the
    target, rounded to the passing side and kept strictly inside the
    unexplored bracket. Two measured points give the line through them (the
    bracket ends when there is one); a single point uses DEFAULT_VMAF_SLOPE.
    """
    a = best_ok + 1 if best_ok is not None else lo
    b = worst_fail - 1 if worst_fail is not None else hi
    if best_ok is not None and worst_fail is not None:
        pts = [best_ok, worst_fail]
    else:
        pts = sorted(seen, key=lambda k: abs(seen[k][0] - target))[:2]
    guess = None
    if len(pts) == 2 and pts[0] != pts[1]:
        (q1, v1), (q2, v2) = ((q, seen[q][0]) for q in pts)
        slope = (v2 - v1) / (q2 - q1)
        if slope < 0:
            guess = math.floor(q1 + (target - v1) / slope)
    if guess is None:
        # Step from the bracket end still open: up from the best pass, or
        # down from the first fail when nothing passes yet.
        q0 = best_ok if best_ok is not None else (worst_fail if worst_fail is not None else pts[0])
        step = (seen[q0][0] - target) / DEFAULT_VMAF_SLOPE
        step = max(-MAX_FIRST_STEP, min(MAX_FIRST_STEP, step))
        guess = math.floor(q0 + step)
    return max(a, min(b, guess))


def search(evaluate: Callable[[int], Optional[Tuple]],
           lo: int, hi: int, start: int, target: float,
           max_iter: int = MAX_ITERATIONS,
           convert: bool = False,
           max_ratio: Optional[float] = None) -> Dict:
    """Largest quality value whose VMAF >= ``target``.

    ``evaluate(q)`` returns (vmaf, size_ratio[, xpsnr]) or None on failure.
    VMAF falls as q rises, so each next value is interpolated toward where
    the measured curve crosses the target (secant steps, kept inside the
    bracket of known pass/fail values), started at ``start`` and bounded to
    ``max_iter`` evaluations. A good ``start`` — where similar files ended —
    usually settles it in two: the answer and its failing neighbour.

    ``convert``: the file is converted whatever its size (it doesn't meet
    its profile), so the search never gives up early just because the
    output is already bigger than the source.

    Short of the target, a step that buys little VMAF for a lot of size
    (_plateau) ends the search at the cheaper point: ``plateau`` in the
    result. ``max_ratio``: the chosen point's predicted size must stay within
    this multiple of the source, so the quality backs off until it does
    (``size_capped``) instead of running a full encode that would be thrown
    away.
    """
    seen: Dict[int, Tuple[float, float]] = {}
    start = max(lo, min(hi, start))
    best_ok: Optional[int] = None      # largest q meeting the target
    worst_fail: Optional[int] = None   # smallest q missing it
    plateau_at: Optional[int] = None
    q = start
    for _ in range(max_iter):
        if q in seen:
            break
        res = evaluate(q)
        if res is None:
            break
        seen[q] = res
        if res[0] >= target:
            best_ok = q if best_ok is None else max(best_ok, q)
        else:
            if (best_ok is None and worst_fail is not None and q < worst_fail
                    and _plateau(seen[worst_fail], res)):
                plateau_at = worst_fail
                break
            worst_fail = q if worst_fail is None else min(worst_fail, q)
        low = best_ok if best_ok is not None else lo - 1
        high = worst_fail if worst_fail is not None else hi + 1
        if high - low <= 1:
            break
        if best_ok is None and q == lo:
            break                       # even the best quality misses: give up
        if best_ok is None and res[1] >= 1.0 and not convert:
            # Still short of the target while already no smaller than the
            # source: better quality only grows it further, so the file will
            # be skipped anyway — stop spending encodes on it.
            break
        if worst_fail is None and q == hi:
            break                       # even the smallest passes
        q = _next_guess(seen, best_ok, worst_fail, lo, hi, target)
    if plateau_at is not None:
        chosen = plateau_at
    elif best_ok is None:
        chosen = min(seen) if seen else start          # closest we could get
    else:
        chosen = best_ok
    size_capped = False
    if max_ratio and chosen in seen and seen[chosen][1] > max_ratio:
        chosen = _cap_size(evaluate, seen, chosen, hi, max_ratio)
        size_capped = True
    res = seen.get(chosen, (None, None))
    return {"quality": chosen, "vmaf": res[0], "size_ratio": res[1],
            "xpsnr": res[2] if len(res) > 2 else None,
            "met_target": res[0] is not None and res[0] >= target,
            "plateau": plateau_at is not None, "size_capped": size_capped,
            "evaluations": seen}


def find_quality(*, source: str, duration: float, width: int, height: int,
                 hb_encoder: str, start_quality: int, target: float,
                 encode_sample: Callable[[Path, int, Path], bool],
                 register: Callable,
                 progress: Callable[[float], None],
                 convert: bool = False,
                 max_ratio: Optional[float] = None) -> Optional[Dict]:
    """Run the whole search for one file. None = not applicable / failed
    (the caller then encodes with the profile's own quality)."""
    rng = quality_range(hb_encoder)
    if rng is None or duration < MIN_DURATION or width <= 0 or height <= 0:
        return None
    work = Path(tempfile.mkdtemp(prefix="optimizarr_tq_"))
    try:
        samples = cut_samples(source, work, duration, register)
        if len(samples) < 2:
            optimizarr_logger.app_logger.warning("Target quality: couldn't cut samples")
            return None
        ref_bytes = sum(p.stat().st_size for p in samples)
        step = [0]

        def evaluate(q: int):
            scores, xps, out_bytes = [], [], 0
            for i, ref in enumerate(samples):
                out = work / f"enc_{q}_{i}.mkv"
                if not encode_sample(ref, q, out) or not out.exists():
                    return None
                out_bytes += out.stat().st_size
                score, xp = quality_scores(out, ref, width, height, register)
                if score is None:
                    return None
                scores.append(score)
                if xp is not None:
                    xps.append(xp)
            step[0] += 1
            progress(min(95.0, step[0] / (MAX_ITERATIONS * 2) * 100))
            vmaf = sum(scores) / len(scores)
            xpsnr = sum(xps) / len(xps) if xps else None
            optimizarr_logger.app_logger.info(
                "Target quality: q=%d -> VMAF %.2f (samples %s), XPSNR %s, size %.0f%% of source video",
                q, vmaf, ", ".join(f"{s:.1f}" for s in scores),
                f"{xpsnr:.2f} dB" if xpsnr is not None else "n/a", out_bytes / ref_bytes * 100)
            return vmaf, out_bytes / ref_bytes, xpsnr

        result = search(evaluate, rng[0], rng[1], start_quality, target,
                        convert=convert, max_ratio=max_ratio)
        if not result["evaluations"]:
            return None
        progress(100.0)
        return result
    finally:
        shutil.rmtree(work, ignore_errors=True)
