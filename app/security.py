"""Auth, SSRF guard and a small in-memory rate limiter."""

from __future__ import annotations

import ipaddress
import secrets
import socket
import time
from collections import defaultdict, deque
from typing import Iterable
from urllib.parse import urlparse

from . import config

TOKEN_COOKIE = "ytdl_token"


class AuthError(Exception):
    pass


class ValidationError(Exception):
    pass


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
def token_is_valid(token: str | None) -> bool:
    if not config.ACCESS_TOKEN:
        return True
    if not token:
        return False
    return secrets.compare_digest(token, config.ACCESS_TOKEN)


def extract_token(request) -> str | None:
    """Look for the token in the Authorization header, query string or cookie."""
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("bearer "):
        return header[7:].strip()

    query = request.query_params.get("token")
    if query:
        return query.strip()

    cookie = request.cookies.get(TOKEN_COOKIE)
    if cookie:
        return cookie.strip()

    # Some clients (and plain <a download> links) can only send custom headers
    # via the X- prefix; accept that too for convenience.
    return (request.headers.get("x-access-token") or "").strip() or None


def require_auth(request) -> None:
    if not config.ACCESS_TOKEN:
        return
    if not token_is_valid(extract_token(request)):
        raise AuthError("unauthorized")


# ---------------------------------------------------------------------------
# Rate limiting (sliding window per client IP)
# ---------------------------------------------------------------------------
class RateLimiter:
    def __init__(self, limit: int, window: int = 3600) -> None:
        self.limit = limit
        self.window = window
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._last_prune = time.monotonic()

    def _prune(self) -> None:
        now = time.monotonic()
        if now - self._last_prune < 60:
            return
        self._last_prune = now
        for key in list(self._hits):
            bucket = self._hits[key]
            while bucket and now - bucket[0] > self.window:
                bucket.popleft()
            if not bucket:
                del self._hits[key]

    def check(self, key: str) -> tuple[bool, int]:
        """Returns (allowed, seconds_until_slot_frees)."""
        if self.limit <= 0:
            return True, 0
        self._prune()
        now = time.monotonic()
        bucket = self._hits[key]
        while bucket and now - bucket[0] > self.window:
            bucket.popleft()
        if len(bucket) >= self.limit:
            return False, max(1, int(self.window - (now - bucket[0])))
        bucket.append(now)
        return True, 0

    def remaining(self, key: str) -> int:
        if self.limit <= 0:
            return -1
        now = time.monotonic()
        bucket = self._hits.get(key)
        if not bucket:
            return self.limit
        while bucket and now - bucket[0] > self.window:
            bucket.popleft()
        return max(0, self.limit - len(bucket))


limiter = RateLimiter(config.RATE_LIMIT_PER_HOUR)


def client_ip(request) -> str:
    if config.TRUST_PROXY_HEADERS:
        # Railway sets X-Real-IP; X-Forwarded-For may hold a chain.
        real = request.headers.get("x-real-ip")
        if real:
            return real.strip()
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
    return (request.client.host if request.client else "unknown") or "unknown"


# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------
def _domain_allowed(host: str) -> bool:
    if config.ALLOW_ANY_SITE:
        return True
    host = host.lower().rstrip(".")
    for domain in config.ALLOWED_DOMAINS:
        allowed = domain.lower().lstrip(".")
        if host == allowed or host.endswith("." + allowed):
            return True
    return False


def _is_public_ip(host: str) -> bool:
    """Resolve and refuse addresses that point inside the cluster / metadata."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return True  # let yt-dlp surface a friendlier DNS error
    for info in infos:
        raw = info[4][0]
        try:
            ip = ipaddress.ip_address(raw.split("%")[0])
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False
    return True


def validate_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        raise ValidationError("URLを入力してください")
    if len(url) > 2000:
        raise ValidationError("URLが長すぎます")

    # Be forgiving: allow "youtu.be/xyz" or a bare video id.
    if not url.lower().startswith(("http://", "https://")):
        if _looks_like_video_id(url):
            url = "https://www.youtube.com/watch?v=" + url
        else:
            url = "https://" + url

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValidationError("http(s) のURLのみ利用できます")

    host = (parsed.hostname or "").strip().rstrip(".")
    if not host:
        raise ValidationError("URLを解析できません")

    if not _domain_allowed(host):
        allowed: Iterable[str] = config.ALLOWED_DOMAINS
        raise ValidationError(
            f"このドメインは許可されていません（許可: {', '.join(allowed)}）"
        )

    if not _is_public_ip(host):
        raise ValidationError("このURLにはアクセスできません")

    return url


def _looks_like_video_id(value: str) -> bool:
    return len(value) == 11 and all(
        c.isalnum() or c in "-_" for c in value
    )
