"""Photos: JPEG and PNG converted to lossless JPEG XL (ADR-0003).

A library with "Optimize photos" on gets its photos converted; see GLOSSARY
for what is a photo, what is artwork (never converted — players look for it
by name and format) and what is a Live Photo clip (never encoded).
"""
import glob
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional

from app.database import db

PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png"}

# Folder holding cjxl/djxl; empty = look on PATH, then in winget's folder.
TOOLS_SETTING = "photo_tools_path"

_CREATION = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Stills a Live Photo clip can sit beside. .jxl: the still after conversion.
# The clip itself is always a .MOV (iPhone); Movie.mkv beside Movie.jpg is a
# video and its poster, not a Live Photo.
LIVE_PHOTO_STILLS = {".heic", ".heif", ".jpg", ".jpeg", ".jxl"}
LIVE_PHOTO_CLIP_EXT = ".mov"

# Kodi / Plex / Jellyfin artwork found by name ("poster.jpg", "fanart1.jpg",
# "season01-poster.jpg"), whatever video sits beside it.
_ART_NAME = re.compile(
    r"^(poster|fanart|folder|cover|thumb|banner|landscape|clearlogo|clearart|"
    r"disc|discart|logo|backdrop|background|keyart|characterart)\d*$"
    r"|^season(\d+|-specials|-all)(-(poster|banner|fanart|landscape|thumb))?$",
    re.IGNORECASE)


def live_photo_clips(names: Iterable[str]) -> set:
    """Lower-cased names, among one folder's files, of the Live Photo clips:
    .MOV files with a still of the same name beside them."""
    names = list(names)
    stills = {Path(n).stem.lower() for n in names if Path(n).suffix.lower() in LIVE_PHOTO_STILLS}
    return {n.lower() for n in names
            if Path(n).suffix.lower() == LIVE_PHOTO_CLIP_EXT and Path(n).stem.lower() in stills}


def is_live_photo_clip(path: str) -> bool:
    """True when ``path`` is a .MOV with a photo of the same name beside it."""
    folder, name = os.path.split(path)
    if Path(name).suffix.lower() != LIVE_PHOTO_CLIP_EXT:
        return False
    try:
        names = os.listdir(folder or ".")
    except OSError:
        return False
    return name.lower() in live_photo_clips(names)


def _video_extensions() -> set:
    from app.scanner import MediaScanner
    return {e.lower() for e in MediaScanner.VIDEO_EXTENSIONS}


def _is_animated_png(path: str) -> bool:
    """APNG: an acTL chunk before the first IDAT. Unreadable counts as not."""
    try:
        with open(path, "rb") as f:
            if f.read(8) != b"\x89PNG\r\n\x1a\n":
                return False
            while True:
                head = f.read(8)
                if len(head) < 8:
                    return False
                length, kind = int.from_bytes(head[:4], "big"), head[4:]
                if kind == b"acTL":
                    return True
                if kind == b"IDAT":
                    return False
                f.seek(length + 4, os.SEEK_CUR)
    except OSError:
        return False


def _photos_in_folder(folder: str, names: Iterable[str], video_exts: set) -> List[str]:
    from app.organizer import _belongs_to
    names = list(names)
    clips = live_photo_clips(names)     # a Live Photo's still is a photo, not artwork
    video_stems = [Path(n).stem for n in names
                   if Path(n).suffix.lower() in video_exts and n.lower() not in clips]
    photos = []
    for n in names:
        p = Path(n)
        ext = p.suffix.lower()
        if ext not in PHOTO_EXTENSIONS:
            continue
        if _ART_NAME.match(p.stem) or any(_belongs_to(n, s) for s in video_stems):
            continue                                  # artwork
        full = os.path.join(folder, n)
        if ext == ".png" and _is_animated_png(full):
            continue
        photos.append(full)
    return photos


