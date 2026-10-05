"""HTTP-layer checks that run with ZERO third-party packages installed.

fastapi / pydantic / yt_dlp are replaced by tiny stubs, so this file verifies
our own logic -- routing, validation, Range handling and the ephemeral-disk
lifecycle -- without a virtualenv:

    python3 tests/test_http.py

It complements tests/test_app.py (pure helpers). For a true end-to-end run,
install requirements.txt and use `uvicorn app.main:app` (see README).
"""

import os
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

yt = types.ModuleType("yt_dlp"); utils = types.ModuleType("yt_dlp.utils")
class DownloadError(Exception): pass
utils.DownloadError = DownloadError
utils.sanitize_filename = lambda s, restricted=False: s
yt.utils = utils; yt.YoutubeDL = object
sys.modules.update({"yt_dlp": yt, "yt_dlp.utils": utils})

fastapi = types.ModuleType("fastapi")
responses = types.ModuleType("fastapi.responses")
staticfiles = types.ModuleType("fastapi.staticfiles")
fastapi_exceptions = types.ModuleType("fastapi.exceptions")
pydantic = types.ModuleType("pydantic")
starlette = types.ModuleType("starlette")
starlette_exceptions = types.ModuleType("starlette.exceptions")


class RequestValidationError(Exception):
    """Mimics pydantic's error container closely enough for our handler."""

    def __init__(self, errors=(), body=None):
        super().__init__(str(errors))
        self._errors = list(errors)
        self.body = body

    def errors(self):
        return self._errors


class HTTPException(Exception):
    def __init__(self, status_code, detail="", headers=None):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.headers = headers


fastapi_exceptions.RequestValidationError = RequestValidationError
starlette_exceptions.HTTPException = HTTPException
fastapi.exceptions = fastapi_exceptions
fastapi.HTTPException = HTTPException
starlette.exceptions = starlette_exceptions

class Response:
    def __init__(self, content=None, status_code=200, headers=None, media_type=None, **kw):
        self.content = content; self.status_code = status_code
        self.headers = dict(headers or {}); self.media_type = media_type
class HTMLResponse(Response): pass
class JSONResponse(Response): pass
class StreamingResponse(Response): pass
class FileResponse(Response): pass
for n in ("HTMLResponse","JSONResponse","Response","StreamingResponse","FileResponse"):
    setattr(responses, n, globals()[n])

class Request:
    def __init__(self, path="/", query=None, headers=None, cookies=None, scheme="https"):
        self.url = types.SimpleNamespace(path=path, scheme=scheme)
        self.query_params = query or {}; self.headers = headers or {}
        self.cookies = cookies or {}; self.client = types.SimpleNamespace(host="127.0.0.1")
fastapi.Request = Request

ROUTES = []
class FastAPI:
    def __init__(self, **kw): self.kw = kw
    def _dec(self, *a, **k):
        def wrap(fn):
            ROUTES.append((a[0] if a else "?", getattr(fn, "__name__", "?")))
            return fn
        return wrap
    get = post = delete = _dec
    def middleware(self, kind): return self._dec(kind)
    def exception_handler(self, exc): return self._dec(getattr(exc, "__name__", str(exc)))
    def mount(self, path, app, name=None): ROUTES.append(("MOUNT", path))
fastapi.FastAPI = FastAPI
staticfiles.StaticFiles = lambda **kw: types.SimpleNamespace(**kw)

class BaseModel:
    def __init__(self, **kw):
        for k, v in kw.items(): setattr(self, k, v)
def Field(default=None, **kw): return default
pydantic.BaseModel = BaseModel; pydantic.Field = Field

sys.modules.update({
    "fastapi": fastapi,
    "fastapi.responses": responses,
    "fastapi.staticfiles": staticfiles,
    "fastapi.exceptions": fastapi_exceptions,
    "pydantic": pydantic,
    "starlette": starlette,
    "starlette.exceptions": starlette_exceptions,
})

import app.main as m
print("imported app.main OK")
for r in ROUTES: print("   route:", r)

tmp = tempfile.mkdtemp()
p = Path(tmp) / "動画 title [abc].mp4"
data = bytes(range(256)) * 40
p.write_bytes(data)

assert b"".join(m.file_reader(p, 0, len(data))) == data
print("stream full OK")
assert b"".join(m.file_reader(p, 100, 200)) == data[100:300]
print("stream range OK")

