"""PlayOn-compatible token and poc-downloader.cfg persistence."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

# Official PlayOn Cloud Downloader v1.0.0.3 poc-downloader.cfg defaults
DEFAULT_START_HOUR = 2
DEFAULT_END_HOUR = 7
DEFAULT_DOWNLOADS_ENABLED = True
DEFAULT_BLOCK_SLEEP = False


@dataclass
class DownloaderCfg:
    """Represents PlayOn's poc-downloader.cfg file."""

    start_hour: int = DEFAULT_START_HOUR
    end_hour: int = DEFAULT_END_HOUR
    downloads_enabled: bool = DEFAULT_DOWNLOADS_ENABLED
    block_sleep: bool = DEFAULT_BLOCK_SLEEP
    rids: list[str] = field(default_factory=list)

    def to_text(self) -> str:
        rids_csv = ",".join(self.rids)
        return (
            f"startHour={self.start_hour}\n"
            f"endHour={self.end_hour}\n"
            f"downloadsEnabled={'true' if self.downloads_enabled else 'false'}\n"
            f"blockSleep={'true' if self.block_sleep else 'false'}\n"
            f"rids={rids_csv}\n"
        )


def _parse_bool(value: str, default: bool) -> bool:
    low = value.strip().lower()
    if low == "true":
        return True
    if low == "false":
        return False
    return default


class StateStore:
    """Manages PlayOn's `token` and `poc-downloader.cfg` files."""

    def __init__(self, token_path: Path, cfg_path: Path) -> None:
        self.token_path = token_path
        self.cfg_path = cfg_path
        self.cfg = DownloaderCfg()
        self.ensure_cfg_exists()
        self.reload_cfg()

    def _ensure_parent(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)

    # ---- Auth token ----

    def load_auth_token(self) -> str | None:
        if not self.token_path.exists():
            return None
        token = self.token_path.read_text(encoding="utf-8").strip()
        return token or None

    def delete_auth_token(self) -> None:
        try:
            self.token_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not delete token file %s: %s", self.token_path, exc)

    # ---- poc-downloader.cfg ----

    def ensure_cfg_exists(self) -> None:
        if not self.cfg_path.exists():
            self._write_cfg(DownloaderCfg())

    def reload_cfg(self) -> DownloaderCfg:
        """Read poc-downloader.cfg from disk (picks up live edits on /appdata volume)."""
        if not self.cfg_path.exists():
            self.cfg = DownloaderCfg()
            self._write_cfg(self.cfg)
            return self.cfg

        parsed = DownloaderCfg()
        try:
            for raw_line in self.cfg_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                if key == "startHour":
                    try:
                        parsed.start_hour = int(val)
                    except ValueError:
                        logger.warning("Invalid startHour in %s: %r", self.cfg_path, val)
                elif key == "endHour":
                    try:
                        parsed.end_hour = int(val)
                    except ValueError:
                        logger.warning("Invalid endHour in %s: %r", self.cfg_path, val)
                elif key == "downloadsEnabled":
                    parsed.downloads_enabled = _parse_bool(val, DEFAULT_DOWNLOADS_ENABLED)
                elif key == "blockSleep":
                    parsed.block_sleep = _parse_bool(val, DEFAULT_BLOCK_SLEEP)
                elif key == "rids":
                    seen: set[str] = set()
                    rids: list[str] = []
                    for item in val.split(","):
                        rid = item.strip()
                        if rid and rid not in seen:
                            seen.add(rid)
                            rids.append(rid)
                    parsed.rids = rids
        except OSError as exc:
            logger.warning("Failed to read %s: %s", self.cfg_path, exc)

        self.cfg = parsed
        return self.cfg

    def _write_cfg(self, cfg: DownloaderCfg) -> None:
        self._ensure_parent(self.cfg_path)
        tmp = self.cfg_path.with_suffix(".cfg.tmp")
        tmp.write_text(cfg.to_text(), encoding="utf-8")
        os.replace(tmp, self.cfg_path)

    def is_downloaded(self, recording_id: str | int) -> bool:
        return str(recording_id) in self.cfg.rids

    def mark_downloaded(self, recording_id: str | int) -> None:
        rid = str(recording_id)
        if rid not in self.cfg.rids:
            # Reload first so we don't clobber any manual edits to startHour/endHour
            self.reload_cfg()
            if rid not in self.cfg.rids:
                self.cfg.rids.append(rid)
                self._write_cfg(self.cfg)

    @property
    def downloaded_ids(self) -> frozenset[str]:
        return frozenset(self.cfg.rids)
