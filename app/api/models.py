"""
Pydantic models for API request/response validation.
"""
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from datetime import datetime


# ============================================================
# LIBRARY TYPE DEFINITIONS
# ============================================================

LIBRARY_TYPES = {
    "movie": {
        "name": "Movies",
        "description": "Feature films, documentaries",
        "icon": "🎬",
        "recommended": {
            "codec": "av1", "encoder": "svt_av1_10bit", "quality": 28,
            "preset": "6", "container": "mkv", "audio_codec": "opus"
        }
    },
    "tv_show": {
        "name": "TV Shows",
        "description": "Series, sitcoms, episodic content",
        "icon": "📺",
        "recommended": {
            "codec": "av1", "encoder": "svt_av1_10bit", "quality": 32,
            "preset": "10", "container": "mkv", "audio_codec": "aac"
        }
    },
    "anime": {
        "name": "Anime",
        "description": "Japanese animation",
        "icon": "🎌",
        "recommended": {
            "codec": "av1", "encoder": "svt_av1_10bit", "quality": 26,
            "preset": "6", "container": "mkv", "audio_codec": "opus"
        }
    },
    "home_video": {
        "name": "Home Videos",
        "description": "Personal recordings, family videos",
        "icon": "🎥",
        "recommended": {
            "codec": "h265", "encoder": "x265_10bit", "quality": 20,
            "preset": "medium", "container": "mp4", "audio_codec": "aac"
        }
    },
    "4k_content": {
        "name": "4K/UHD Content",
        "description": "Ultra HD, 4K movies/shows",
        "icon": "🖥️",
        "recommended": {
            "codec": "av1", "encoder": "svt_av1_10bit", "quality": 32,
            "preset": "8", "container": "mkv", "audio_codec": "opus"
        }
    },
    "web_content": {
        "name": "Web/YouTube Downloads",
        "description": "Downloaded web videos, streams",
        "icon": "🌐",
        "recommended": {
            "codec": "av1", "encoder": "svt_av1_10bit", "quality": 35,
            "preset": "12", "container": "mp4", "audio_codec": "aac"
        }
    },
    "archive": {
        "name": "Archive / Preservation",
        "description": "Long-term storage, near-lossless",
        "icon": "📦",
        "recommended": {
            "codec": "h265", "encoder": "x265_10bit", "quality": 18,
            "preset": "slow", "container": "mkv", "audio_codec": "passthrough"
        }
    },
    "music_video": {
        "name": "Music Videos",
        "description": "Music content, concerts",
        "icon": "🎵",
        "recommended": {
            "codec": "av1", "encoder": "svt_av1_10bit", "quality": 26,
            "preset": "6", "container": "mkv", "audio_codec": "opus"
        }
    },
    "custom": {
        "name": "Custom",
        "description": "Manual configuration",
        "icon": "⚙️",
        "recommended": None
    }
}


# ============================================================
# PROFILE MODELS
# ============================================================

class ProfileCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    resolution: Optional[str] = None
    framerate: Optional[int] = None
    codec: str = Field(..., pattern="^(av1|h265|h264|vp9)$")
    encoder: str
    quality: int = Field(..., ge=0, le=51)
    audio_codec: str = Field(..., pattern="^(aac|opus|ac3|flac|passthrough)$")
    container: str = Field(default="mkv", pattern="^(mkv|mp4|webm)$")
    audio_handling: str = Field(default="preserve_all", pattern="^(preserve_all|keep_primary|stereo_mixdown|hd_plus_aac|high_quality)$")
    subtitle_handling: str = Field(default="none", pattern="^(preserve_all|keep_english|burn_in|foreign_scan|none)$")
    enable_filters: bool = False   # deinterlace + auto-crop
    denoise: bool = False          # NLMeans light; ~2.7x slower encodes
    chapter_markers: bool = True
    hw_accel_enabled: bool = False
    preset: Optional[str] = None
    two_pass: bool = False  # no effect: HandBrake multi-pass needs a bitrate target
    custom_args: Optional[str] = None
    is_default: bool = False
    # Film-grain mode: 0 = off. SVT-AV1 synthesises grain at this strength
    # (1-50) instead of spending bits on it; x265 switches to --tune grain.
    film_grain: int = Field(default=0, ge=0, le=50)
    # Target quality: 0 = off (fixed `quality`); otherwise the VMAF score to
    # aim for — the quality value is searched per file (see target_quality).
    target_vmaf: float = Field(default=0, ge=0, le=99.5)
    # Video bitrate ceiling in kbps: 0 = none. Sources above it don't meet
    # the profile, and the encoder caps its output to it.
    max_bitrate_kbps: int = Field(default=0, ge=0, le=500000)
    # AI upscale settings
    upscale_enabled: bool = False
    upscale_trigger_below: int = 720
    upscale_target_height: int = 1080
    upscale_model: str = "realesrgan-x4plus"
    upscale_factor: int = 2
    upscale_key: str = "realesrgan"
    # 3D / stereo conversion settings
    stereo_enabled: bool = False
    stereo_mode: str = Field(default="2d_to_3d", pattern="^(2d_to_3d|3d_to_2d)$")
    stereo_format: str = Field(default="half_sbs", pattern="^(half_sbs|sbs|half_tb|tb|vr180|anaglyph)$")
    stereo_divergence: float = Field(default=2.0, ge=0.0, le=5.0)
    stereo_convergence: float = Field(default=0.5, ge=0.0, le=1.0)
    stereo_depth_model: str = "Any_V2_S"


