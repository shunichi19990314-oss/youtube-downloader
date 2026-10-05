"""Small dependency-free helpers (kept separate so they are unit-testable)."""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import quote

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def human_size(num: Optional[float]) -> str:
    if not num:
        return "0 B"
    value = float(num)
    step = 1024.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < step:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= step
    return f"{value:.1f} PB"


def parse_range(header: str, size: int) -> Optional[tuple[int, int]]:
    """Parse an HTTP Range header. Returns inclusive (start, end) or None.

    None means "cannot satisfy" (malformed, out of range, empty file) and the
    caller should answer 416.
    """
    if not header or size <= 0:
        return None
    match = _RANGE_RE.match(header.strip())
    if not match:
        return None
    start_s, end_s = match.group(1), match.group(2)
    if not start_s and not end_s:
        return None
    try:
        if not start_s:  # suffix range: last N bytes
            length = int(end_s)
            if length <= 0:
                return None
            return max(0, size - length), size - 1
        start = int(start_s)
        end = int(end_s) if end_s else size - 1
    except ValueError:
        return None
    if start >= size or start > end:
        return None
    return start, min(end, size - 1)


def content_disposition(filename: str) -> str:
    """RFC 6266 header value that survives non-ASCII (Japanese) titles."""
    filename = (filename or "download").replace("\r", "").replace("\n", "")
    ascii_name = filename.encode("ascii", "ignore").decode().strip()
    ascii_name = ascii_name.replace('"', "").replace("\\", "") or "download"
    return (
        f'attachment; filename="{ascii_name}"; '
        f"filename*=UTF-8''{quote(filename, safe='')}"
    )


def parse_extractor_args(raw: str) -> dict[str, dict[str, list[str]]]:
    """yt-dlp --extractor-args style string -> Python dict.

    "youtube:player_client=web,android|generic:impersonate=chrome"
    ->
    {"youtube": {"player_client": ["web", "android"]},
     "generic": {"impersonate": ["chrome"]}}
    """
    out: dict[str, dict[str, list[str]]] = {}
    for entry in (raw or "").split("|"):
        entry = entry.strip()
        if not entry or ":" not in entry:
            continue
        ie_key, _, rest = entry.partition(":")
        args: dict[str, list[str]] = {}
        for pair in rest.split(":"):
            if not pair.strip():
                continue
            key, _, value = pair.partition("=")
            values = [v.strip() for v in value.split(",") if v.strip()]
            if key.strip():
                args[key.strip()] = values
        if args:
            out[ie_key.strip()] = args
    return out
