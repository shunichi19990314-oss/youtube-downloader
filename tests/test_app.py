"""Dependency-free checks for the pure logic (no network, no yt-dlp needed).

Run:  python3 tests/test_app.py
Also works under pytest:  pytest tests/test_app.py
"""

from __future__ import annotations

import importlib
import socket
import sys
import tempfile
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


# ---------------------------------------------------------------------------
# Stub out yt_dlp so app.downloader can be imported without installing it.
# ---------------------------------------------------------------------------
def _install_stubs() -> None:
    if "yt_dlp" in sys.modules:
        return
    yt = types.ModuleType("yt_dlp")
    utils = types.ModuleType("yt_dlp.utils")

    class DownloadError(Exception):
        pass

    def sanitize_filename(s: str, restricted: bool = False) -> str:
        bad = '/\\:*?"<>|' if not restricted else '/\\:*?"<>| &\''
        return "".join("_" if c in bad else c for c in str(s)).strip() or "video"

    utils.DownloadError = DownloadError
    utils.sanitize_filename = sanitize_filename
    yt.utils = utils
    yt.YoutubeDL = object
    yt.version = types.SimpleNamespace(__version__="0.0.0-test")
    sys.modules["yt_dlp"] = yt
    sys.modules["yt_dlp.utils"] = utils


_install_stubs()

from app import config, security  # noqa: E402
from app import util  # noqa: E402
from app.downloader import (  # noqa: E402
    Abort,
    ProgressTracker,
    build_filename,
    build_opts,
    format_string,
    friendly_error,
    locate_output,
    mime_for,
)
from app.jobs import (  # noqa: E402
    STATUS_READY,
    Job,
    JobStore,
)

FAILURES: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {label}")
    else:
        print(f"  FAIL {label} {detail}")
        FAILURES.append(label)


def eq(label: str, got, want) -> None:
    check(label, got == want, f"-> got {got!r}, want {want!r}")


# ---------------------------------------------------------------------------
print("\n[util.parse_range]")
eq("full file", util.parse_range("bytes=0-99", 100), (0, 99))
eq("open ended", util.parse_range("bytes=10-", 100), (10, 99))
eq("suffix", util.parse_range("bytes=-20", 100), (80, 99))
eq("clamped end", util.parse_range("bytes=90-1000", 100), (90, 99))
eq("start past eof", util.parse_range("bytes=100-", 100), None)
eq("reversed", util.parse_range("bytes=50-10", 100), None)
eq("garbage", util.parse_range("chunks=0-10", 100), None)
eq("empty header", util.parse_range("", 100), None)
eq("zero size file", util.parse_range("bytes=0-", 0), None)
eq("suffix longer than file", util.parse_range("bytes=-500", 100), (0, 99))

print("\n[util.human_size]")
eq("bytes", util.human_size(512), "512 B")
eq("mb", util.human_size(5 * 1024 * 1024), "5.0 MB")
eq("none", util.human_size(None), "0 B")

print("\n[util.content_disposition]")
cd = util.content_disposition("日本語のタイトル [abc].mp4")
check("ascii fallback present", 'filename="' in cd, cd)
check("rfc5987 part present", "filename*=UTF-8''" in cd, cd)
check("japanese percent-encoded", "%E6%97%A5" in cd, cd)
check("no raw newline", "\n" not in cd)

print("\n[util.parse_extractor_args]")
eq(
    "single",
    util.parse_extractor_args("youtube:player_client=web,android"),
    {"youtube": {"player_client": ["web", "android"]}},
)
eq(
    "multi-pair",
    util.parse_extractor_args("youtube:player_client=web:player_skip=webpage"),
    {"youtube": {"player_client": ["web"], "player_skip": ["webpage"]}},
)
eq(
    "multi-ie",
    util.parse_extractor_args("youtube:player_client=web|generic:impersonate=chrome"),
    {"youtube": {"player_client": ["web"]}, "generic": {"impersonate": ["chrome"]}},
)
eq("empty", util.parse_extractor_args(""), {})
eq("junk", util.parse_extractor_args("no-colon-here"), {})

# ---------------------------------------------------------------------------
print("\n[format_string]")
mp4 = format_string("mp4", 720)
check("mp4 honours height cap", "height<=720" in mp4, mp4)
check("mp4 prefers h264+aac", "vcodec^=avc1" in mp4 and "ext=m4a" in mp4, mp4)
check("mp4 has last-resort", mp4.endswith("bestvideo*+bestaudio/best"), mp4)
check("mp3 asks for audio only", format_string("mp3", 0).startswith("bestaudio"), "")
check("m4a asks for audio only", format_string("m4a", 0).startswith("bestaudio"), "")

