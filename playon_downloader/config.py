"""Container configuration and PlayOn download window helpers."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# Official PlayOn Cloud Downloader v1.0.0.3 constants
HOURS_BACK = 72
POLL_INTERVAL_SECONDS = 300
MIN_FREE_BYTES = 1024 ** 3  # 1 GiB


@dataclass(frozen=True)
class Config:
    appdata_dir: Path
    videos_dir: Path

    @property
    def token_path(self) -> Path:
        return self.appdata_dir / "token"

    @property
    def cfg_path(self) -> Path:
        return self.appdata_dir / "poc-downloader.cfg"

    @property
    def log_path(self) -> Path:
        return self.appdata_dir / "poc-downloader.log"

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            appdata_dir=Path(os.environ.get("APPDATA_DIR", "/appdata")),
            videos_dir=Path(os.environ.get("VIDEOS_DIR", "/videos")),
        )


def is_within_download_window(
    start_hour: int,
    end_hour: int,
    now: datetime | None = None,
) -> bool:
    """Return True if the current local hour falls inside [start_hour, end_hour).

    Supports:
      - Full day: start_hour == end_hour, or (start_hour == 0 and end_hour == 24)
      - Daytime window: e.g. start=2, end=7 -> 02:00..06:59
      - Overnight window: e.g. start=22, end=6 -> 22:00..23:59 and 00:00..05:59
    """
    if start_hour == end_hour or (start_hour == 0 and end_hour == 24):
        return True

    hour = (now or datetime.now()).hour
    start = start_hour % 24
    end = end_hour % 24

    if start < end:
        return start <= hour < end
    return hour >= start or hour < end
