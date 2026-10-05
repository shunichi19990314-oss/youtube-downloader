"""yt-dlp integration: format selection, progress reporting, hard limits."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

import yt_dlp
from yt_dlp.utils import DownloadError, sanitize_filename

from . import config
from .jobs import (
    STATUS_CANCELLED,
    STATUS_DOWNLOADING,
    STATUS_ERROR,
    STATUS_METADATA,
    STATUS_PROCESSING,
    STATUS_READY,
    Job,
    delete_workdir,
)
from .util import human_size, parse_extractor_args

log = logging.getLogger("ytdl.downloader")


class YdlLogger:
    """Route yt-dlp's own messages into Railway's log stream.

    This is how you notice problems like "No supported JavaScript runtime
    could be found" or a missing PO token provider.
    """

    def debug(self, msg: str) -> None:
        if msg.startswith("[debug] "):
            log.debug("%s", msg[8:].rstrip())
        else:
            log.info("[yt-dlp] %s", msg.rstrip())

    def info(self, msg: str) -> None:
        log.info("[yt-dlp] %s", msg.rstrip())

    def warning(self, msg: str) -> None:
        log.warning("[yt-dlp] %s", msg.rstrip())

    def error(self, msg: str) -> None:
        log.error("[yt-dlp] %s", msg.rstrip())

INTERMEDIATE_SUFFIXES = {".part", ".ytdl", ".temp", ".tmp", ".frag"}
_sem: Optional[asyncio.Semaphore] = None
_cookies_path: Optional[str] = None


class Abort(DownloadError):
    """Raised from inside yt-dlp hooks to stop the job cleanly."""


def _semaphore() -> asyncio.Semaphore:
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(max(1, config.MAX_CONCURRENT_DOWNLOADS))
    return _sem


# ---------------------------------------------------------------------------
# Format selection
# ---------------------------------------------------------------------------
def format_string(kind: str, height: int) -> str:
    if kind == "mp3":
        return "bestaudio[ext=m4a]/bestaudio[ext=mp4]/bestaudio/best"
    if kind == "m4a":
        return "bestaudio[ext=m4a]/bestaudio[ext=mp4]/bestaudio/best"

    h = height or config.MAX_HEIGHT_DEFAULT
    # Prefer H.264 + AAC so the result muxes cleanly into MP4 without
    # re-encoding; fall back to whatever is best at that height.
    return (
        f"bestvideo[height<={h}][ext=mp4][vcodec^=avc1]+bestaudio[ext=m4a]/"
        f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
        f"bestvideo[height<={h}]+bestaudio/"
        f"best[height<={h}]/"
        f"bestvideo*+bestaudio/best"
    )


def build_opts(job: Job, workdir: Path, hooks: dict[str, Any]) -> dict[str, Any]:
    kind = job.kind
    opts: dict[str, Any] = {
        "format": format_string(kind, job.height),
        "paths": {"home": str(workdir)},
        "outtmpl": {"default": "%(id)s.%(ext)s"},
        "noplaylist": True,
        "quiet": True,
        "no_warnings": False,
        "noprogress": True,
        "nocheckcertificate": False,
        "restrictfilenames": False,
        "overwrites": True,
        "concurrent_fragment_downloads": config.CONCURRENT_FRAGMENTS,
        "retries": 5,
        "fragment_retries": 5,
        "file_access_retries": 2,
        "socket_timeout": 30,
        "max_filesize": config.MAX_FILE_BYTES or None,
        "playlist_items": "1",
        "progress_hooks": hooks.get("progress") or [],
        "postprocessor_hooks": hooks.get("postprocessor") or [],
    }

    if kind == "mp4":
        opts["merge_output_format"] = "mp4"
        # merge_output_format only applies when separate video+audio streams are
        # merged. If YouTube only offers a pre-muxed webm (VP9+Opus) at the
        # requested height we would otherwise hand back a .webm for an "MP4"
        # request. FFmpegVideoRemuxer stream-copies (no re-encode, no quality
        # loss) and is a no-op when the file is already mp4.
        # Verified: ffmpeg 5.1 (Debian bookworm) muxes VP9+Opus into MP4 fine.
        opts["postprocessors"] = [
            {"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"},  # yt-dlp's own spelling
            {"key": "FFmpegMetadata"},
        ]
    elif kind == "mp3":
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": job.bitrate or "192",
            },
            {"key": "FFmpegMetadata"},
        ]
    elif kind == "m4a":
        # No preferredquality -> ffmpeg stream-copies when the source is
        # already AAC (lossless & fast) and only re-encodes when needed.
        opts["merge_output_format"] = "m4a"
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "m4a"},
            {"key": "FFmpegMetadata"},
        ]

    cookies = cookies_file()
    if cookies:
        opts["cookiefile"] = cookies

    if config.PROXY_URL:
        opts["proxy"] = config.PROXY_URL

    extractor_args = parse_extractor_args(config.EXTRACTOR_ARGS)
    if extractor_args:
        opts["extractor_args"] = extractor_args

    if config.REMOTE_COMPONENTS:
        opts["remote_components"] = [f"ejs:{config.REMOTE_COMPONENTS}"]

    if config.USER_AGENT:
        opts["http_headers"] = {"User-Agent": config.USER_AGENT}

    if config.FFMPEG_PATH:
        opts["ffmpeg_location"] = config.FFMPEG_PATH

    if config.YTDLP_LOGS:
        opts["logger"] = YdlLogger()

    return opts


def cookies_file() -> Optional[str]:
    """Materialise YOUTUBE_COOKIES (raw cookies.txt body) into a temp file."""
    global _cookies_path
    if config.COOKIES_FILE and Path(config.COOKIES_FILE).exists():
        return config.COOKIES_FILE
    if not config.YOUTUBE_COOKIES:
        return None
    if _cookies_path and Path(_cookies_path).exists():
        return _cookies_path

    fd, path = tempfile.mkstemp(prefix="ytdl-cookies-", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        body = config.YOUTUBE_COOKIES
        if not body.startswith("# Netscape HTTP Cookie File"):
            fh.write("# Netscape HTTP Cookie File\n")
        fh.write(body if body.endswith("\n") else body + "\n")
    os.chmod(path, 0o600)
    _cookies_path = path
    return path


# ---------------------------------------------------------------------------
# Progress bookkeeping
# ---------------------------------------------------------------------------
class ProgressTracker:
    def __init__(self, job: Job, expected_total: Optional[int]) -> None:
        self.job = job
        self.expected = expected_total or 0
        self.per_format: dict[str, int] = {}
        self.totals: dict[str, int] = {}
        self.last_t = time.monotonic()
        self.last_bytes = 0
        self.speed = 0.0

    # -- hooks -------------------------------------------------------------
    def progress(self, d: dict[str, Any]) -> None:
        job = self.job
        if job.cancel_requested:
            self._abort("cancelled")

        info = d.get("info_dict") or {}
        key = str(info.get("format_id") or d.get("filename") or "default")
        status = d.get("status")

        if status == "downloading":
            downloaded = d.get("downloaded_bytes") or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            self.per_format[key] = downloaded
            if total:
                self.totals[key] = max(self.totals.get(key, 0), total)
        elif status == "finished":
            downloaded = d.get("total_bytes") or d.get("downloaded_bytes") or 0
            self.per_format[key] = downloaded
            if downloaded:
                self.totals[key] = downloaded
        else:
            return

        done = sum(self.per_format.values())
        job.downloaded_bytes = done
        self._update_speed(done)

        if self.expected:
            job.progress = min(0.99, done / self.expected)
        elif self.totals:
            known = sum(self.totals.values())
            job.progress = min(0.99, done / known) if known else job.progress

        if self.speed > 1024:
            remaining = max(self.expected, sum(self.totals.values())) - done
            job.eta = int(remaining / self.speed) if remaining > 0 else 0
        job.speed = self.speed
        job.stage = f"ダウンロード中 {human_size(done)}" + (
            f" / {human_size(self.expected)}" if self.expected else ""
        )
        job.touch()
        self._enforce_limits()

    def postprocessor(self, d: dict[str, Any]) -> None:
        job = self.job
        if job.cancel_requested:
            self._abort("cancelled")
        name = d.get("postprocessor") or ""
        if d.get("status") == "started":
            job.status = STATUS_PROCESSING
            job.progress = max(job.progress, 0.99)
            job.stage = _pp_stage(name)
            job.speed = 0.0
            job.eta = None
            job.touch()
        elif d.get("status") == "finished":
            job.stage = "仕上げ中"
            job.touch()

    # -- internals ---------------------------------------------------------
    def _update_speed(self, done: int) -> None:
        now = time.monotonic()
        dt = now - self.last_t
        if dt < 0.25:
            return
        delta = done - self.last_bytes
        self.last_t = now
        self.last_bytes = done
        if delta >= 0:
            instant = delta / dt
            self.speed = (self.speed * 0.6 + instant * 0.4) if self.speed else instant

    def _enforce_limits(self) -> None:
        job = self.job
        cap = config.MAX_FILE_BYTES
        if cap and job.downloaded_bytes > cap * 1.15:
            self._abort(
                f"ファイルサイズが上限（{config.MAX_FILE_MB}MB）を超えるため中断しました"
            )

    def _abort(self, reason: str) -> None:
        # Recorded on the job so the async wrapper can classify the failure
        # even if yt-dlp re-wraps the exception on its way out.
        self.job.abort_reason = reason
        self.job.touch()
        raise Abort(reason)


def _pp_stage(name: str) -> str:
    mapping = {
        "FFmpegExtractAudio": "音声を抽出中 (ffmpeg)",
        "FFmpegMerger": "映像と音声を結合中 (ffmpeg)",
        "FFmpegVideoRemuxer": "コンテナを変換中 (ffmpeg)",
        "FFmpegMetadata": "メタデータを書き込み中",
        "FixupM4a": "M4Aを修復中",
        "FixupStretched": "映像を修復中",
    }
    return mapping.get(name, f"変換中 ({name or 'ffmpeg'})")


# ---------------------------------------------------------------------------
# Synchronous core (runs in a worker thread)
# ---------------------------------------------------------------------------
def _sync_run(job: Job) -> None:
    workdir: Path = job.workdir or (config.WORK_DIR / job.id)
    workdir.mkdir(parents=True, exist_ok=True)

    tracker = ProgressTracker(job, expected_total=None)

    # 1) metadata pass -- cheap, gives us the title and a size estimate so we
    #    can refuse oversized videos before burning bandwidth.
    job.status = STATUS_METADATA
    job.stage = "情報を取得中"
    job.touch()

    meta_opts = build_opts(job, workdir, {"progress": [tracker.progress]})
    meta_opts.pop("progress_hooks")
    meta_opts.pop("postprocessor_hooks")
    meta_opts["skip_download"] = True

    with yt_dlp.YoutubeDL(meta_opts) as ydl:
        info = ydl.extract_info(job.url, download=False)

    if not info:
        raise DownloadError("動画情報を取得できませんでした")
    if info.get("_type") == "playlist":
        raise DownloadError("プレイリストURLは非対応です。個別動画のURLを指定してください")

    apply_metadata(job, info)

    expected = estimate_size(info)
    tracker.expected = expected or 0
    job.est_size = expected

    if expected and config.MAX_FILE_BYTES and expected > config.MAX_FILE_BYTES:
        raise DownloadError(
            f"推定サイズ {human_size(expected)} は上限 {config.MAX_FILE_MB}MB を超えます。"
            f"解像度を下げるか MAX_FILE_MB を引き上げてください"
        )
    if config.MAX_DURATION_SEC and job.duration and job.duration > config.MAX_DURATION_SEC:
        raise DownloadError(
            f"動画の長さ {int(job.duration)}秒 は上限 {config.MAX_DURATION_SEC}秒 を超えます"
        )

    if job.cancel_requested:
        raise Abort("cancelled")

    # 2) real download
    job.status = STATUS_DOWNLOADING
    job.stage = "ダウンロード開始"
    job.progress = 0.0
    job.touch()

    opts = build_opts(
        job,
        workdir,
        {"progress": [tracker.progress], "postprocessor": [tracker.postprocessor]},
    )
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([job.url])
        if job.cancel_requested:
            raise Abort("cancelled")

        out = locate_output(workdir)
        if not out:
            # Fall back to yt-dlp's own guess.
            guessed = Path(ydl.prepare_filename(info))
            out = guessed if guessed.exists() else None
        if not out:
            raise DownloadError("ダウンロードは完了しましたが出力ファイルが見つかりません")

    size = out.stat().st_size
    if config.MAX_FILE_BYTES and size > config.MAX_FILE_BYTES:
        out.unlink(missing_ok=True)
        raise DownloadError(
            f"生成ファイル {human_size(size)} が上限 {config.MAX_FILE_MB}MB を超えました"
        )

    ext = out.suffix.lstrip(".").lower()
    pretty = build_filename(job, info, ext)
    final = workdir / pretty
    if final != out:
        out.replace(final)
        out = final

    job.path = str(out)
    job.filename = out.name
    job.filesize = out.stat().st_size
    job.mime = mime_for(out.name, job.kind)
    job.progress = 1.0
    job.speed = 0.0
    job.eta = 0
    job.status = STATUS_READY
    job.stage = "準備完了"
    job.ready_at = time.time()
    job.touch()
    log.info("job %s ready: %s (%s)", job.id, job.filename, human_size(job.filesize))


def apply_metadata(job: Job, info: dict[str, Any]) -> None:
    job.title = str(info.get("title") or info.get("id") or "video").strip()
    job.uploader = str(info.get("uploader") or info.get("channel") or "").strip()
    job.video_id = str(info.get("id") or "").strip()
    dur = info.get("duration")
    job.duration = float(dur) if isinstance(dur, (int, float)) else None
    job.thumbnail = str(info.get("thumbnail") or "").strip()
    job.touch()


def estimate_size(info: dict[str, Any]) -> Optional[int]:
    total = 0
    known = False
    for fmt in info.get("requested_formats") or [info]:
        size = fmt.get("filesize") or fmt.get("filesize_approx")
        if isinstance(size, (int, float)) and size > 0:
            total += int(size)
            known = True
    if not known:
        return None
    # MP3 re-encoding is roughly bitrate * duration; add a safety margin for
    # container overhead on merged formats.
    return int(total * 1.1)


def locate_output(workdir: Path) -> Optional[Path]:
    candidates: list[Path] = []
    for path in workdir.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix.lower() in INTERMEDIATE_SUFFIXES:
            continue
        if re.search(r"\.f\d+$", path.stem):
            continue
        candidates.append(path)
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
    return candidates[0]


def build_filename(job: Job, info: dict[str, Any], ext: str) -> str:
    title = sanitize_filename(job.title or info.get("id") or "video", restricted=False)
    title = title.strip()[:120] or "video"
    vid = sanitize_filename(str(info.get("id") or job.video_id or ""), restricted=True)
    # Skip the "[id]" suffix when it would just repeat the title, which happens
    # with extractors that use the file/URL name as both (e.g. generic).
    if vid and vid.lower() not in title.lower():
        name = f"{title} [{vid}].{ext}"
    else:
        name = f"{title}.{ext}"
    return sanitize_filename(name, restricted=False)[:180] or f"video.{ext}"


def mime_for(name: str, kind: str) -> str:
    guess = mimetypes.guess_type(name)[0]
    if guess:
        return guess
    return {
        "mp4": "video/mp4",
        "mp3": "audio/mpeg",
        "m4a": "audio/mp4",
        "webm": "video/webm",
    }.get(kind, "application/octet-stream")


# ---------------------------------------------------------------------------
# Error translation
# ---------------------------------------------------------------------------
ERROR_HINTS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"not a bot|sign in to confirm|please sign in|login required", re.I),
        "YouTubeのbotチェックにブロックされました。YOUTUBE_COOKIES（ブラウザのcookies.txt）"
        "または PROXY_URL を設定すると解消することが多いです。",
    ),
    (
        re.compile(r"age[- ]restricted|age-restricted", re.I),
        "年齢制限付きの動画です。ログイン済みクッキー（YOUTUBE_COOKIES）が必要です。",
    ),
    (
        re.compile(r"private video|members[- ]only|join this channel", re.I),
        "限定公開・メンバー限定の動画のため取得できません。",
    ),
    (
        re.compile(r"requested format is not available|format is not available", re.I),
        "指定した画質・形式のストリームが存在しません。別の解像度を選んでください。",
    ),
    (
        re.compile(r"video unavailable|removed by the uploader|not available|no longer available", re.I),
        "動画が削除・非公開になっています。",
    ),
    (
        re.compile(r"larger than max_filesize|exceeds the maximum", re.I),
        f"ファイルサイズが上限（{config.MAX_FILE_MB}MB）を超えています。解像度を下げて再試行してください。",
    ),
    (
        re.compile(r"no supported javascript runtime", re.I),
        "Deno（JSランタイム）が見つかりません。requirements.txt の deno パッケージが"
        "インストールされているか確認してください。",
    ),
    (
        re.compile(r"unable to extract|extractor .* failed|nsig|signature", re.I),
        "YouTube側の仕様変更で抽出に失敗しています。yt-dlp を最新版に更新して再ビルドしてください。",
    ),
    (
        re.compile(r"HTTP Error 403", re.I),
        "403 Forbidden: IPがブロックされているか、トークンが必要な形式です。PROXY_URL / クッキーを検討してください。",
    ),
    (
        re.compile(r"HTTP Error 429|too many requests", re.I),
        "リクエストが多すぎます（429）。数分待つか PROXY_URL を設定してください。",
    ),
    (
        re.compile(r"ffmpeg|ffprobe", re.I),
        "ffmpeg の処理に失敗しました。ログ（Deployments → View Logs）を確認してください。",
    ),
    (
        re.compile(r"no space left on device", re.I),
        "ディスク容量が不足しています。MAX_FILE_MB / MAX_CONCURRENT_DOWNLOADS を下げてください。",
    ),
]


def friendly_error(exc: BaseException) -> str:
    raw = str(exc) or exc.__class__.__name__
    raw = raw.replace("\n", " ").strip()
    for pattern, hint in ERROR_HINTS:
        if pattern.search(raw):
            return hint
    if len(raw) > 400:
        raw = raw[:400] + "…"
    return f"ダウンロードに失敗しました: {raw}"


# ---------------------------------------------------------------------------
# Async entrypoint
# ---------------------------------------------------------------------------
async def run_job(job: Job) -> None:
    async with _semaphore():
        if job.cancel_requested:
            _mark_cancelled(job)
            return
        try:
            await asyncio.to_thread(_sync_run, job)
        except asyncio.CancelledError:
            _mark_cancelled(job)
            raise
        except BaseException as exc:  # noqa: BLE001 - everything is surfaced to the UI
            if isinstance(exc, (SystemExit, KeyboardInterrupt)):
                raise
            if job.cancel_requested or job.abort_reason == "cancelled":
                _mark_cancelled(job)
                return

            reason = job.abort_reason or (str(exc) if isinstance(exc, Abort) else "")
            if not isinstance(exc, Abort):
                log.exception("job %s failed", job.id)
            else:
                log.warning("job %s aborted: %s", job.id, reason)

            job.status = STATUS_ERROR
            job.error = reason or friendly_error(exc)
            job.stage = "失敗"
            job.path = None
            delete_workdir(job)
            job.touch()


def _mark_cancelled(job: Job) -> None:
    job.status = STATUS_CANCELLED
    job.stage = "キャンセルしました"
    job.progress = 0.0
    job.speed = 0.0
    job.eta = None
    job.path = None
    delete_workdir(job)
    job.touch()
