#!/usr/bin/env python3
"""Live end-to-end test: real FastAPI + real yt-dlp + real Deno + real ffmpeg.

    pip install -r requirements-dev.txt      # needs httpx for TestClient
    python3 tests/test_live.py [VIDEO_URL]

Unlike tests/test_app.py and tests/test_http.py this one touches the network.
YouTube frequently rejects datacenter IPs with a bot check; when that happens
the test REPORTS it instead of failing, because it is an environment problem
(fix: YOUTUBE_COOKIES / PROXY_URL), not a code problem.

Default target is "Me at the zoo" (jNQXAC9IVRw) -- 19 seconds, tiny, and the
most stable public video on the platform.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEFAULT_URL = os.environ.get("TEST_URL", "https://www.youtube.com/watch?v=jNQXAC9IVRw")

# Configure BEFORE importing the app (config.py reads env at import time).
WORKDIR = Path(tempfile.mkdtemp(prefix="ytdl-live-"))
os.environ.setdefault("WORK_DIR", str(WORKDIR))
os.environ["MAX_FILE_MB"] = os.environ.get("MAX_FILE_MB", "60")
os.environ["RATE_LIMIT_PER_HOUR"] = "0"  # unlimited; rate limiting is covered elsewhere
os.environ["ACCESS_TOKEN"] = "live-test-token"
os.environ["MAX_CONCURRENT_DOWNLOADS"] = "1"
os.environ["DELETE_AFTER_DOWNLOAD"] = "true"

FAILURES: list[str] = []
SKIPPED: list[str] = []

import logging
for noisy in ("httpx", "httpcore", "asyncio", "urllib3"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
logging.getLogger("ytdl.downloader").setLevel(logging.WARNING)


def check(label: str, cond: bool, detail: str = "") -> bool:
    print(f"  {'ok  ' if cond else 'FAIL'} {label}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)
    return cond


def skip(label: str, reason: str) -> None:
    print(f"  SKIP {label}  ({reason})")
    SKIPPED.append(label)


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def ffprobe(path: Path) -> dict:
    """Return {codec_type: [codec_name, ...]}.

    JSON output on purpose: with -of csv ffprobe reorders the fields
    (codec_name first), which silently inverts the mapping.
    """
    if not shutil.which("ffprobe"):
        return {}
    import json

    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name",
         "-of", "json", str(path)],
        capture_output=True, text=True, timeout=60,
    )
    try:
        data = json.loads(out.stdout or "{}")
    except ValueError:
        return {}
    streams: dict[str, list[str]] = {}
    for st in data.get("streams", []):
        ctype, cname = st.get("codec_type"), st.get("codec_name")
        if ctype:
            streams.setdefault(ctype, []).append(cname or "?")
    return streams


def wait_for_job(client, job_id: str, token: str, timeout: int = 420) -> dict:
    """Poll exactly like the browser does."""
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        r = client.get(f"/api/jobs/{job_id}", headers={"Authorization": f"Bearer {token}"})
        if r.status_code != 200:
            return {"status": "http_error", "code": r.status_code, "body": r.text[:200]}
        last = r.json()
        bar = int(last.get("progress", 0) * 24)
        print(f"    [{last['status']:<12}] {'#' * bar}{'.' * (24 - bar)} "
              f"{last.get('progress', 0) * 100:5.1f}%  {last.get('stage', '')[:52]}")
        if last["status"] in {"ready", "error", "cancelled", "expired"}:
            return last
        time.sleep(1.2)
    last["status"] = "timeout"
    return last


def bot_blocked(job: dict) -> bool:
    err = (job.get("error") or "").lower()
    return any(k in err for k in ("bot", "sign in", "403", "429", "cookies", "年齢制限", "po token"))


def local_media_pipeline(client, auth: dict) -> None:
    """Exercise the REAL merge/encode/stream path without touching YouTube.

    yt-dlp's generic extractor can pull a plain file over HTTP, so we serve
    ffmpeg-generated samples on localhost and run full jobs against them.
    This is what actually proves the pipeline works when YouTube is blocking
    the host IP (bot check), and it covers H.264+AAC as well as VP9+Opus
    sources (the latter must be remuxed/re-encoded into MP4).
    """
    print("\n[3] local media pipeline (no YouTube needed)")
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        skip("local media pipeline", "ffmpeg/ffprobe not installed")
        return

    import http.server
    import socketserver
    import threading

    from app import config as app_config
    from app import security as app_security

    serve_dir = Path(tempfile.mkdtemp(prefix="ytdl-media-"))

    def make(name: str, vcodec: str, acodec: str, container: str) -> Path:
        out = serve_dir / name
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", f"testsrc=duration=3:size=320x240:rate=15",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
             "-c:v", vcodec, "-c:a", acodec, "-pix_fmt", "yuv420p",
             "-shortest", "-f", container, str(out)],
            check=True, capture_output=True, timeout=180,
        )
        return out

    h264 = make("sample_h264.mp4", "libx264", "aac", "mp4")
    vp9 = make("sample_vp9.webm", "libvpx-vp9", "libopus", "webm")
    print(f"       generated {h264.name} ({human(h264.stat().st_size)}) and "
          f"{vp9.name} ({human(vp9.stat().st_size)})")

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):  # keep the test output readable
            pass

    import functools
    handler = functools.partial(QuietHandler, directory=str(serve_dir))
    socketserver.TCPServer.allow_reuse_address = True
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    # The SSRF guard would (correctly) refuse 127.0.0.1; that guard has its own
    # coverage in test_app.py, so relax it here to reach the download pipeline.
    original_ip_check = app_security._is_public_ip
    original_any_site = app_config.ALLOW_ANY_SITE
    app_security._is_public_ip = lambda host: True
    app_config.ALLOW_ANY_SITE = True

    # kind, source, expected stream types, expected codecs, what this proves
    cases = [
        ("mp4", "sample_h264.mp4", {"video", "audio"},
         {"video": "h264", "audio": "aac"}, "H.264+AAC passthrough"),
        ("mp4", "sample_vp9.webm", {"video", "audio"},
         {"video": "vp9", "audio": "opus"},
         "VP9+Opus webm -> remuxed into MP4 WITHOUT re-encoding"),
        ("mp3", "sample_h264.mp4", {"audio"}, {"audio": "mp3"}, "AAC -> MP3 transcode"),
        ("mp3", "sample_vp9.webm", {"audio"}, {"audio": "mp3"}, "Opus -> MP3 transcode"),
        ("m4a", "sample_h264.mp4", {"audio"}, {"audio": "aac"},
         "AAC stream copy (lossless, no CPU)"),
        ("m4a", "sample_vp9.webm", {"audio"}, {"audio": "aac"}, "Opus -> AAC transcode"),
    ]

    try:
        for kind, fname, expect, want_codecs, why in cases:
            url = f"http://127.0.0.1:{port}/{fname}"
            print(f"\n     -- {kind.upper()} from {fname} ({why})")
            r = client.post("/api/jobs", headers=auth,
                            json={"url": url, "kind": kind, "height": 360, "bitrate": "128"})
            if not check(f"{kind}/{fname}: accepted", r.status_code == 202, r.text[:200]):
                continue

            job = wait_for_job(client, r.json()["id"], auth["Authorization"].split()[1], timeout=240)
            if not check(f"{kind}/{fname}: ready", job.get("status") == "ready",
                         str(job.get("error"))[:300]):
                continue

            size = job.get("filesize") or 0
            check(f"{kind}/{fname}: non-trivial output", size > 500, human(size))
            print(f"        -> {job.get('filename')}  {human(size)}  {job.get('mime')}")

            # The API deliberately does not expose server paths, so find the
            # produced file the way the server itself tracks it: <WORK_DIR>/<job id>/
            job_dir = WORKDIR / job["id"]
            produced = sorted(f for f in job_dir.rglob("*") if f.is_file()) if job_dir.exists() else []
            check(f"{kind}/{fname}: one output file in job dir", len(produced) == 1,
                  str([p.name for p in produced]))
            on_disk = produced[0] if produced else None
            check(f"{kind}/{fname}: filename matches API",
                  bool(on_disk) and on_disk.name == job.get("filename"),
                  f"{on_disk.name if on_disk else None} != {job.get('filename')}")
            check(f"{kind}/{fname}: API does not leak server paths",
                  "path" not in job and str(WORKDIR) not in str(job))
            if not on_disk:
                continue

            streams = ffprobe(on_disk)
            print(f"        ffprobe: {streams}")
            check(f"{kind}/{fname}: stream types {sorted(expect)}",
                  expect.issubset(set(streams)), str(streams))
            for stype, want in want_codecs.items():
                check(f"{kind}/{fname}: {stype} codec is {want}",
                      want in streams.get(stype, []), str(streams))
            if kind == "mp4":
                check(f"{kind}/{fname}: container is .mp4", on_disk.suffix == ".mp4", on_disk.name)
            if kind == "mp3":
                check(f"{kind}/{fname}: container is .mp3", on_disk.suffix == ".mp3", on_disk.name)
            if kind == "m4a":
                check(f"{kind}/{fname}: container is .m4a", on_disk.suffix == ".m4a", on_disk.name)

            # Range must not consume the file
            rr = client.get(f"/api/jobs/{job['id']}/stream",
                            headers={**auth, "Range": "bytes=0-99"})
            check(f"{kind}/{fname}: Range -> 206", rr.status_code == 206, str(rr.status_code))
            check(f"{kind}/{fname}: kept after partial", on_disk.exists())

            # Full delivery reclaims the disk
            fr = client.get(f"/api/jobs/{job['id']}/stream", headers=auth)
            check(f"{kind}/{fname}: full -> 200", fr.status_code == 200, str(fr.status_code))
            check(f"{kind}/{fname}: byte-exact", len(fr.content) == size,
                  f"{len(fr.content)} != {size}")
            cd = fr.headers.get("content-disposition", "")
            check(f"{kind}/{fname}: filename* present", "filename*=UTF-8''" in cd, cd[:90])
            check(f"{kind}/{fname}: deleted after delivery", not on_disk.exists())
            check(f"{kind}/{fname}: re-request -> 410",
                  client.get(f"/api/jobs/{job['id']}/stream", headers=auth).status_code == 410)

        residue = sum(f.stat().st_size for f in WORKDIR.rglob("*") if f.is_file())
        check("WORK_DIR fully reclaimed after all local jobs", residue == 0, human(residue))
    finally:
        httpd.shutdown()
        app_security._is_public_ip = original_ip_check
        app_config.ALLOW_ANY_SITE = original_any_site
        shutil.rmtree(serve_dir, ignore_errors=True)


def main() -> int:
    print("=" * 72)
    print("LIVE TEST  —  real yt-dlp / Deno / ffmpeg / FastAPI")
    print("=" * 72)

    try:
        from fastapi.testclient import TestClient
    except ImportError:
        print("httpx / fastapi が未インストールです: pip install -r requirements-dev.txt")
        return 2
    import yt_dlp
    from yt_dlp.version import __version__ as YTV

    print(f"\n[environment]")
    print(f"  yt-dlp : {YTV}")
    print(f"  deno   : {shutil.which('deno') or 'NOT FOUND'}")
    print(f"  ffmpeg : {shutil.which('ffmpeg') or 'NOT FOUND'}")
    print(f"  ffprobe: {shutil.which('ffprobe') or 'NOT FOUND'}")
    print(f"  workdir: {WORKDIR}")
    check("deno on PATH (required by yt-dlp for YouTube)", shutil.which("deno") is not None)
    check("ffmpeg on PATH (required for merge/mp3)", shutil.which("ffmpeg") is not None)

    # yt-dlp must be able to see the EJS challenge solvers
    try:
        import yt_dlp_ejs  # noqa: F401
        check("yt-dlp-ejs (JS challenge solvers) installed", True)
    except ImportError:
        check("yt-dlp-ejs (JS challenge solvers) installed", False,
              "pip install -U 'yt-dlp[default]'")

    from app.main import app
    token = "live-test-token"
    auth = {"Authorization": f"Bearer {token}"}

    with TestClient(app) as client:
        print("\n[1] boot & public endpoints")
        r = client.get("/health")
        check("GET /health -> 200 (no auth required)", r.status_code == 200, r.text[:120])
        if r.status_code == 200:
            body = r.json()
            check("health reports ok", body.get("status") == "ok", str(body))
            print(f"       {body}")

        r = client.get("/api/config")
        check("GET /api/config without token -> 401", r.status_code == 401, str(r.status_code))

        r = client.get("/api/config", headers=auth)
        check("GET /api/config with token -> 200", r.status_code == 200, r.text[:120])
        if r.status_code == 200:
            cfg = r.json()
            kinds = [k["id"] for k in cfg["kinds"]]
            check("3 kinds exposed", kinds == ["mp4", "mp3", "m4a"], str(kinds))
            check("require_auth flag", cfg["require_auth"] is True)
            print(f"       kinds={kinds} max_file={cfg['max_file_mb']}MB heights={cfg['heights']}")

        r = client.get("/?token=" + token)
        check("GET / -> 200 HTML", r.status_code == 200 and "kind-seg" in r.text, str(r.status_code))
        check("cookie set on ?token= login", "ytdl_token" in r.headers.get("set-cookie", ""),
              r.headers.get("set-cookie", "")[:80])
        r = client.get("/api/stats")
        check("cookie auth works for subsequent calls", r.status_code == 200, str(r.status_code))

        r = client.get("/api/docs")
        check("GET /api/docs -> 200", r.status_code == 200, str(r.status_code))

        print("\n[2] input validation (real stack)")
        for bad, why in [("https://evil.example.com/x", "domain not allowed"),
                         ("ftp://youtube.com/x", "scheme"),
                         ("file:///etc/passwd", "scheme"),
                         ("", "empty")]:
            r = client.post("/api/jobs", headers=auth, json={"url": bad, "kind": "mp4"})
            check(f"reject {bad or '<empty>'!r} -> 400 ({why})", r.status_code == 400, str(r.status_code))
        r = client.post("/api/jobs", headers=auth,
                        json={"url": "https://youtu.be/jNQXAC9IVRw", "kind": "exe"})
        check("reject unknown kind -> 400", r.status_code == 400, str(r.status_code))
        r = client.get("/api/jobs/doesnotexist", headers=auth)
        check("unknown job -> 404", r.status_code == 404, str(r.status_code))
        r = client.get("/api/nope", headers=auth)
        check("unknown route -> normalised 404 JSON",
              r.status_code == 404 and r.json().get("error") == "not_found", r.text[:120])

        # The real merge/encode/stream pipeline, independent of YouTube.
        local_media_pipeline(client, auth)

        # ------------------------------------------------------------------
        for kind, expect in (("mp4", {"video", "audio"}), ("mp3", {"audio"})):
            print(f"\n[4.{'1' if kind == 'mp4' else '2'}] real YouTube download: {kind.upper()}  <- {DEFAULT_URL}")
            r = client.post("/api/jobs", headers=auth,
                            json={"url": DEFAULT_URL, "kind": kind,
                                  "height": 360, "bitrate": "128"})
            if not check(f"POST /api/jobs ({kind}) -> 202", r.status_code == 202, r.text[:200]):
                continue
            job_id = r.json()["id"]
            print(f"       job={job_id}")

            job = wait_for_job(client, job_id, token)
            status = job.get("status")

            if status == "error" and bot_blocked(job):
                skip(f"{kind} download", "YouTube bot/IP block: " + (job.get("error") or "")[:110])
                print("       -> これは環境側の問題です。YOUTUBE_COOKIES か PROXY_URL を設定してください。")
                continue
            if not check(f"{kind} job reached ready", status == "ready", str(job.get("error"))[:300]):
                continue

            check(f"{kind} has title", bool(job.get("title")), str(job)[:120])
            check(f"{kind} has filesize", (job.get("filesize") or 0) > 1000, str(job.get("filesize")))
            print(f"       title    : {job.get('title')}")
            print(f"       uploader : {job.get('uploader')}")
            print(f"       duration : {job.get('duration')}s")
            print(f"       filename : {job.get('filename')}")
            print(f"       size     : {human(job.get('filesize') or 0)}")
            print(f"       mime     : {job.get('mime')}")

            job_dir = WORKDIR / job_id
            produced = sorted(f for f in job_dir.rglob("*") if f.is_file()) if job_dir.exists() else []
            on_disk = produced[0] if produced else None
            check(f"{kind} file exists on disk", bool(on_disk and on_disk.exists()),
                  str([x.name for x in produced]))
            check(f"{kind} API does not leak server paths",
                  "path" not in job and str(WORKDIR) not in str(job))

            streams = ffprobe(on_disk) if on_disk and on_disk.exists() else {}
            if streams:
                print(f"       ffprobe  : {streams}")
                check(f"{kind} contains {sorted(expect)} stream(s)",
                      expect.issubset(set(streams)), str(streams))
                if kind == "mp3":
                    check("mp3 codec is actually mp3",
                          any(c == "mp3" for c in streams.get("audio", [])), str(streams))
            else:
                skip(f"{kind} ffprobe stream check", "ffprobe unavailable")

            # Range request first (must NOT delete the file)
            r = client.get(f"/api/jobs/{job_id}/stream", headers={**auth, "Range": "bytes=0-99"})
            check(f"{kind} Range -> 206", r.status_code == 206, str(r.status_code))
            if r.status_code == 206:
                total = job.get("filesize") or 0
                check("206 Content-Range correct",
                      r.headers.get("content-range") == f"bytes 0-99/{total}",
                      r.headers.get("content-range", ""))
                check("206 body is 100 bytes", len(r.content) == 100, str(len(r.content)))
                check("file kept after partial download", on_disk.exists() if on_disk else False)

            # Full download -> should delete afterwards
            r = client.get(f"/api/jobs/{job_id}/stream", headers=auth)
            check(f"{kind} full GET -> 200", r.status_code == 200, str(r.status_code))
            if r.status_code == 200:
                check("200 body length matches filesize",
                      len(r.content) == job.get("filesize"), f"{len(r.content)} != {job.get('filesize')}")
                check("Accept-Ranges advertised", r.headers.get("accept-ranges") == "bytes")
                cd = r.headers.get("content-disposition", "")
                check("Content-Disposition has UTF-8 filename", "filename*=UTF-8''" in cd, cd[:100])
                check("Content-Type looks right",
                      r.headers.get("content-type", "").startswith(
                          "video/mp4" if kind == "mp4" else "audio/mpeg"),
                      r.headers.get("content-type", ""))

                # ephemeral storage reclaimed
                check(f"{kind} file deleted after complete delivery",
                      not on_disk.exists() if on_disk else True)
                check(f"{kind} workdir reclaimed",
                      not on_disk.parent.exists() if on_disk else True)
                r2 = client.get(f"/api/jobs/{job_id}/stream", headers=auth)
                check("re-request after deletion -> 410", r2.status_code == 410, str(r2.status_code))
                r3 = client.get(f"/api/jobs/{job_id}", headers=auth)
                check("job marked expired", r3.json().get("status") == "expired", r3.text[:120])

            du = sum(f.stat().st_size for f in WORKDIR.rglob("*") if f.is_file())
            check(f"{kind} leaves no residue in WORK_DIR", du == 0, f"{human(du)} left")

        print("\n[5] cancel path")
        r = client.post("/api/jobs", headers=auth, json={"url": DEFAULT_URL, "kind": "mp3"})
        if r.status_code == 202:
            jid = r.json()["id"]
            time.sleep(0.4)
            rc = client.delete(f"/api/jobs/{jid}", headers=auth)
            check("DELETE -> 200", rc.status_code == 200, str(rc.status_code))
            for _ in range(20):
                s = client.get(f"/api/jobs/{jid}", headers=auth).json()
                if s["status"] in {"cancelled", "error", "ready"}:
                    break
                time.sleep(0.5)
            check("job ends cancelled (or finished before the flag was seen)",
                  s["status"] in {"cancelled", "ready", "error"}, s["status"])
            print(f"       final status: {s['status']}")
        else:
            skip("cancel path", f"POST returned {r.status_code}")

    left = sum(f.stat().st_size for f in WORKDIR.rglob("*") if f.is_file())
    print(f"\n[cleanup] WORK_DIR residue: {human(left)}")
    shutil.rmtree(WORKDIR, ignore_errors=True)

    print("\n" + "=" * 72)
    if FAILURES:
        print(f"✗ {len(FAILURES)} FAILURE(S):")
        for f in FAILURES:
            print(f"    - {f}")
    else:
        print("✓ LIVE TEST PASSED")
    if SKIPPED:
        print(f"  ({len(SKIPPED)} skipped: {', '.join(SKIPPED)})")
    print("=" * 72)
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