class ProfileResponse(BaseModel):
    id: int
    name: str
    resolution: Optional[str]
    framerate: Optional[int]
    codec: str
    encoder: str
    quality: int
    audio_codec: str
    container: Optional[str] = "mkv"
    audio_handling: Optional[str] = "preserve_all"
    subtitle_handling: Optional[str] = "none"
    enable_filters: Optional[bool] = False
    denoise: Optional[bool] = False
    chapter_markers: Optional[bool] = True
    hw_accel_enabled: Optional[bool] = False
    preset: Optional[str]
    two_pass: bool
    custom_args: Optional[str]
    is_default: bool
    film_grain: Optional[int] = 0
    target_vmaf: Optional[float] = 0
    max_bitrate_kbps: Optional[int] = 0
    created_at: Optional[str]
    # AI upscale settings
    upscale_enabled: Optional[bool] = False
    upscale_trigger_below: Optional[int] = 720
    upscale_target_height: Optional[int] = 1080
    upscale_model: Optional[str] = "realesrgan-x4plus"
    upscale_factor: Optional[int] = 2
    upscale_key: Optional[str] = "realesrgan"
    # 3D / stereo conversion settings
    stereo_enabled: Optional[bool] = False
    stereo_mode: Optional[str] = "2d_to_3d"
    stereo_format: Optional[str] = "half_sbs"
    stereo_divergence: Optional[float] = 2.0
    stereo_convergence: Optional[float] = 0.5
    stereo_depth_model: Optional[str] = "Any_V2_S"


# ============================================================
# SCAN ROOT MODELS
# ============================================================

class ScanRootCreate(BaseModel):
    path: str = Field(..., min_length=1)
    profile_id: int = Field(..., gt=0)
    library_type: str = Field(default="custom")
    enabled: bool = True
    recursive: bool = True
    show_in_stats: bool = True
    # AI upscale settings
    upscale_enabled: bool = False
    upscale_trigger_below: int = 720
    upscale_target_height: int = 1080
    upscale_model: str = "realesrgan-x4plus"
    upscale_factor: int = 2
    upscale_key: str = "realesrgan"
    # 3D / stereo conversion settings
    stereo_enabled: bool = False
    stereo_mode: str = Field(default="2d_to_3d", pattern="^(2d_to_3d|3d_to_2d)$")
    stereo_format: str = Field(default="half_sbs", pattern="^(half_sbs|sbs|half_tb|tb|vr180|anaglyph)$")
    stereo_divergence: float = Field(default=2.0, ge=0.0, le=5.0)
    stereo_convergence: float = Field(default=0.5, ge=0.0, le=1.0)
    stereo_depth_model: str = "Any_V2_S"
    # Move loose videos and their companion files (funscripts, subtitles,
    # art) into a folder named after the video — see app/organizer.py.
    organize_companions: bool = False
    optimize_photos: bool = False


class ScanRootResponse(BaseModel):
    id: int
    path: str
    profile_id: int
    library_type: Optional[str] = "custom"
    enabled: bool
    recursive: bool
    show_in_stats: Optional[bool] = True
    # AI upscale settings
    upscale_enabled: Optional[bool] = False
    upscale_trigger_below: Optional[int] = 720
    upscale_target_height: Optional[int] = 1080
    upscale_model: Optional[str] = "realesrgan-x4plus"
    upscale_factor: Optional[int] = 2
    upscale_key: Optional[str] = "realesrgan"
    # 3D / stereo conversion settings
    stereo_enabled: Optional[bool] = False
    stereo_mode: Optional[str] = "2d_to_3d"
    stereo_format: Optional[str] = "half_sbs"
    stereo_divergence: Optional[float] = 2.0
    stereo_convergence: Optional[float] = 0.5
    stereo_depth_model: Optional[str] = "Any_V2_S"
    organize_companions: Optional[bool] = False
    optimize_photos: Optional[bool] = False
    # Set when Sonarr/Radarr manage this library (organizer stays off)
    external_connection_id: Optional[int] = None
    # Folder-watch state (eye toggle)
    watch_enabled: Optional[bool] = False
    watch_id: Optional[int] = None
    # Whether the folder currently exists on disk (False = moved/unplugged)
    path_exists: Optional[bool] = True


# ============================================================
# QUEUE MODELS
# ============================================================