print("\n[build_opts]")
with tempfile.TemporaryDirectory() as tmp:
    wd = Path(tmp)
    for kind, expect in (("mp4", "mp4"), ("m4a", "m4a")):
        job = Job(id="x", url="u", kind=kind, height=720, workdir=wd)
        opts = build_opts(job, wd, {"progress": [lambda d: None]})
        eq(f"{kind} merge format", opts.get("merge_output_format"), expect)
        check(f"{kind} noplaylist", opts["noplaylist"] is True)
        check(f"{kind} max_filesize", opts["max_filesize"] == config.MAX_FILE_BYTES)

    job = Job(id="x", url="u", kind="mp3", bitrate="256", workdir=wd)
    opts = build_opts(job, wd, {"progress": [], "postprocessor": []})
    pps = [p["key"] for p in opts["postprocessors"]]
    check("mp3 extracts audio", pps[0] == "FFmpegExtractAudio", str(pps))
    eq("mp3 codec", opts["postprocessors"][0]["preferredcodec"], "mp3")
    eq("mp3 bitrate", opts["postprocessors"][0]["preferredquality"], "256")
    check("mp3 no merge format", "merge_output_format" not in opts)

    job = Job(id="x", url="u", kind="m4a", workdir=wd)
    opts = build_opts(job, wd, {})
    check(
        "m4a uses lossless copy (no preferredquality)",
        "preferredquality" not in opts["postprocessors"][0],
        str(opts["postprocessors"]),
    )

    # mp4 must promise an .mp4 container even when the source is a pre-muxed
    # webm (VP9+Opus), which merge_output_format alone does not cover.
    job = Job(id="x", url="u", kind="mp4", height=1080, workdir=wd)
    opts = build_opts(job, wd, {})
    keys = [p["key"] for p in opts["postprocessors"]]
    check("mp4 remuxes to mp4", "FFmpegVideoRemuxer" in keys, str(keys))
    eq(
        "remux target",
        next(p.get("preferedformat") for p in opts["postprocessors"]
             if p["key"] == "FFmpegVideoRemuxer"),
        "mp4",
    )
    check("mp4 writes metadata", "FFmpegMetadata" in keys, str(keys))

# ---------------------------------------------------------------------------
print("\n[ProgressTracker]")
job = Job(id="j", url="u", kind="mp4")
tr = ProgressTracker(job, expected_total=1_000_000)
tr.progress(
    {
        "status": "downloading",
        "downloaded_bytes": 500_000,
        "total_bytes": 1_000_000,
        "info_dict": {"format_id": "137"},
    }
)
check("progress ~50%", abs(job.progress - 0.5) < 0.01, str(job.progress))
eq("downloaded_bytes", job.downloaded_bytes, 500_000)
check("stage mentions download", "ダウンロード中" in job.stage, job.stage)

# second fragment must add up, not overwrite
tr.progress(
    {
        "status": "downloading",
        "downloaded_bytes": 200_000,
        "total_bytes": 300_000,
        "info_dict": {"format_id": "140"},
    }
)
eq("two fragments summed", job.downloaded_bytes, 700_000)

# cancel
job.cancel_requested = True
try:
    tr.progress({"status": "downloading", "downloaded_bytes": 1, "info_dict": {"format_id": "1"}})
    check("cancel raises", False)
except Abort:
    check("cancel raises", True)
eq("cancel records reason", job.abort_reason, "cancelled")

# size cap
job2 = Job(id="j2", url="u", kind="mp4")
tr2 = ProgressTracker(job2, expected_total=None)
config_max = config.MAX_FILE_BYTES
config.MAX_FILE_BYTES = 1_000
raised = False
try:
    tr2.progress(
        {
            "status": "downloading",
            "downloaded_bytes": 5_000,
            "total_bytes": 999_999,
            "info_dict": {"format_id": "a"},
        }
    )
except Abort:
    raised = True
finally:
    config.MAX_FILE_BYTES = config_max
check("oversize aborts", raised)
check("oversize abort recorded", "上限" in job2.abort_reason, job2.abort_reason)

# postprocessor hook switches state
job3 = Job(id="j3", url="u", kind="mp3")
tr3 = ProgressTracker(job3, expected_total=100)
tr3.postprocessor({"status": "started", "postprocessor": "FFmpegExtractAudio"})
eq("pp sets processing", job3.status, "processing")
check("pp stage translated", "音声" in job3.stage, job3.stage)

