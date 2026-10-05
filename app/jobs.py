"""In-memory job store.

State is intentionally kept in process memory: Railway's filesystem is
ephemeral and files are streamed out then deleted, so there is nothing worth
persisting. Consequence: run exactly ONE replica / one uvicorn worker.
"""

from __future__ import annotations

import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from . import config

STATUS_QUEUED = "queued"
STATUS_METADATA = "metadata"
STATUS_DOWNLOADING = "downloading"
STATUS_PROCESSING = "processing"
STATUS_READY = "ready"
STATUS_ERROR = "error"
STATUS_CANCELLED = "cancelled"
STATUS_EXPIRED = "expired"

TERMINAL = {STATUS_READY, STATUS_ERROR, STATUS_CANCELLED, STATUS_EXPIRED}
ACTIVE = {STATUS_QUEUED, STATUS_METADATA, STATUS_DOWNLOADING, STATUS_PROCESSING}


@dataclass
class Job:
    id: str
    url: str
    kind: str
    height: int = 0
    bitrate: str = "192"
    ip: str = ""
    status: str = STATUS_QUEUED
    progress: float = 0.0
    speed: float = 0.0          # bytes/sec
    eta: Optional[int] = None   # seconds
    stage: str = "待機中"
    title: str = ""
    uploader: str = ""
    duration: Optional[float] = None
    thumbnail: str = ""
    video_id: str = ""
    filesize: Optional[int] = None
    est_size: Optional[int] = None
    path: Optional[str] = None
    filename: str = ""
    mime: str = "application/octet-stream"
    error: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    ready_at: Optional[float] = None
    downloaded_bytes: int = 0
    cancel_requested: bool = False
    abort_reason: str = ""
    workdir: Optional[Path] = None

    def touch(self) -> None:
        self.updated_at = time.time()

    def snapshot(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "kind": self.kind,
            "height": self.height,
            "bitrate": self.bitrate,
            "status": self.status,
            "progress": round(self.progress, 3),
            "speed": round(self.speed, 1),
            "eta": self.eta,
            "stage": self.stage,
            "title": self.title,
            "uploader": self.uploader,
            "duration": self.duration,
            "thumbnail": self.thumbnail,
            "video_id": self.video_id,
            "filesize": self.filesize,
            "est_size": self.est_size,
            "downloaded_bytes": self.downloaded_bytes,
            "filename": self.filename,
            "mime": self.mime,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "ready_at": self.ready_at,
            "expires_in": self.expires_in(),
            "download_url": f"/api/jobs/{self.id}/stream" if self.status == STATUS_READY else None,
        }

    def expires_in(self) -> Optional[int]:
        if self.status != STATUS_READY or not self.ready_at:
            return None
        left = config.FILE_TTL_SEC - (time.time() - self.ready_at)
        return max(0, int(left))


class JobStore:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    # -- basic ops ---------------------------------------------------------
    def create(self, url: str, kind: str, height: int, bitrate: str, ip: str) -> Job:
        job_id = uuid.uuid4().hex[:16]
        job = Job(
            id=job_id,
            url=url,
            kind=kind,
            height=height,
            bitrate=bitrate,
            ip=ip,
            workdir=config.WORK_DIR / job_id,
        )
        with self._lock:
            self._jobs[job.id] = job
        return job

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(job_id)

    def remove(self, job_id: str) -> None:
        job = self.get(job_id)
        if job:
            delete_workdir(job)
        with self._lock:
            self._jobs.pop(job_id, None)

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values() if j.status in ACTIVE)

    def queued_count(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values() if j.status == STATUS_QUEUED)

    def recent(self, ip: str | None = None, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            jobs = list(self._jobs.values())
        jobs.sort(key=lambda j: j.created_at, reverse=True)
        if ip:
            jobs = [j for j in jobs if j.ip == ip]
        return [j.snapshot() for j in jobs[:limit]]

    # -- lifecycle ---------------------------------------------------------
    def request_cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if not job:
            return False
        if job.status in ACTIVE:
            job.cancel_requested = True
            job.stage = "キャンセル要求を送信しました"
            job.touch()
        else:
            self._purge(job)
        return True

    def _purge(self, job: Job) -> None:
        delete_workdir(job)
        job.path = None
        job.filesize = None
        if job.status == STATUS_READY:
            job.status = STATUS_EXPIRED
            job.stage = "ファイルは削除されました"
        job.touch()

    def purge_expired(self) -> int:
        """Delete stale files/jobs. Returns the number of jobs touched."""
        now = time.time()
        touched = 0
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            if job.status == STATUS_READY and job.ready_at:
                if now - job.ready_at > config.FILE_TTL_SEC:
                    self._purge(job)
                    touched += 1
            elif job.status in TERMINAL:
                if now - job.updated_at > config.JOB_TTL_SEC:
                    self._purge(job)
                    with self._lock:
                        self._jobs.pop(job.id, None)
                    touched += 1
            elif job.status in ACTIVE:
                # Abandoned/never-updated jobs (e.g. worker died) must not
                # squat on disk forever.
                if now - job.updated_at > config.DOWNLOAD_TIMEOUT_SEC + 60:
                    job.status = STATUS_ERROR
                    job.error = "タイムアウトしました。もう一度お試しください。"
                    self._purge(job)
                    touched += 1
        return touched

    def mark_downloaded(self, job: Job) -> None:
        """Called after a full stream; frees disk immediately."""
        if config.DELETE_AFTER_DOWNLOAD:
            self._purge(job)

    def disk_usage(self) -> dict[str, Any]:
        with self._lock:
            jobs = list(self._jobs.values())
        used = 0
        for job in jobs:
            if job.path:
                try:
                    used += Path(job.path).stat().st_size
                except OSError:
                    pass
        # Fall back up the tree so the "disk full" guard never silently
        # disables itself just because WORK_DIR has not been created yet.
        free: Optional[int] = None
        for candidate in (config.WORK_DIR, config.WORK_DIR.parent, Path("/tmp"), Path("/")):
            try:
                free = shutil.disk_usage(candidate).free
                break
            except OSError:
                continue
        return {"jobs": len(jobs), "bytes_used": used, "bytes_free": free}


def delete_workdir(job: Job) -> None:
    if job.workdir and job.workdir.exists():
        shutil.rmtree(job.workdir, ignore_errors=True)


store = JobStore()
