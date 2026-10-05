"""Environment-driven configuration.

Every knob here can be set as a Railway "Variable" without touching code.
"""

from __future__ import annotations

import os
from pathlib import Path


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "y", "on"}


def _list(name: str, default: list[str]) -> list[str]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return list(default)
    return [item.strip() for item in raw.split(",") if item.strip()]


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------
HOST: str = os.environ.get("HOST", "0.0.0.0")
PORT: int = _int("PORT", 8080)
APP_NAME: str = os.environ.get("APP_NAME", "YouTube Downloader")
VERSION: str = os.environ.get("APP_VERSION", "1.0.0")
DEBUG: bool = _bool("DEBUG", False)

# ---------------------------------------------------------------------------
# Storage  (Railway Free/Trial ephemeral storage = 1 GB total)
# ---------------------------------------------------------------------------
WORK_DIR: Path = Path(os.environ.get("WORK_DIR", "/tmp/ytdl")).resolve()

# Hard cap for a single produced file.
MAX_FILE_MB: int = _int("MAX_FILE_MB", 300)
MAX_FILE_BYTES: int = MAX_FILE_MB * 1024 * 1024

# Reject videos longer than this (seconds). 0 = unlimited.
MAX_DURATION_SEC: int = _int("MAX_DURATION_SEC", 0)

# How long a finished file waits for download before it is deleted.
FILE_TTL_SEC: int = _int("FILE_TTL_SEC", 600)
# How long job metadata is kept after the file is gone.
JOB_TTL_SEC: int = _int("JOB_TTL_SEC", 3600)
CLEANUP_INTERVAL_SEC: int = _int("CLEANUP_INTERVAL_SEC", 30)

# Delete the file as soon as it has been fully streamed to the client.
DELETE_AFTER_DOWNLOAD: bool = _bool("DELETE_AFTER_DOWNLOAD", True)

# ---------------------------------------------------------------------------
# Concurrency  (Free plan = 0.5 GB RAM / 1 vCPU -> keep this small)
# ---------------------------------------------------------------------------
MAX_CONCURRENT_DOWNLOADS: int = _int("MAX_CONCURRENT_DOWNLOADS", 1)
MAX_QUEUED_JOBS: int = _int("MAX_QUEUED_JOBS", 10)
CONCURRENT_FRAGMENTS: int = _int("CONCURRENT_FRAGMENTS", 4)
DOWNLOAD_TIMEOUT_SEC: int = _int("DOWNLOAD_TIMEOUT_SEC", 900)

# ---------------------------------------------------------------------------
# Abuse protection
# ---------------------------------------------------------------------------
# If set, every request must present this token (?token=..., Bearer header or
# the `ytdl_token` cookie). Strongly recommended on a public domain: network
# egress costs $0.05/GB on Railway.
ACCESS_TOKEN: str = os.environ.get("ACCESS_TOKEN", "").strip()

RATE_LIMIT_PER_HOUR: int = _int("RATE_LIMIT_PER_HOUR", 20)
TRUST_PROXY_HEADERS: bool = _bool("TRUST_PROXY_HEADERS", True)

# ---------------------------------------------------------------------------
# URL policy (SSRF protection)
# ---------------------------------------------------------------------------
ALLOW_ANY_SITE: bool = _bool("ALLOW_ANY_SITE", False)
ALLOWED_DOMAINS: list[str] = _list(
    "ALLOWED_DOMAINS",
    ["youtube.com", "youtu.be", "youtube-nocookie.com", "m.youtube.com"],
)

# ---------------------------------------------------------------------------
# yt-dlp tuning
# ---------------------------------------------------------------------------
# Raw cookies.txt content (Netscape format) for age-restricted / member videos.
# On Railway: create a variable named YOUTUBE_COOKIES and paste the file body.
YOUTUBE_COOKIES: str = os.environ.get("YOUTUBE_COOKIES", "")
# Or a path to a cookies.txt (useful with a Volume / local dev).
COOKIES_FILE: str = os.environ.get("COOKIES_FILE", "").strip()

# Optional HTTP/SOCKS proxy for yt-dlp, e.g. http://user:pass@host:port
PROXY_URL: str = os.environ.get("PROXY_URL", "").strip()

# Only needed if ffmpeg is not on PATH.
FFMPEG_PATH: str = os.environ.get("FFMPEG_PATH", "").strip()

# Forward yt-dlp's own warnings/errors into the app log (Railway -> Deployments
# -> View Logs). Turn off only if the logs get too noisy.
YTDLP_LOGS: bool = _bool("YTDLP_LOGS", True)

# e.g. "youtube:player_client=web_embedded,android"  (entries separated by "|")
EXTRACTOR_ARGS: str = os.environ.get("YTDLP_EXTRACTOR_ARGS", "").strip()

# Fallback when the bundled EJS scripts are too old for YouTube's challenge:
# set to "github" or "npm" so yt-dlp fetches fresh solvers at runtime.
REMOTE_COMPONENTS: str = os.environ.get("REMOTE_COMPONENTS", "").strip()

USER_AGENT: str = os.environ.get("USER_AGENT", "").strip()

MAX_HEIGHT_DEFAULT: int = _int("MAX_HEIGHT_DEFAULT", 1080)
ALLOWED_HEIGHTS: list[int] = [2160, 1440, 1080, 720, 480, 360]
AUDIO_BITRATES: list[str] = ["128", "192", "256", "320"]

# Kinds the UI may request.
KINDS: dict[str, dict[str, str]] = {
    "mp4": {"label": "動画 (MP4)", "ext": "mp4"},
    "mp3": {"label": "音声 (MP3)", "ext": "mp3"},
    "m4a": {"label": "音声 (M4A / 無変換)", "ext": "m4a"},
}


def public_config() -> dict:
    """Subset handed to the browser by GET /api/config."""
    return {
        "app_name": APP_NAME,
        "version": VERSION,
        "max_file_mb": MAX_FILE_MB,
        "max_duration_sec": MAX_DURATION_SEC,
        "kinds": [
            {"id": k, "label": v["label"], "ext": v["ext"]} for k, v in KINDS.items()
        ],
        "heights": ALLOWED_HEIGHTS,
        "default_height": MAX_HEIGHT_DEFAULT,
        "audio_bitrates": AUDIO_BITRATES,
        "allow_any_site": ALLOW_ANY_SITE,
        "allowed_domains": [] if ALLOW_ANY_SITE else ALLOWED_DOMAINS,
        "require_auth": bool(ACCESS_TOKEN),
        "file_ttl_sec": FILE_TTL_SEC,
    }


def describe() -> str:
    return (
        f"work_dir={WORK_DIR} max_file={MAX_FILE_MB}MB "
        f"concurrency={MAX_CONCURRENT_DOWNLOADS} queued<={MAX_QUEUED_JOBS} "
        f"rate={RATE_LIMIT_PER_HOUR}/h auth={'on' if ACCESS_TOKEN else 'off'} "
        f"any_site={ALLOW_ANY_SITE} proxy={'on' if PROXY_URL else 'off'} "
        f"cookies={'on' if (YOUTUBE_COOKIES or COOKIES_FILE) else 'off'}"
    )