# ---------------------------------------------------------------------------
print("\n[locate_output / filenames]")
with tempfile.TemporaryDirectory() as tmp:
    wd = Path(tmp)
    (wd / "abc.f137.mp4").write_bytes(b"x" * 10)
    (wd / "abc.f140.m4a").write_bytes(b"y" * 10)
    (wd / "abc.mp4.part").write_bytes(b"z" * 5)
    (wd / "abc.mp4").write_bytes(b"m" * 999)
    eq("picks merged file", locate_output(wd), wd / "abc.mp4")

    # Without the merged file only per-format leftovers remain: they must NOT
    # be served (video-only, silent), so the job fails instead.
    (wd / "abc.mp4").unlink()
    eq("ignores per-format intermediates", locate_output(wd), None)

with tempfile.TemporaryDirectory() as tmp:
    wd = Path(tmp)
    (wd / "abc.mp3").write_bytes(b"q" * 7)
    eq("single output", locate_output(wd), wd / "abc.mp3")
    (wd / "sub").mkdir()
    (wd / "sub" / "deep.m4a").write_bytes(b"r" * 99)
    eq("largest wins (recursive)", locate_output(wd), wd / "sub" / "deep.m4a")

with tempfile.TemporaryDirectory() as tmp:
    eq("empty dir -> None", locate_output(Path(tmp)), None)

info = {"id": "dQw4w9WgXcQ"}
job = Job(id="j", url="u", kind="mp4", title="日本語/タイトル: テスト", video_id="dQw4w9WgXcQ")
name = build_filename(job, info, "mp4")
check("no path separators", "/" not in name and "\\" not in name, name)
check("has extension", name.endswith(".mp4"), name)
check("keeps video id", "dQw4w9WgXcQ" in name, name)
# when the extractor uses the file name as both title and id, do not duplicate it
job_dup = Job(id="j", url="u", kind="mp4", title="sample_h264", video_id="sample_h264")
name_dup = build_filename(job_dup, {"id": "sample_h264"}, "mp4")
eq("no duplicated id in name", name_dup, "sample_h264.mp4")
eq("mp4 mime", mime_for("a.mp4", "mp4"), "video/mp4")
eq("mp3 mime", mime_for("a.mp3", "mp3"), "audio/mpeg")
eq("m4a mime", mime_for("a.m4a", "m4a"), "audio/mp4")
eq("webm mime", mime_for("a.webm", "mp4"), "video/webm")

# ---------------------------------------------------------------------------
print("\n[friendly_error]")
cases = [
    ("Sign in to confirm that you're not a bot", "bot"),
    ("This video is age-restricted", "年齢制限"),
    ("Private video. Sign in", "限定公開"),
    ("File is larger than max_filesize", "上限"),
    ("Requested format is not available", "画質"),
    ("No supported JavaScript runtime could be found", "Deno"),
    ("HTTP Error 403: Forbidden", "403"),
    ("HTTP Error 429: Too Many Requests", "429"),
    ("ffmpeg exited with code 1", "ffmpeg"),
    ("OSError: [Errno 28] No space left on device", "ディスク"),
]
for raw, needle in cases:
    msg = friendly_error(Exception(raw))
    check(f"{raw[:38]!r} -> hint", needle in msg, msg)

# ---------------------------------------------------------------------------
print("\n[security.validate_url]")
eq("canonical", security.validate_url("https://www.youtube.com/watch?v=abc123"),
   "https://www.youtube.com/watch?v=abc123")