calls = []
list(m.file_reader(p, 0, len(data), on_complete=lambda: calls.append("full")))
assert calls == ["full"], calls
# contract: on_complete == "requested range fully delivered"
list(m.file_reader(p, 0, 10, on_complete=lambda: calls.append("range")))
assert calls == ["full", "range"], calls
# abandoned mid-stream -> must NOT fire
gen = m.file_reader(p, 0, len(data), on_complete=lambda: calls.append("abandoned"))
next(gen); gen.close()
assert calls == ["full", "range"], calls
print("on_complete semantics OK (fires only on complete delivery)")

# handler smoke tests (call the route functions directly)
import asyncio
async def go():
    cfg = await m.api_config(Request())
    assert cfg.status_code == 200 and "kinds" in cfg.content
    st = await m.api_stats(Request())
    assert st.status_code == 200
    hc = await m.health()
    assert hc["status"] == "ok"
    # unknown job
    r = await m.job_status("nope", Request())
    assert r.status_code == 404, r.status_code
    r = await m.stream_job("nope", Request())
    assert r.status_code == 404
    r = await m.cancel_job("nope", Request())
    assert r.status_code == 404
    # create a job (no network: run_job will fail on yt_dlp stub, that is fine)
    payload = m.JobCreate(url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", kind="mp4", height=720, bitrate="192")
    r = await m.create_job(payload, Request(headers={"x-real-ip": "203.0.113.5"}))
    assert r.status_code == 202, (r.status_code, r.content)
    jid = r.content["id"]
    # bad url
    payload = m.JobCreate(url="https://evil.example/x", kind="mp4")
    try:
        await m.create_job(payload, Request(headers={"x-real-ip": "203.0.113.6"}))
        raise AssertionError("should have raised ValidationError")
    except Exception as e:
        assert type(e).__name__ == "ValidationError", type(e).__name__
    # bad kind
    payload = m.JobCreate(url="https://youtu.be/abcdefghijk", kind="exe")
    try:
        await m.create_job(payload, Request(headers={"x-real-ip": "203.0.113.7"}))
        raise AssertionError("should have raised ValidationError")
    except Exception as e:
        assert type(e).__name__ == "ValidationError"

    # disk guard: pretend the ephemeral volume is nearly full -> 507
    from app.jobs import store as _store
    real_disk_usage = _store.disk_usage
    _store.disk_usage = lambda: {"jobs": 0, "bytes_used": 0, "bytes_free": 1024}
    try:
        r = await m.create_job(
            m.JobCreate(url="https://youtu.be/aaaaaaaaaaa", kind="mp4"),
            Request(headers={"x-real-ip": "203.0.113.30"}))
        assert r.status_code == 507, r.status_code
        assert r.content["error"] == "disk_full"
        print("disk-full guard OK (507)")
    finally:
        _store.disk_usage = real_disk_usage

    # rate limit: same IP twice with a limit of 1 -> 429 + Retry-After
    from app import security as _sec
    old_limit, old_hits = _sec.limiter.limit, dict(_sec.limiter._hits)
    _sec.limiter.limit = 1
    _sec.limiter._hits.clear()
    try:
        ok = m.JobCreate(url="https://youtu.be/aaaaaaaaaaa", kind="mp4")
        r1 = await m.create_job(ok, Request(headers={"x-real-ip": "198.51.100.1"}))
        assert r1.status_code == 202, r1.status_code
        r2 = await m.create_job(ok, Request(headers={"x-real-ip": "198.51.100.1"}))
        assert r2.status_code == 429, r2.status_code
        assert r2.content["error"] == "rate_limited"
        assert r2.headers["Retry-After"].isdigit()
        r3 = await m.create_job(ok, Request(headers={"x-real-ip": "198.51.100.2"}))
        assert r3.status_code == 202, "other IPs must not be affected"
        print("rate limit OK (429 + Retry-After, per IP)")
    finally:
        _sec.limiter.limit = old_limit
        _sec.limiter._hits.clear()
        _sec.limiter._hits.update(old_hits)

    # token gate: every transport the UI/CLI might use
    from app import config as _cfg
    _cfg.ACCESS_TOKEN = "letmein"
    try:
        for req in (Request(headers={"authorization": "Bearer letmein"}),
                    Request(query={"token": "letmein"}),
                    Request(cookies={"ytdl_token": "letmein"}),
                    Request(headers={"x-access-token": "letmein"})):
            _sec.require_auth(req)
        for bad in (Request(), Request(headers={"authorization": "Bearer nope"}),
                    Request(query={"token": ""})):
            try:
                _sec.require_auth(bad)
                raise AssertionError("require_auth should have rejected this request")
            except _sec.AuthError:
                pass
        # and the route itself must propagate the error (the real app turns it
        # into a 401 through @app.exception_handler)
        try:
            await m.api_config(Request())
            raise AssertionError("api_config should reject an unauthenticated call")
        except _sec.AuthError:
            pass
        print("token gate OK (header / query / cookie / x-access-token)")
    finally:
        _cfg.ACCESS_TOKEN = ""
    # --- stream a READY job -------------------------------------------------
    import time as _time
    from app.jobs import store, STATUS_READY

    def make_ready(jid, payload=data, name="動画 title [abc].mp4"):
        """Mirror production: the file lives inside job.workdir."""
        job = store.get(jid)
        job.workdir.mkdir(parents=True, exist_ok=True)
        target = job.workdir / name
        target.write_bytes(payload)
        job.status = STATUS_READY
        job.path = str(target); job.filename = target.name
        job.filesize = len(payload)
        job.mime = "video/mp4"; job.ready_at = _time.time()
        return job, target

    job, served = make_ready(jid)

    # unsatisfiable range -> 416
    r = await m.stream_job(jid, Request(headers={"range": f"bytes={len(data)+5}-"}))
    assert r.status_code == 416, r.status_code
    print("416 OK")

    # partial range -> 206, file kept
    r = await m.stream_job(jid, Request(headers={"range": "bytes=0-99"}))
    assert r.status_code == 206, r.status_code
    assert r.headers["Content-Range"] == f"bytes 0-99/{len(data)}"
    assert r.headers["Content-Length"] == "100"
    assert b"".join(r.content) == data[:100]
    assert served.exists(), "partial download must NOT delete the file"
    print("206 range OK (file retained)")

    # suffix range -> last 200 bytes
    r = await m.stream_job(jid, Request(headers={"range": "bytes=-200"}))
    assert r.status_code == 206 and b"".join(r.content) == data[-200:]
    print("suffix range OK")

    # full delivery -> 200 + ephemeral file reclaimed
    r = await m.stream_job(jid, Request())
    assert r.status_code == 200, r.status_code
    assert r.headers["Content-Length"] == str(len(data))
    assert r.headers["Accept-Ranges"] == "bytes"
    assert "filename*=UTF-8''" in r.headers["Content-Disposition"]
    assert b"".join(r.content) == data
    print("200 full OK ->", r.headers["Content-Disposition"][:64], "...")

    job = store.get(jid)
    assert job.status == "expired", job.status
    assert not served.exists(), "file must be deleted after a complete download"
    assert not job.workdir.exists(), "workdir must be reclaimed"
    r = await m.stream_job(jid, Request())
    assert r.status_code == 410, r.status_code
    print("delete-after-download OK (job expired, 410 on re-request)")

    # Range that covers the entire file also counts as full delivery
    job2id = (await m.create_job(
        m.JobCreate(url="https://youtu.be/aaaaaaaaaaa", kind="mp3", bitrate="320"),
        Request(headers={"x-real-ip": "203.0.113.20"}))).content["id"]
    _, served2 = make_ready(job2id, name="audio.mp3")
    r = await m.stream_job(job2id, Request(headers={"range": "bytes=0-"}))
    assert r.status_code == 206 and r.headers["Content-Length"] == str(len(data))
    assert b"".join(r.content) == data
    assert not served2.exists(), "bytes=0- is a full delivery"
    print("full-range delivery reclaimed disk OK")

# ---- error-envelope normalisation -----------------------------------------
h = m._request_validation_handler
r = asyncio.run(h(None, RequestValidationError(
    [{"loc": ("body", "url"), "msg": "String should have at least 1 character"}])))
assert r.status_code == 400, r.status_code
assert r.content["error"] == "invalid_request"
assert isinstance(r.content["detail"], str), "detail must be a string, not a list"
assert "url" in r.content["detail"], r.content["detail"]
print("422 -> 400 normalisation OK:", r.content["detail"])

r = asyncio.run(m._http_exception_handler(None, HTTPException(404, "Not Found")))
assert r.status_code == 404 and r.content["error"] == "not_found", r.content
r = asyncio.run(m._http_exception_handler(None, HTTPException(405, "Method Not Allowed")))
assert r.content["error"] == "method_not_allowed", r.content
r = asyncio.run(m._http_exception_handler(None, HTTPException(418, "teapot")))
assert r.content["error"] == "error", r.content
print("HTTP error slugs OK")

asyncio.run(go())
print("ALL STUB CHECKS PASSED")
