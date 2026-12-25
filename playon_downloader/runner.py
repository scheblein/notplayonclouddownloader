"""Main sync loop and CLI entrypoint."""

from __future__ import annotations

import argparse
import logging
import shutil
import signal
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .api import (
    AuthTokenInvalidError,
    DownloadInterruptedError,
    PlayOnAPIError,
    PlayOnClient,
    SessionExpiredError,
)
from .config import (
    HOURS_BACK,
    MIN_FREE_BYTES,
    POLL_INTERVAL_SECONDS,
    Config,
    is_within_download_window,
)
from .naming import build_destination_path
from .state import StateStore

logger = logging.getLogger("playon_downloader")

_TOKEN_HELP = (
    "Copy 'token' and 'poc-downloader.cfg' from PlayOn Cloud Downloader:\n"
    "  Windows: %LOCALAPPDATA%\\PlayOn\\PlayOn Cloud Downloader\\\n"
    "  macOS:   ~/Library/Application Support/PlayOn Cloud Downloader/"
)


class PlayOnLogFormatter(logging.Formatter):
    """Matches PlayOn Cloud Downloader's exact `HH:MM:SS  <message>` format."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
        return f"{ts}  {record.getMessage()}"


def configure_logging(log_path: Path, reset_log: bool = True) -> None:
    """Log to both stdout and /appdata/poc-downloader.log in PlayOn's exact format."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if reset_log and log_path.exists():
        try:
            log_path.unlink()
        except OSError:
            pass

    formatter = PlayOnLogFormatter()

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    root.addHandler(stream_handler)

    file_handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)


def parse_playon_utc(timestamp: Any) -> datetime | None:
    """Parse PlayOn's UTC timestamp string (e.g. '2024-06-25 02:21:35')."""
    if not timestamp:
        return None
    text = str(timestamp).strip()
    if not text or text.lower() == "null":
        return None
    try:
        iso = text.replace(" ", "T")
        if iso.endswith("Z"):
            iso = iso[:-1] + "+00:00"
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def is_within_hours_back(
    entry: dict[str, Any],
    hours_back: int = HOURS_BACK,
    now_utc: datetime | None = None,
) -> bool:
    """Return True if entry was updated within hours_back hours (official: 72h)."""
    updated = parse_playon_utc(entry.get("Updated")) or parse_playon_utc(entry.get("Created"))
    if updated is None:
        return True
    now = now_utc or datetime.now(timezone.utc)
    age_seconds = (now - updated).total_seconds()
    return age_seconds <= hours_back * 3600


def cleanup_partial_files(videos_dir: Path) -> int:
    """Remove leftover *.mp4partial files from previous interrupted runs."""
    removed = 0
    if not videos_dir.exists():
        return 0
    for partial in videos_dir.glob("*.mp4partial"):
        if partial.is_file():
            try:
                logger.info("Deleting file:  %s", partial.name)
                partial.unlink()
                removed += 1
            except OSError as exc:
                logger.warning("Could not delete %s: %s", partial, exc)
    return removed


def _entry_size(entry: dict[str, Any]) -> int:
    raw = entry.get("Size")
    if raw is None:
        return 0
    try:
        return max(int(raw), 0)
    except (ValueError, TypeError):
        return 0