eq("short link", security.validate_url("https://youtu.be/abc123"), "https://youtu.be/abc123")
eq("bare video id", security.validate_url("dQw4w9WgXcQ"),
   "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
eq("scheme added", security.validate_url("youtube.com/watch?v=abc123"),
   "https://youtube.com/watch?v=abc123")
eq("whitespace trimmed", security.validate_url("  https://youtu.be/abc123  "),
   "https://youtu.be/abc123")

for bad in ["", "ftp://youtube.com/x", "javascript:alert(1)", "file:///etc/passwd",
            "https://evil.example.com/x", "https://vimeo.com/12345"]:
    try:
        security.validate_url(bad)
        check(f"rejects {bad!r}", False)
    except security.ValidationError:
        check(f"rejects {bad!r}", True)

# private-IP / SSRF guard (patch DNS so no network is required)
real_getaddrinfo = socket.getaddrinfo
try:
    socket.getaddrinfo = lambda *a, **k: [(2, 1, 6, "", ("169.254.169.254", 0))]
    config.ALLOW_ANY_SITE = True
    try:
        security.validate_url("https://metadata.google.internal/latest")
        check("blocks link-local metadata IP", False)
    except security.ValidationError:
        check("blocks link-local metadata IP", True)
    socket.getaddrinfo = lambda *a, **k: [(2, 1, 6, "", ("10.0.0.5", 0))]
    try:
        security.validate_url("https://internal.example/x")
        check("blocks RFC1918 IP", False)
    except security.ValidationError:
        check("blocks RFC1918 IP", True)
finally:
    socket.getaddrinfo = real_getaddrinfo
    config.ALLOW_ANY_SITE = False

check("localhost not in allowlist",
      not security._domain_allowed("localhost"), "")
check("subdomain of allowlist ok",
      security._domain_allowed("m.youtube.com"), "")
check("lookalike rejected",
      not security._domain_allowed("notyoutube.com"), "")
check("suffix trick rejected",
      not security._domain_allowed("youtube.com.evil.tld"), "")

# ---------------------------------------------------------------------------
print("\n[security.rate limiter]")
security.limiter.limit = 3
ip = "203.0.113.7"
for _ in range(3):
    ok, _retry = security.limiter.check(ip)
    check("under limit", ok)
ok, retry = security.limiter.check(ip)
check("4th request blocked", not ok, f"retry={retry}")
check("retry_after > 0", retry > 0)
eq("remaining is 0", security.limiter.remaining(ip), 0)
check("other ip unaffected", security.limiter.check("198.51.100.9")[0])
security.limiter.limit = config.RATE_LIMIT_PER_HOUR
security.limiter._hits.clear()

print("\n[security.token]")
config.ACCESS_TOKEN = ""
check("no token configured -> open", security.token_is_valid(None))
config.ACCESS_TOKEN = "s3cret"
check("correct token", security.token_is_valid("s3cret"))
check("wrong token", not security.token_is_valid("nope"))
check("missing token", not security.token_is_valid(None))
config.ACCESS_TOKEN = ""

# ---------------------------------------------------------------------------
print("\n[JobStore]")
with tempfile.TemporaryDirectory() as tmp:
    config.WORK_DIR = Path(tmp)
    st = JobStore()
    job = st.create("https://youtu.be/x", "mp4", 720, "192", "1.2.3.4")
    check("id length", len(job.id) == 16, job.id)
    eq("workdir under WORK_DIR", job.workdir.parent, config.WORK_DIR)
    eq("workdir named after job", job.workdir.name, job.id)
    eq("active count", st.active_count(), 1)
    check("get by id", st.get(job.id) is job)
    snap = job.snapshot()
    check("snapshot has download_url None while active", snap["download_url"] is None)

    # ready -> download_url exposed, expiry counts down
    job.workdir.mkdir(parents=True, exist_ok=True)
    payload = job.workdir / "out.mp4"
    payload.write_bytes(b"0" * 4096)
    job.status = STATUS_READY
    job.path = str(payload)
    job.filename = "out.mp4"
    job.filesize = 4096
    job.ready_at = time.time()
    snap = job.snapshot()
    eq("download_url", snap["download_url"], f"/api/jobs/{job.id}/stream")
    check("expires_in near ttl", 0 < snap["expires_in"] <= config.FILE_TTL_SEC, str(snap["expires_in"]))
    eq("disk usage", st.disk_usage()["bytes_used"], 4096)

    # purge on expiry
    job.ready_at = time.time() - config.FILE_TTL_SEC - 5
    eq("purge count", st.purge_expired(), 1)
    eq("status after purge", job.status, "expired")
    check("file deleted", not payload.exists())

    # mark_downloaded frees disk immediately
    job2 = st.create("https://youtu.be/y", "mp3", 0, "192", "1.2.3.4")
    job2.workdir.mkdir(parents=True, exist_ok=True)
    f2 = job2.workdir / "a.mp3"
    f2.write_bytes(b"z" * 10)
    job2.status = STATUS_READY
    job2.path = str(f2)
    job2.ready_at = time.time()
    st.mark_downloaded(job2)
    check("file removed after download", not f2.exists())
    check("workdir removed", not job2.workdir.exists())
    eq("job marked expired", job2.status, "expired")

    # cancel while active
    job3 = st.create("https://youtu.be/z", "mp4", 720, "192", "1.2.3.4")
    check("cancel accepted", st.request_cancel(job3.id))
    check("cancel flag set", job3.cancel_requested)

    # recent filtered by ip
    st2 = JobStore()
    st2.create("u", "mp4", 720, "192", "9.9.9.9")
    eq("recent by ip", len(st2.recent("9.9.9.9")), 1)
    eq("recent other ip", len(st2.recent("8.8.8.8")), 0)

config.WORK_DIR = Path("/tmp/ytdl")

# ---------------------------------------------------------------------------
print("\n[config]")
pub = config.public_config()
for key in ("max_file_mb", "kinds", "heights", "audio_bitrates", "allowed_domains"):
    check(f"public_config has {key}", key in pub)
eq("3 kinds", len(pub["kinds"]), 3)
check("describe() non-empty", bool(config.describe()))

# ---------------------------------------------------------------------------
print()
if FAILURES:
    print(f"✗ {len(FAILURES)} failure(s): {', '.join(FAILURES)}")
    sys.exit(1)
print("✓ all checks passed")
