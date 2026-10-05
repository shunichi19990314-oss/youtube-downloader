"""FastAPI application: job API + static single-page UI.

Railway notes
-------------
* Binds 0.0.0.0:$PORT (Railway injects PORT).
* All long work happens in background tasks; HTTP requests stay short so we
  never hit Railway's edge limits (5 min idle / 15 min hard cap).
* State lives in process memory -> run exactly 1 replica / 1 uvicorn worker.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import mimetypes
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import config, security
from .downloader import run_job
from .jobs import STATUS_EXPIRED, STATUS_READY, Job, store
from .util import content_disposition, human_size, parse_range


def _configure_logging() -> None:
    """Make sure app + yt-dlp messages reach Railway's log stream."""
    level = logging.DEBUG if config.DEBUG else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if config.DEBUG:
        for noisy in ("asyncio", "httpx", "hpack"):
            logging.getLogger(noisy).setLevel(logging.INFO)


_configure_logging()
log = logging.getLogger("ytdl")
BASE_DIR = Path(__file__).resolve().parent
TEMPLATE = BASE_DIR / "templates" / "index.html"
CHUNK_SIZE = 512 * 1024

_background_tasks: set[asyncio.Task] = set()


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    config.WORK_DIR.mkdir(parents=True, exist_ok=True)
    cleanup = asyncio.create_task(_cleanup_loop(), name="cleanup")
    log.info("yt-dlp downloader ready | %s", config.describe())
    try:
        yield
    finally:
        cleanup.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cleanup
        for job_id in [j["id"] for j in store.recent(limit=1000)]:
            job = store.get(job_id)
            if job:
                job.cancel_requested = True


async def _cleanup_loop() -> None:
    while True:
        try:
            await asyncio.sleep(config.CLEANUP_INTERVAL_SEC)
            removed = store.purge_expired()
            if removed:
                log.info("cleanup: purged %d job(s)", removed)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("cleanup loop error")