class PlayOnDownloaderService:
    """Coordinates authentication, library polling, and downloading."""

    def __init__(
        self,
        config: Config,
        client: PlayOnClient | None = None,
        store: StateStore | None = None,
        stop_event: threading.Event | None = None,
        min_free_bytes: int = MIN_FREE_BYTES,
    ) -> None:
        self.config = config
        self.client = client or PlayOnClient()
        self.store = store or StateStore(config.token_path, config.cfg_path)
        self.stop_event = stop_event or threading.Event()
        self.min_free_bytes = min_free_bytes

    def _sleep(self, seconds: float) -> bool:
        """Interruptible sleep. Returns True if stop was requested."""
        return self.stop_event.wait(timeout=max(seconds, 0))

    def ensure_session(self) -> None:
        """Ensure client has a short-lived session JWT from /appdata/token."""
        if self.client.session_token:
            return

        auth_token = self.store.load_auth_token()
        if not auth_token:
            raise AuthTokenInvalidError(
                f"No auth token found at {self.config.token_path}.\n{_TOKEN_HELP}"
            )

        logger.info("Doing auth_token login.")
        try:
            self.client.login_with_auth_token(auth_token)
        except AuthTokenInvalidError as exc:
            logger.info("The at login failed.  Deleting token file and resetting token value.")
            self.store.delete_auth_token()
            self.client.session_token = None
            raise AuthTokenInvalidError(
                f"The at login failed ({exc}). Copy a fresh token to {self.config.token_path}.\n"
                f"{_TOKEN_HELP}"
            ) from exc

    def _has_enough_space(self, required_bytes: int) -> tuple[bool, int]:
        check_path = self.config.videos_dir
        check_path.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(check_path).free
        return free >= (required_bytes + self.min_free_bytes), free

    def sync_once(self) -> dict[str, int]:
        """Run a single sync cycle matching POC-Downloader.jar behavior."""
        stats = {
            "downloaded": 0,
            "skipped_age": 0,
            "skipped_exists": 0,
            "skipped_space": 0,
            "failed": 0,
        }

        logger.info("...............................STARTING NEW LOOP...............................")
        cfg = self.store.reload_cfg()

        if not cfg.downloads_enabled:
            logger.info("Downloads enabled:  false")
            return stats

        if not is_within_download_window(cfg.start_hour, cfg.end_hour):
            logger.info(
                "Outside download window (%02d:00-%02d:00).",
                cfg.start_hour,
                cfg.end_hour,
            )
            return stats

        cleanup_partial_files(self.config.videos_dir)

        self.config.videos_dir.mkdir(parents=True, exist_ok=True)
        logger.info("Space free : %d bytes", shutil.disk_usage(self.config.videos_dir).free)

        self.ensure_session()
        try:
            entries = self.client.get_library()
        except SessionExpiredError:
            # Match official JAR: clear session token and re-authenticate on next 5-minute loop
            logger.info("The library fetch failed.  Resetting token value.")
            self.client.session_token = None
            return stats

        now_utc = datetime.now(timezone.utc)
        for entry in entries:
            if self.stop_event.is_set():
                break

            cfg = self.store.reload_cfg()
            if not cfg.downloads_enabled or not is_within_download_window(
                cfg.start_hour, cfg.end_hour
            ):
                logger.info(
                    "Stopping download in progress because we hit the window end hour, or downloads were disabled."
                )
                break

            rid = str(entry.get("ID", "")).strip()
            if not rid:
                continue

            if not is_within_hours_back(entry, HOURS_BACK, now_utc=now_utc):
                stats["skipped_age"] += 1
                continue

            if self.store.is_downloaded(rid):
                logger.info("Already in the array:  %s", rid)
                stats["skipped_exists"] += 1
                continue

            size = _entry_size(entry)
            dest = build_destination_path(entry, self.config.videos_dir)

            if dest.exists() and (size == 0 or dest.stat().st_size == size):
                logger.info(
                    "Does file %s exist:  true   The size is:  %d",
                    dest.name,
                    dest.stat().st_size,
                )
                logger.info("Download Skipped.  Already exists.")
                self.store.mark_downloaded(rid)
                stats["skipped_exists"] += 1
                continue

            has_space, _free_bytes = self._has_enough_space(size)
            if not has_space:
                logger.info("Download Skipped.  Not enough free space available.")
                stats["skipped_space"] += 1
                continue

            try:
                dl_auth = self.client.get_download_auth(rid)
                url_path = dl_auth.url.split("?", 1)[0]
                ext = Path(url_path).suffix or ".mp4"
                if ext.lower() != dest.suffix.lower():
                    dest = dest.with_suffix(ext)

                def _should_continue() -> bool:
                    if self.stop_event.is_set():
                        return False
                    live_cfg = self.store.cfg
                    return live_cfg.downloads_enabled and is_within_download_window(
                        live_cfg.start_hour, live_cfg.end_hour
                    )

                byte_count, speed_mbps = self.client.download_file(
                    dl_auth,
                    dest,
                    expected_size=size or None,
                    should_continue=_should_continue,
                )
                self.store.mark_downloaded(rid)
                stats["downloaded"] += 1
                logger.info("Total bytes downloaded:  %d", byte_count)
                logger.info("Download of %s was successful.", dest.name)
                logger.info("Download Complete.  This is the speed:  %.1f Mbps", speed_mbps)
            except SessionExpiredError:
                logger.info("The download auth fetch failed.")
                self.client.session_token = None
                stats["failed"] += 1
                break
            except DownloadInterruptedError:
                logger.info(
                    "Stopping download in progress because we hit the window end hour, or downloads were disabled."
                )
                break
            except Exception as exc:
                stats["failed"] += 1
                logger.info("Download Unsuccessful. (%s)", exc)

        return stats

    def run_daemon(self) -> None:
        """Continuously poll PlayOn Cloud every 5 minutes until signaled."""
        cfg = self.store.reload_cfg()
        logger.info("Start Hour:  %d", cfg.start_hour)
        logger.info("End Hour:  %d", cfg.end_hour)
        logger.info("Downloads enabled:  %s", str(cfg.downloads_enabled).lower())
        logger.info("Block sleep:  %s", str(cfg.block_sleep).lower())

        if not self.store.load_auth_token():
            logger.warning(
                "Waiting for auth token at %s.\n%s",
                self.config.token_path,
                _TOKEN_HELP,
            )

        while not self.stop_event.is_set():
            try:
                self.sync_once()
            except DownloadInterruptedError:
                break
            except PlayOnAPIError as exc:
                logger.error("General exception occurs: %s", exc)
            except Exception as exc:
                logger.error("General exception occurs: %s", exc)

            if self._sleep(POLL_INTERVAL_SECONDS):
                break

        logger.info("Exiting the application")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="playon-downloader",
        description="Headless PlayOn Cloud Downloader.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single sync pass and exit (instead of polling continuously).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    config = Config.from_env()
    configure_logging(config.log_path, reset_log=True)

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("Exiting the application")
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    service = PlayOnDownloaderService(config=config, stop_event=stop_event)

    try:
        if args.once:
            stats = service.sync_once()
            return 1 if stats["failed"] > 0 else 0
        service.run_daemon()
        return 0
    except KeyboardInterrupt:
        return 130
    except PlayOnAPIError as exc:
        logger.error("General exception occurs: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