def find_photos(root: str, recursive: bool = True) -> List[str]:
    """Every photo under ``root`` (just its top folder when not recursive)."""
    video_exts = _video_extensions()
    found: List[str] = []
    if recursive:
        for dirpath, _, files in os.walk(root):
            found += _photos_in_folder(dirpath, files, video_exts)
    else:
        try:
            files = [e.name for e in os.scandir(root) if e.is_file()]
        except OSError:
            files = []
        found = _photos_in_folder(root, files, video_exts)
    return sorted(found)


# ---------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------

def _exe(name: str) -> str:
    return name + (".exe" if os.name == "nt" else "")


def find_jxl_tools() -> Optional[str]:
    """Folder holding cjxl and djxl: the photo_tools_path setting, else PATH,
    else where `winget install libjxl.libjxl` puts them. None = not installed."""
    candidates = []
    try:
        configured = (db.get_setting(TOOLS_SETTING, "") or "").strip()
        if configured:
            candidates.append(configured)
    except Exception:
        pass
    on_path = shutil.which("cjxl")
    if on_path:
        candidates.append(os.path.dirname(on_path))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates += glob.glob(os.path.join(
            local, "Microsoft", "WinGet", "Packages", "libjxl.libjxl*", "*", "bin"))
    for folder in candidates:
        if all(os.path.isfile(os.path.join(folder, _exe(t))) for t in ("cjxl", "djxl")):
            return folder
    return None


def _run(cmd: List[str], timeout: int = 600) -> Optional[str]:
    """None on success, else the tool's last words."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, creationflags=_CREATION)
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    if r.returncode == 0:
        return None
    lines = (r.stderr or r.stdout or "").strip().splitlines()
    return lines[-1] if lines else f"exit code {r.returncode}"


class JxlTools:
    """The real tools: cjxl/djxl for JPEG XL, ffmpeg/ffprobe to compare pixels."""

    def __init__(self, folder: str):
        self.cjxl = os.path.join(folder, _exe("cjxl"))
        self.djxl = os.path.join(folder, _exe("djxl"))

    def encode(self, src: str, dst: str) -> Optional[str]:
        # JPEG input is transcoded losslessly by default (bit-exact restore);
        # -d 0 makes every other input mathematically lossless.
        if Path(src).suffix.lower() in (".jpg", ".jpeg"):
            lossless = ["--lossless_jpeg=1"]
        else:
            lossless = ["-d", "0"]
        return _run([self.cjxl, src, dst, *lossless, "-e", "7", "--quiet"])

    def decode(self, src: str, dst: str) -> Optional[str]:
        return _run([self.djxl, src, dst, "--quiet"])

    def pixels(self, path: str) -> Optional[str]:
        """Hash of the decoded pixels at 16 bits per channel, so 8-bit and
        16-bit PNGs compare on the same footing."""
        try:
            r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-frames:v", "1",
                                "-pix_fmt", "rgba64le", "-f", "framemd5", "-"],
                               capture_output=True, text=True, timeout=300,
                               creationflags=_CREATION)
        except (OSError, subprocess.TimeoutExpired):
            return None
        lines = [ln for ln in r.stdout.splitlines() if ln and not ln.startswith("#")]
        return lines[-1].split(",")[-1].strip() if r.returncode == 0 and lines else None

    @staticmethod
    def readable(path: str) -> bool:
        """Whether ffprobe can read the image (used to tell a damaged photo
        from one JPEG XL just can't hold losslessly)."""
        try:
            r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                "-show_entries", "stream=width", "-of", "csv=p=0", path],
                               capture_output=True, text=True, timeout=60,
                               creationflags=_CREATION)
        except (OSError, subprocess.TimeoutExpired):
            return True          # can't tell, so don't call it damaged
        # A file with no image data still exits 0, reporting width 0.
        width = r.stdout.strip().splitlines()[0].strip() if r.stdout.strip() else ""
        return r.returncode == 0 and width.isdigit() and int(width) > 0


