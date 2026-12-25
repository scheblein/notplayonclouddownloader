FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/scheblein/notplayonclouddownloader" \
      org.opencontainers.image.description="Headless PlayOn Cloud Downloader"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APPDATA_DIR=/appdata \
    VIDEOS_DIR=/videos \
    TZ=UTC

RUN apt-get update && \
    apt-get install -y --no-install-recommends ca-certificates tzdata && \
    rm -rf /var/lib/apt/lists/* && \
    mkdir -p /app /appdata /videos

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY playon_downloader ./playon_downloader

VOLUME ["/appdata", "/videos"]

ENTRYPOINT ["python", "-m", "playon_downloader"]
