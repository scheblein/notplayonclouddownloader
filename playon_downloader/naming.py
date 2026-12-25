"""PlayOn Cloud Downloader flat filename formatting."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

# Characters unsafe on Windows/SMB/NAS/Linux filesystems
_INVALID_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")


def sanitize_component(name: str, fallback: str = "Unknown") -> str:
    """Sanitize a filename component for cross-platform compatibility."""
    cleaned = _INVALID_CHARS_RE.sub("", name or "")
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    cleaned = cleaned.strip(".")
    return cleaned or fallback


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() == "null" else text


def build_destination_path(
    entry: dict[str, Any],
    videos_dir: Path,
    *,
    ext: str = ".mp4",
) -> Path:
    """Build a PlayOn Cloud Downloader flat destination path.

    Layout (matching official POC-Downloader.jar):
      - TV / series: <videos_dir>/<Series> - <Name>.mp4
      - Movie / standalone: <videos_dir>/<Name>.mp4
    """
    if not ext.startswith("."):
        ext = f".{ext}"

    raw_series = _clean_str(entry.get("Series"))
    raw_name = _clean_str(entry.get("Name")) or f"Recording_{entry.get('ID', 'unknown')}"

    if raw_series:
        series = sanitize_component(raw_series, fallback="Unknown Series")
        prefix_re = re.compile(rf"^{re.escape(raw_series)}\s*[-–:]\s*", re.IGNORECASE)
        stripped_name = prefix_re.sub("", raw_name).strip()
        name_clean = sanitize_component(stripped_name or raw_name)
        filename = (
            f"{series} - {name_clean}{ext}"
            if name_clean.lower() != series.lower()
            else f"{series}{ext}"
        )
        return videos_dir / filename

    title_clean = sanitize_component(raw_name, fallback="Unknown")
    return videos_dir / f"{title_clean}{ext}"