@dataclass
class PhotoOutcome:
    status: str                  # converted | kept_original | quarantined | missing
    message: str = ""
    new_path: Optional[str] = None
    original_size: int = 0
    new_size: int = 0


def _same_bytes(a: str, b: str) -> bool:
    if os.path.getsize(a) != os.path.getsize(b):
        return False
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            x, y = fa.read(1 << 20), fb.read(1 << 20)
            if x != y:
                return False
            if not x:
                return True


def _set_creation_time(path: str, created: float):
    """Windows only: photo apps sort by it as much as by modified time."""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.CreateFileW.restype = wintypes.HANDLE
        # FILE_WRITE_ATTRIBUTES, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS
        handle = k32.CreateFileW(path, 0x0100, 0, None, 3, 0x02000000, None)
        if not handle or handle == wintypes.HANDLE(-1).value:
            return
        try:
            ticks = int(created * 10_000_000) + 116444736000000000
            ft = wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
            k32.SetFileTime(handle, ctypes.byref(ft), None, None)
        finally:
            k32.CloseHandle(handle)
    except Exception:
        pass


def convert_photo(path: str, tools=None) -> PhotoOutcome:
    """Convert one photo to lossless JPEG XL beside it.

    The original is replaced only once it rebuilds from the new file: a
    JPEG byte for byte, a PNG pixel for pixel. Anything else leaves it
    exactly as it was and says why.
    """
    from app.winpath import fs_path
    src = Path(fs_path(path))
    if not src.exists():
        return PhotoOutcome("missing")
    if tools is None:
        folder = find_jxl_tools()
        if not folder:
            return PhotoOutcome("kept_original", "The JPEG XL tools (libjxl) are not installed")
        tools = JxlTools(folder)
    st = src.stat()
    final = src.with_suffix(".jxl")
    shown = Path(path).with_suffix(".jxl")
    if final.exists():
        return PhotoOutcome("kept_original", f"{shown.name} already exists, so the "
                            "original was kept and nothing was overwritten",
                            original_size=st.st_size)
    temp = src.with_name(f"{src.stem}_optimized.jxl")
    work = tempfile.mkdtemp(prefix="optimizarr_photo_")
    try:
        problem = tools.encode(str(src), str(temp))
        if problem or not temp.exists():
            if not tools.readable(str(src)):
                return PhotoOutcome("quarantined", "Couldn't read the photo: the file is "
                                    "damaged or incomplete", original_size=st.st_size)
            return PhotoOutcome("kept_original", "JPEG XL can't hold this photo losslessly: "
                                f"{problem or 'no output'}", original_size=st.st_size)
        is_jpeg = src.suffix.lower() in (".jpg", ".jpeg")
        restored = os.path.join(work, "restored" + (src.suffix.lower() if is_jpeg else ".png"))
        problem = tools.decode(str(temp), restored)
        if is_jpeg:
            same = not problem and os.path.exists(restored) and _same_bytes(str(src), restored)
        else:
            want = tools.pixels(str(src))
            same = (not problem and os.path.exists(restored) and want is not None
                    and want == tools.pixels(restored))
        if not same:
            return PhotoOutcome("kept_original", "The converted photo didn't match the "
                                "original, so the original was kept", original_size=st.st_size)
        new_size = temp.stat().st_size
        os.utime(temp, (st.st_atime, st.st_mtime))
        temp.rename(final)            # rename, not replace: never clobbers
        _set_creation_time(str(final), getattr(st, "st_birthtime", st.st_ctime))
        try:
            src.unlink()
        except OSError:
            pass                      # converted; only the old file lingers
        return PhotoOutcome("converted", new_path=str(shown),
                            original_size=st.st_size, new_size=new_size)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# Queue and worker
# ---------------------------------------------------------------------------

# Share of a photo lossless JPEG XL saves, measured on a real phone library
# (80 JPEGs: 22%, median 19%; 10 PNGs: 41%). Only feeds the queue estimate.
_EXPECTED_SAVINGS = {".jpg": 0.20, ".jpeg": 0.20, ".png": 0.40}