class QueueItemResponse(BaseModel):
    id: int
    file_path: str
    root_id: Optional[int]
    profile_id: Optional[int]
    status: str
    priority: int
    current_specs: Optional[Dict[str, Any]]
    target_specs: Optional[Dict[str, Any]]
    file_size_bytes: int
    estimated_savings_bytes: int
    progress: float
    current_cpu_percent: float
    current_memory_mb: float
    permission_status: Optional[str]
    permission_message: Optional[str]
    paused_reason: Optional[str]
    error_message: Optional[str]
    started_at: Optional[str]
    completed_at: Optional[str]
    created_at: Optional[str]
    upscale_plan: Optional[str] = None
    stereo_plan: Optional[str] = None
    notice: Optional[str] = None


class QueueUpdateRequest(BaseModel):
    # Priority is a rank (1 = first) with no upper bound — queues can hold
    # thousands of items, so the old le=100 cap would reject valid ranks
    priority: Optional[int] = Field(None, ge=1)
    status: Optional[str] = None
    profile_id: Optional[int] = Field(None, gt=0)


# ============================================================
# AUTHENTICATION MODELS
# ============================================================

class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: Dict[str, Any]


class UserResponse(BaseModel):
    id: int
    username: str
    email: Optional[str]
    is_admin: bool
    created_at: Optional[str]
    last_login: Optional[str]


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1)
    new_password: str = Field(..., min_length=8)


# ============================================================
# STATISTICS MODELS
# ============================================================

class StatsResponse(BaseModel):
    total_files_processed: int
    total_space_saved_bytes: int
    total_space_saved_gb: float
    queue_pending: int
    queue_processing: int
    queue_completed: int
    queue_failed: int


# ============================================================
# GENERIC RESPONSE MODELS
# ============================================================

class MessageResponse(BaseModel):
    message: str
    success: bool = True


class ErrorResponse(BaseModel):
    detail: str
    success: bool = False


# ============================================================
# AUDIO HANDLING STRATEGIES
# ============================================================

AUDIO_STRATEGIES = {
    "preserve_all": {
        "name": "Preserve All Tracks",
        "description": "Keep every audio track from the source",
        "icon": "🔊",
        "best_for": "Movies, Archive"
    },
    "keep_primary": {
        "name": "Keep Primary Only",
        "description": "Keep only the first/default audio track",
        "icon": "🔈",
        "best_for": "TV Shows, Web Content"
    },
    "stereo_mixdown": {
        "name": "Convert to Stereo",
        "description": "Downmix all audio to stereo AAC",
        "icon": "🎧",
        "best_for": "Mobile, Web Content"
    },
    "hd_plus_aac": {
        "name": "HD Audio + AAC Fallback",
        "description": "Keep original HD audio + add AAC stereo track",
        "icon": "🎭",
        "best_for": "Home Theater, Movies"
    },
    "high_quality": {
        "name": "High Quality Audio",
        "description": "Single high-bitrate AAC track at 256kbps",
        "icon": "🎵",
        "best_for": "Music Videos"
    }
}


# ============================================================
# SUBTITLE HANDLING STRATEGIES
# ============================================================

SUBTITLE_STRATEGIES = {
    "preserve_all": {
        "name": "Preserve All Subtitles",
        "description": "Keep every subtitle track from the source",
        "icon": "💬",
        "best_for": "Movies, Archive"
    },
    "keep_english": {
        "name": "English Only",
        "description": "Keep only English subtitle tracks",
        "icon": "🇺🇸",
        "best_for": "Personal Libraries"
    },
    "burn_in": {
        "name": "Burn-in First Track",
        "description": "Burn first subtitle permanently into video",
        "icon": "🔥",
        "best_for": "Anime (hardcoded subs)"
    },
    "foreign_scan": {
        "name": "Foreign Audio Scan",
        "description": "Auto-detect and subtitle only foreign language parts",
        "icon": "🌍",
        "best_for": "Movies with mixed languages"
    },
    "none": {
        "name": "Remove All",
        "description": "Strip all subtitle tracks",
        "icon": "❌",
        "best_for": "Space savings, Web Content"
    }
}


# ============================================================
# VIDEO FILTER DEFINITIONS
# ============================================================

VIDEO_FILTERS = {
    "deinterlace": {
        "name": "Deinterlace",
        "description": "Remove interlacing from old video (DVD, TV recordings)",
        "icon": "📡",
        "auto_detect": True
    },
    "denoise": {
        "name": "Denoise",
        "description": "Reduce noise from low-light or compressed sources",
        "icon": "✨",
        "auto_detect": True
    },
    "deblock": {
        "name": "Deblock",
        "description": "Remove compression artifacts from MPEG2/MPEG4",
        "icon": "🧱",
        "auto_detect": True
    },
    "auto_crop": {
        "name": "Auto Crop",
        "description": "Remove black bars automatically",
        "icon": "✂️",
        "auto_detect": True
    }
}
