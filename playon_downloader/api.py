"""PlayOn Cloud v3 API client matching the official desktop downloader protocol."""

from __future__ import annotations

import locale as locale_mod
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)

API_BASE = "https://api.playonrecorder.com/v3"

APP_NAME = "PlayOn Cloud PC Downloader"
APP_VERSION = "1.0.0.3"
DEFAULT_CONNECT_TIMEOUT = 30
DEFAULT_API_READ_TIMEOUT = 60
DEFAULT_DOWNLOAD_READ_TIMEOUT = 600
DOWNLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MiB


class PlayOnAPIError(RuntimeError):
    """Generic PlayOn Cloud API error."""


class AuthTokenInvalidError(PlayOnAPIError):
    """Raised when the stored long-lived auth_token is rejected by /v3/login/at."""


class SessionExpiredError(PlayOnAPIError):
    """Raised when the short-lived session JWT is expired or rejected."""


class DownloadInterruptedError(PlayOnAPIError):
    """Raised when a download is interrupted by window end or shutdown signal."""


@dataclass(frozen=True)
class DownloadAuth:
    url: str
    cookies: dict[str, str]

    @property
    def cookie_header(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self.cookies.items())


def _is_truthy_success(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() == "true"


def _detect_locale(default: str = "en_US") -> str:
    """Detect '<lang>_<COUNTRY>' from container locale env (matching Java's user.language_user.country)."""
    for env_key in ("LC_ALL", "LANG"):
        raw = os.environ.get(env_key, "").strip()
        match = re.match(r"^([a-zA-Z]{2,3}_[a-zA-Z]{2})\b", raw)
        if match:
            return match.group(1)
    try:
        loc, _ = locale_mod.getlocale()
        if loc and re.fullmatch(r"[a-zA-Z]{2,3}_[a-zA-Z]{2}", loc):
            return loc
    except ValueError:
        pass
    return default


class PlayOnClient:
    """HTTP client for PlayOn Cloud's v3 desktop downloader API."""

    def __init__(
        self,
        session: requests.Session | None = None,
        os_name: str = "linux",
        locale: str | None = None,
    ) -> None:
        self.session = session or requests.Session()
        self.os_name = os_name.lower()
        self.locale = locale or _detect_locale()
        self.user_agent = f"{APP_NAME} {APP_VERSION} ({os_name.capitalize()})"
        self.session_token: str | None = None

    def _api_headers(self, token: str = "") -> dict[str, str]:
        return {
            "Authorization": quote(token, safe="") if token else "",
            "User-Agent": self.user_agent,
            "x-mmt-os": self.os_name,
            "x-mmt-device": "desktop",
            "x-mmt-app": APP_NAME,
            "x-mmt-version": APP_VERSION,
            "x-mmt-locale": self.locale,
        }

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        token: str = "",
        data: dict[str, str] | None = None,
    ) -> tuple[dict[str, Any], str]:
        try:
            resp = self.session.request(
                method,
                url,
                headers=self._api_headers(token),
                data=data,
                timeout=(DEFAULT_CONNECT_TIMEOUT, DEFAULT_API_READ_TIMEOUT),
            )
        except requests.RequestException as exc:
            raise PlayOnAPIError(f"Network error calling {url}: {exc}") from exc

        raw_text = resp.text
        if resp.status_code >= 500:
            raise PlayOnAPIError(
                f"Server error HTTP {resp.status_code} from {url}: {raw_text[:200]}"
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            raise PlayOnAPIError(
                f"Non-JSON response (HTTP {resp.status_code}) from {url}: {raw_text[:200]}"
            ) from exc

        if not isinstance(payload, dict):
            raise PlayOnAPIError(f"Unexpected JSON payload type from {url}: {type(payload)}")
        return payload, raw_text

    # ---- Session login ----

    def login_with_auth_token(self, auth_token: str) -> str:
        """Exchange long-lived auth_token for a short-lived session JWT."""
        payload, raw_text = self._request_json(
            "POST",
            f"{API_BASE}/login/at",
            token="",
            data={"auth_token": auth_token},
        )
        if not _is_truthy_success(payload.get("success")):
            raise AuthTokenInvalidError(f"auth_token login rejected: {raw_text[:200]}")

        data = payload.get("data") or {}
        jwt = str(data.get("token", "")).strip()
        if not jwt:
            raise PlayOnAPIError(f"Session token missing from /v3/login/at response: {payload}")

        self.session_token = jwt
        return jwt

    # ---- Library & download auth ----

    def get_library(self) -> list[dict[str, Any]]:
        """Fetch the list of completed cloud recordings."""
        if not self.session_token:
            raise SessionExpiredError("No active session token.")

        payload, raw_text = self._request_json(
            "GET", f"{API_BASE}/library", token=self.session_token
        )
        if not _is_truthy_success(payload.get("success")):
            self.session_token = None
            raise SessionExpiredError(f"Library fetch rejected: {raw_text[:200]}")

        data = payload.get("data") or {}
        entries = data.get("entries")
        if not isinstance(entries, list):
            raise PlayOnAPIError(f"Unexpected library entries payload: {payload}")
        return entries

    def get_download_auth(self, recording_id: str | int) -> DownloadAuth:
        """Request a signed CloudFront download URL and cookies for a recording."""
        if not self.session_token:
            raise SessionExpiredError("No active session token.")

        payload, raw_text = self._request_json(
            "GET",
            f"{API_BASE}/library/{quote(str(recording_id), safe='')}/download",
            token=self.session_token,
        )
        if not _is_truthy_success(payload.get("success")):
            # Could be an expired session token
            if "expired" in raw_text.lower() or "auth" in raw_text.lower() or "token" in raw_text.lower():
                self.session_token = None
                raise SessionExpiredError(f"Download auth rejected: {raw_text[:200]}")
            raise PlayOnAPIError(
                f"Download auth failed for recording {recording_id}: {raw_text[:200]}"
            )

        outer = payload.get("data") or {}
        url = str(outer.get("url", "")).strip()
        cookie_data = outer.get("data") or {}
        cookies = {
            "CloudFront-Expires": str(cookie_data.get("CloudFront-Expires", "")),
            "CloudFront-Key-Pair-Id": str(cookie_data.get("CloudFront-Key-Pair-Id", "")),
            "CloudFront-Signature": str(cookie_data.get("CloudFront-Signature", "")),
        }
        if not url or not all(cookies.values()):
            raise PlayOnAPIError(
                f"Incomplete download auth response for recording {recording_id}: {payload}"
            )
        return DownloadAuth(url=url, cookies=cookies)

    # ---- File streaming ----

    def download_file(
        self,
        download_auth: DownloadAuth,
        dest_path: Path,
        *,
        expected_size: int | None = None,
        should_continue: Callable[[], bool] | None = None,
    ) -> tuple[int, float]:
        """Stream a CloudFront recording to dest_path atomically via a .mp4partial file.

        Returns (bytes_downloaded, speed_mbps).
        """
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        partial_path = dest_path.with_name(dest_path.name + "partial")
        headers = {
            "Cookie": download_auth.cookie_header,
            "User-Agent": self.user_agent,
        }

        start_ts = time.monotonic()
        total_bytes = 0
        last_log_ts = start_ts

        try:
            with self.session.get(
                download_auth.url,
                headers=headers,
                stream=True,
                timeout=(DEFAULT_CONNECT_TIMEOUT, DEFAULT_DOWNLOAD_READ_TIMEOUT),
            ) as resp:
                resp.raise_for_status()
                content_length_hdr = resp.headers.get("Content-Length")
                content_length = (
                    int(content_length_hdr)
                    if content_length_hdr and content_length_hdr.isdigit()
                    else expected_size
                )

                with open(partial_path, "wb") as out:
                    for chunk in resp.iter_content(chunk_size=DOWNLOAD_CHUNK_SIZE):
                        if should_continue is not None and not should_continue():
                            raise DownloadInterruptedError(
                                "Download stopped (outside download window or shutdown requested)."
                            )
                        if not chunk:
                            continue
                        out.write(chunk)
                        total_bytes += len(chunk)

                        now_ts = time.monotonic()
                        if now_ts - last_log_ts >= 30:
                            pct = (
                                f" ({total_bytes / content_length * 100:.1f}%)"
                                if content_length
                                else ""
                            )
                            logger.info(
                                "Downloading %s: %.1f MB%s",
                                dest_path.name,
                                total_bytes / (1024 * 1024),
                                pct,
                            )
                            last_log_ts = now_ts

                if content_length and total_bytes < content_length:
                    raise PlayOnAPIError(
                        f"Incomplete download for {dest_path.name}: "
                        f"got {total_bytes} of {content_length} bytes"
                    )

            os.replace(partial_path, dest_path)
        except Exception:
            try:
                partial_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        elapsed = max(time.monotonic() - start_ts, 0.001)
        speed_mbps = (total_bytes * 8) / (elapsed * 1_000_000)
        return total_bytes, speed_mbps