app = FastAPI(
    title=config.APP_NAME,
    version=config.VERSION,
    docs_url="/api/docs",
    redoc_url=None,
    openapi_url="/api/openapi.json",
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# Auth middleware
# ---------------------------------------------------------------------------
OPEN_PATHS = {"/health", "/favicon.ico"}


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if not config.ACCESS_TOKEN or path in OPEN_PATHS or path.startswith("/static"):
        return await call_next(request)

    token = security.extract_token(request)
    if security.token_is_valid(token):
        response = await call_next(request)
        # Remember a ?token= login so plain <a download> links keep working.
        if (
            request.query_params.get("token") == config.ACCESS_TOKEN
            and not request.cookies.get(security.TOKEN_COOKIE)
        ):
            response.set_cookie(
                security.TOKEN_COOKIE,
                config.ACCESS_TOKEN,
                max_age=60 * 60 * 24 * 7,
                httponly=True,
                samesite="lax",
                secure=request.url.scheme == "https",
                path="/",
            )
        return response

    if path.startswith("/api/"):
        return JSONResponse(
            {"error": "unauthorized", "detail": "アクセストークンが不正です"}, status_code=401
        )
    return HTMLResponse(_login_page(), status_code=401)


def _login_page() -> str:
    return """<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Access token required</title>
<style>
 body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0d12;
      color:#e6e8ee;font:16px/1.6 system-ui,-apple-system,"Hiragino Sans","Noto Sans JP",sans-serif}
 form{width:min(92vw,380px);padding:28px;border:1px solid #232838;border-radius:14px;background:#12151d}
 h1{font-size:18px;margin:0 0 6px}p{margin:0 0 18px;color:#9aa3b5;font-size:14px}
 input{width:100%;box-sizing:border-box;padding:11px 12px;border-radius:9px;border:1px solid #2b3145;
       background:#0b0d12;color:#e6e8ee;font-size:15px}
 button{width:100%;margin-top:14px;padding:11px;border:0;border-radius:9px;background:#ff3b52;
        color:#fff;font-size:15px;font-weight:600;cursor:pointer}
</style></head><body>
<form method="get" action="/">
 <h1>アクセストークンが必要です</h1>
 <p>このインスタンスは ACCESS_TOKEN で保護されています。</p>
 <input type="password" name="token" placeholder="token" autofocus required>
 <button type="submit">入場</button>
</form></body></html>"""


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
class JobCreate(BaseModel):
    url: str = Field(..., min_length=1, max_length=2000)
    kind: str = "mp4"
    height: int = config.MAX_HEIGHT_DEFAULT
    bitrate: str = "192"


# ---------------------------------------------------------------------------
# Pages & meta
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse(TEMPLATE.read_text(encoding="utf-8"))


APP_START = time.time()


@app.get("/health")
async def health() -> dict[str, Any]:
    usage = store.disk_usage()
    return {
        "status": "ok",
        "active_jobs": store.active_count(),
        "queued_jobs": store.queued_count(),
        "bytes_used": usage["bytes_used"],
        "bytes_free": usage["bytes_free"],
        "uptime_sec": int(time.time() - APP_START),
    }


@app.get("/api/config")
async def api_config(request: Request) -> JSONResponse:
    security.require_auth(request)
    return JSONResponse(config.public_config())


@app.get("/api/stats")
async def api_stats(request: Request) -> JSONResponse:
    security.require_auth(request)
    usage = store.disk_usage()
    return JSONResponse(
        {
            "version": config.VERSION,
            "active_jobs": store.active_count(),
            "queued_jobs": store.queued_count(),
            "max_concurrent": config.MAX_CONCURRENT_DOWNLOADS,
            "disk": {
                "used": usage["bytes_used"],
                "used_human": human_size(usage["bytes_used"]),
                "free": usage["bytes_free"],
                "free_human": human_size(usage["bytes_free"]),
            },
            "rate_limit_remaining": security.limiter.remaining(
                security.client_ip(request)
            ),
        }
    )


@app.exception_handler(security.AuthError)
async def _auth_error_handler(request: Request, exc: security.AuthError):
    return JSONResponse(
        {"error": "unauthorized", "detail": "アクセストークンが不正です"}, status_code=401
    )


@app.exception_handler(security.ValidationError)
async def _validation_error_handler(request: Request, exc: security.ValidationError):
    return JSONResponse({"error": "invalid_request", "detail": str(exc)}, status_code=400)


@app.exception_handler(RequestValidationError)
async def _request_validation_handler(request: Request, exc: RequestValidationError):
    """Normalise Pydantic's 422 into our 400 envelope.

    Without this the browser shows "[object Object]" because FastAPI returns
    `detail` as a list of error objects instead of a string.
    """
    errors = exc.errors()
    first = errors[0] if errors else {}
    loc = ".".join(str(p) for p in first.get("loc", ()) if p not in ("body", "query"))
    msg = first.get("msg", "リクエストが不正です")
    detail = f"{loc}: {msg}" if loc else msg
    return JSONResponse(
        {"error": "invalid_request", "detail": detail, "errors": errors}, status_code=400
    )


_HTTP_SLUGS = {
    400: "invalid_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    410: "expired",
    429: "rate_limited",
    500: "internal_error",
    503: "busy",
}


@app.exception_handler(StarletteHTTPException)
async def _http_exception_handler(request: Request, exc: StarletteHTTPException):
    """Keep one consistent JSON error shape for every status code."""
    detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    return JSONResponse(
        {"error": _HTTP_SLUGS.get(exc.status_code, "error"), "detail": detail},
        status_code=exc.status_code,
        headers=getattr(exc, "headers", None),
    )


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------
@app.post("/api/jobs", status_code=202)
async def create_job(payload: JobCreate, request: Request) -> JSONResponse:
    security.require_auth(request)

    ip = security.client_ip(request)
    allowed, retry_after = security.limiter.check(ip)
    if not allowed:
        return JSONResponse(
            {
                "error": "rate_limited",
                "detail": f"リクエストが多すぎます。{retry_after // 60 + 1}分後に再試行してください。",
                "retry_after": retry_after,
            },
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )

    if store.queued_count() >= config.MAX_QUEUED_JOBS:
        return JSONResponse(
            {"error": "busy", "detail": "サーバーが混雑しています。少し待ってから再試行してください。"},
            status_code=503,
        )

    kind = payload.kind.strip().lower()
    if kind not in config.KINDS:
        raise security.ValidationError(f"未知の形式です: {kind}")

    url = security.validate_url(payload.url)

    height = _clamp_height(payload.height)
    bitrate = payload.bitrate if payload.bitrate in config.AUDIO_BITRATES else "192"

    usage = store.disk_usage()
    # Merging needs roughly 2x the final size; keep a margin on top of that.
    headroom = int(config.MAX_FILE_BYTES * 2.5)
    if usage["bytes_free"] is not None and usage["bytes_free"] < headroom:
        return JSONResponse(
            {
                "error": "disk_full",
                "detail": "一時ストレージの空きが足りません。少し待ってから再試行してください。",
            },
            status_code=507,
        )

    job = store.create(url=url, kind=kind, height=height, bitrate=bitrate, ip=ip)
    task = asyncio.create_task(run_job(job), name=f"job-{job.id}")
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

    return JSONResponse(job.snapshot(), status_code=202)


def _clamp_height(value: int) -> int:
    heights = sorted(config.ALLOWED_HEIGHTS, reverse=True)
    for h in heights:
        if value >= h:
            return h
    return heights[-1]


@app.get("/api/jobs")
async def list_jobs(request: Request) -> JSONResponse:
    security.require_auth(request)
    return JSONResponse({"jobs": store.recent(security.client_ip(request), limit=20)})


@app.get("/api/jobs/{job_id}")
async def job_status(job_id: str, request: Request) -> JSONResponse:
    security.require_auth(request)
    job = store.get(job_id)
    if not job:
        return JSONResponse({"error": "not_found", "detail": "ジョブが見つかりません"}, status_code=404)
    return JSONResponse(job.snapshot())


@app.delete("/api/jobs/{job_id}")
async def cancel_job(job_id: str, request: Request) -> JSONResponse:
    security.require_auth(request)
    job = store.get(job_id)
    if not job:
        return JSONResponse({"error": "not_found", "detail": "ジョブが見つかりません"}, status_code=404)
    store.request_cancel(job_id)
    return JSONResponse(job.snapshot())


# ---------------------------------------------------------------------------
# Streaming download (HTTP Range aware, deleted after delivery)
# ---------------------------------------------------------------------------
@app.get("/api/jobs/{job_id}/stream")
async def stream_job(job_id: str, request: Request) -> Response:
    security.require_auth(request)
    job = store.get(job_id)
    if not job:
        return JSONResponse({"error": "not_found", "detail": "ジョブが見つかりません"}, status_code=404)
    if job.status == STATUS_EXPIRED:
        return JSONResponse(
            {"error": "expired", "detail": "ファイルの有効期限が切れました。再度生成してください。"},
            status_code=410,
        )
    if job.status != STATUS_READY:
        return JSONResponse(
            {"error": "not_ready", "detail": f"まだ準備中です（{job.status}）"}, status_code=409
        )

    path = Path(job.path) if job.path else None
    if not path or not path.exists():
        job.status = STATUS_EXPIRED
        job.path = None
        job.stage = "ファイルは削除されました"
        job.touch()
        return JSONResponse(
            {"error": "expired", "detail": "ファイルの有効期限が切れました。再度生成してください。"},
            status_code=410,
        )

    size = path.stat().st_size
    start, end = 0, size - 1
    status_code = 200

    range_header = request.headers.get("range")
    if range_header:
        parsed = parse_range(range_header, size)
        if parsed is None:
            return Response(
                status_code=416, headers={"Content-Range": f"bytes */{size}"}
            )
        start, end = parsed
        status_code = 206

    length = end - start + 1
    full_delivery = status_code == 200 or length == size
    headers = {
        "Content-Length": str(length),
        "Accept-Ranges": "bytes",
        "Content-Disposition": content_disposition(job.filename or path.name),
        "Cache-Control": "private, no-store, max-age=0",
        "X-Accel-Buffering": "no",
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    return StreamingResponse(
        file_reader(path, start, length, on_complete=_release(job, full_delivery)),
        status_code=status_code,
        media_type=job.mime or mimetypes.guess_type(path.name)[0] or "application/octet-stream",
        headers=headers,
    )


def _release(job: Job, full_delivery: bool):
    """Free ephemeral disk, but only when the whole file reached the client."""

    def _done() -> None:
        if full_delivery:
            store.mark_downloaded(job)

    return _done


def file_reader(path: Path, start: int, length: int, on_complete=None):
    """Yield ``length`` bytes starting at ``start``.

    ``on_complete`` fires once every requested byte has been handed to the
    client. It does NOT mean "whole file" -- the caller decides that via
    ``full_delivery`` (see ``_release``). A mid-stream disconnect closes the
    generator early, so nothing is deleted and the TTL sweeper takes over.
    """

    def _iter():
        remaining = length
        fully_sent = False
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                while remaining > 0:
                    chunk = fh.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk
                # Reached only when the consumer asked for one more item
                # after the final chunk, i.e. everything really went out.
                # A close()/GeneratorExit at the last yield skips this.
                fully_sent = remaining == 0
        finally:
            if fully_sent and on_complete is not None:
                try:
                    on_complete()
                except Exception:  # noqa: BLE001
                    log.exception("post-download cleanup failed")

    return _iter()


app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