PHOTO_PROFILE_NAME = "Photos (lossless JPEG XL)"

# Seconds per photo for queue ETAs: convert + rebuild + compare took ~0.3 s
# per phone JPEG in testing; PNGs take longer.
PHOTO_SECONDS_ESTIMATE = 0.5


def queue_photos(scan_root: dict) -> int:
    """Queue the library's photos that aren't queued yet. Returns how many."""
    if not scan_root or not scan_root.get("enabled") or not scan_root.get("optimize_photos"):
        return 0
    if not os.path.isdir(scan_root["path"]):
        return 0
    queued = db.get_queue_file_paths()
    added = 0
    for path in find_photos(scan_root["path"], bool(scan_root.get("recursive", True))):
        if path in queued:
            continue
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        ext = Path(path).suffix.lower()
        item_id = db.add_to_queue(
            skip_if_queued=True, file_path=path, root_id=scan_root["id"],
            profile_id=scan_root.get("profile_id"), status="pending", media_kind="photo",
            current_specs={"codec": "png" if ext == ".png" else "jpeg"},
            target_specs={"codec": "jpegxl"}, file_size_bytes=size,
            estimated_savings_bytes=int(size * _EXPECTED_SAVINGS.get(ext, 0.2)))
        if item_id is not None:
            added += 1
    return added


class PhotoJob:
    """Runs one photo queue row. Same shape as EncodingJob for the pool."""

    def __init__(self, queue_item_id: int, profile: dict = None,
                 resource_limits: dict = None, tools=None):
        self.queue_item_id = queue_item_id
        self.profile = profile or {}
        self.tools = tools
        self._stopped = False

    def start(self, progress_callback=None):
        import time
        from app.logger import optimizarr_logger
        from app.timeutil import utc_now
        item = db.get_queue_item(self.queue_item_id)
        if not item or self._stopped:
            return False
        now = lambda: utc_now().strftime("%Y-%m-%d %H:%M:%S")  # noqa: E731
        db.update_queue_item(self.queue_item_id, status="processing", progress=0.0,
                             started_at=now(), error_message=None)
        t0 = time.monotonic()
        try:
            out = convert_photo(item["file_path"], tools=self.tools)
        except Exception as e:          # never wedge the queue loop on one photo
            out = PhotoOutcome("failed", f"Photo conversion crashed: {e}")
        seconds = int(round(time.monotonic() - t0))
        name = Path(item["file_path"]).name
        if out.status == "missing":
            db.delete_queue_item(self.queue_item_id)
            optimizarr_logger.app_logger.info("Photo no longer exists — removed from queue: %s", name)
            return False
        if out.status == "converted":
            db.update_queue_item(self.queue_item_id, status="completed", progress=100.0,
                                 file_path=out.new_path, file_size_bytes=out.original_size,
                                 completed_at=now(), retry_after=None)
            db.add_history(file_path=out.new_path, profile_name=PHOTO_PROFILE_NAME,
                           original_size_bytes=out.original_size, new_size_bytes=out.new_size,
                           savings_bytes=out.original_size - out.new_size,
                           encoding_time_seconds=seconds, codec="jpegxl", container="jxl")
            optimizarr_logger.app_logger.info(
                "Photo converted: %s (%.0f%% smaller)", name,
                100 * (1 - out.new_size / out.original_size) if out.original_size else 0)
            return True
        db.update_queue_item(self.queue_item_id, status=out.status, progress=0.0,
                             error_message=out.message, retry_after=None,
                             completed_at=now() if out.status == "kept_original" else None)
        optimizarr_logger.app_logger.info("Photo %s: %s — %s", out.status.replace("_", " "),
                                          name, out.message)
        return False

    def stop(self, mark_cancelled: bool = True):
        # A conversion takes about a second and is never left half-done
        # (the original is replaced only after it's verified), so a stop just
        # keeps a job that hasn't started from starting.
        self._stopped = True
