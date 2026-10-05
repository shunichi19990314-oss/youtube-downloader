# syntax=docker/dockerfile:1
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DEBIAN_FRONTEND=noninteractive

# ffmpeg  : merging video+audio, MP3 encoding, m4a remuxing
# tini    : proper PID 1 signal handling (fast, clean shutdowns on Railway)
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ffmpeg \
      ca-certificates \
      tini \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies first -> better layer caching.
# `yt-dlp[default]` brings yt-dlp-ejs (the JS challenge solvers YouTube needs),
# `deno` puts the required JavaScript runtime on PATH.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
 && python -c "from yt_dlp.version import __version__ as v; import deno; print('yt-dlp', v); print('deno ->', deno.find_deno_bin())" \
 && deno --version \
 && ffmpeg -hide_banner -version

COPY app ./app

# DENO_DIR / XDG_CACHE_HOME: Deno (which yt-dlp uses to solve YouTube's JS
# challenge) needs a writable cache dir. /tmp is always writable, HOME may not be.
ENV PORT=8080 \
    WORK_DIR=/tmp/ytdl \
    MAX_FILE_MB=300 \
    MAX_CONCURRENT_DOWNLOADS=1 \
    TRUST_PROXY_HEADERS=true \
    DENO_DIR=/tmp/.deno \
    XDG_CACHE_HOME=/tmp/.cache

RUN mkdir -p /tmp/ytdl /tmp/.deno /tmp/.cache \
 && chmod 1777 /tmp/ytdl /tmp/.deno /tmp/.cache

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
  CMD python -c 'import os,urllib.request; urllib.request.urlopen("http://127.0.0.1:%s/health" % os.environ.get("PORT","8080"), timeout=4)' || exit 1

ENTRYPOINT ["/usr/bin/tini", "--"]
# Single worker on purpose: the job store lives in process memory.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1 --log-level info"]
