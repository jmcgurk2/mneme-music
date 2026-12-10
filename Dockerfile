FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    MNEME_DATA_DIR=/data MNEME_MUSIC_DIR=/music

# Chromium on a virtual screen and ffmpeg: Maestro draws its TV page and streams it to Apple TVs as video.
RUN apt-get update && apt-get install -y --no-install-recommends chromium xvfb xauth ffmpeg fonts-inter fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 mneme
WORKDIR /app

COPY pyproject.toml README.md ./
COPY mneme ./mneme
RUN pip install --no-cache-dir . && chmod -R a+rX /app && mkdir -p /data && chown mneme:mneme /data

USER mneme
VOLUME ["/data"]
EXPOSE 8770

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8770/health', timeout=4).status == 200 else 1)"

CMD ["python", "-m", "mneme.main"]
