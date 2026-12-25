"""Unit tests for playon_downloader."""

from __future__ import annotations

import logging
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

from playon_downloader.api import (
    AuthTokenInvalidError,
    DownloadAuth,
    DownloadInterruptedError,
    PlayOnClient,
    SessionExpiredError,
)
from playon_downloader.config import Config, is_within_download_window
from playon_downloader.naming import build_destination_path, sanitize_component
from playon_downloader.runner import (
    PlayOnDownloaderService,
    PlayOnLogFormatter,
    cleanup_partial_files,
    configure_logging,
    is_within_hours_back,
)
from playon_downloader.state import StateStore


class _FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        json_data=None,
        text: str = "",
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.text = text if text else ("" if json_data is None else str(json_data))
        self.headers = headers or {}
        self._chunks = chunks or []

    def json(self):
        if self._json_data is None:
            raise ValueError("No JSON")
        return self._json_data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size: int = 1024):
        for chunk in self._chunks:
            yield chunk

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class NamingTests(unittest.TestCase):
    def test_sanitize_component(self) -> None:
        self.assertEqual(sanitize_component('A/B:C*?"<>|  D..'), "ABC D")

    def test_tv_and_movie_flat_layout(self) -> None:
        tv_entry = {
            "ID": 3001,
            "Series": "Severance",
            "Season": 1,
            "Episode": 3,
            "Name": "S01E03 - In Perpetuity",
        }
        self.assertEqual(
            build_destination_path(tv_entry, Path("/videos")),
            Path("/videos/Severance - S01E03 - In Perpetuity.mp4"),
        )

        prefixed_tv = {
            "ID": 3002,
            "Series": "The Bear",
            "Name": "The Bear - S02E06 - Fishes",
        }
        self.assertEqual(
            build_destination_path(prefixed_tv, Path("/videos")),
            Path("/videos/The Bear - S02E06 - Fishes.mp4"),
        )

        movie_entry = {
            "ID": 3003,
            "Series": None,
            "Name": "The Call of the Wild",
            "ReleaseYear": "2020",
        }
        self.assertEqual(
            build_destination_path(movie_entry, Path("/videos")),
            Path("/videos/The Call of the Wild.mp4"),
        )


class ConfigAndCfgFileTests(unittest.TestCase):
    def test_full_day_window(self) -> None:
        self.assertTrue(is_within_download_window(0, 24, datetime(2026, 1, 1, 3, 0)))
        self.assertTrue(is_within_download_window(8, 8, datetime(2026, 1, 1, 23, 0)))

    def test_daytime_window(self) -> None:
        self.assertTrue(is_within_download_window(2, 7, datetime(2026, 1, 1, 2, 0)))
        self.assertTrue(is_within_download_window(2, 7, datetime(2026, 1, 1, 6, 59)))
        self.assertFalse(is_within_download_window(2, 7, datetime(2026, 1, 1, 7, 0)))
        self.assertFalse(is_within_download_window(2, 7, datetime(2026, 1, 1, 1, 59)))

    def test_overnight_window(self) -> None:
        self.assertTrue(is_within_download_window(22, 6, datetime(2026, 1, 1, 22, 0)))
        self.assertTrue(is_within_download_window(22, 6, datetime(2026, 1, 1, 2, 30)))
        self.assertFalse(is_within_download_window(22, 6, datetime(2026, 1, 1, 6, 0)))
        self.assertFalse(is_within_download_window(22, 6, datetime(2026, 1, 1, 15, 0)))

    def test_hours_back_filter(self) -> None:
        now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
        recent = {"Updated": (now - timedelta(hours=12)).strftime("%Y-%m-%d %H:%M:%S")}
        boundary = {"Updated": (now - timedelta(hours=72)).strftime("%Y-%m-%d %H:%M:%S")}
        old = {"Updated": (now - timedelta(hours=73)).strftime("%Y-%m-%d %H:%M:%S")}

        self.assertTrue(is_within_hours_back(recent, 72, now_utc=now))
        self.assertTrue(is_within_hours_back(boundary, 72, now_utc=now))
        self.assertFalse(is_within_hours_back(old, 72, now_utc=now))

    def test_poc_downloader_cfg_defaults_and_live_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = StateStore(root / "token", root / "poc-downloader.cfg")
            self.assertTrue((root / "poc-downloader.cfg").exists())
            self.assertEqual(store.cfg.start_hour, 2)
            self.assertEqual(store.cfg.end_hour, 7)
            self.assertTrue(store.cfg.downloads_enabled)
            self.assertFalse(store.cfg.block_sleep)
            self.assertEqual(store.cfg.rids, [])

            # Simulate user editing poc-downloader.cfg on the host volume
            (root / "poc-downloader.cfg").write_text(
                "startHour=0\nendHour=24\ndownloadsEnabled=true\nblockSleep=true\nrids=111,222\n",
                encoding="utf-8",
            )
            store.mark_downloaded(333)
            reloaded = StateStore(root / "token", root / "poc-downloader.cfg")
            self.assertEqual(reloaded.cfg.start_hour, 0)
            self.assertEqual(reloaded.cfg.end_hour, 24)
            self.assertTrue(reloaded.cfg.block_sleep)
            self.assertEqual(reloaded.cfg.rids, ["111", "222", "333"])


class APIClientTests(unittest.TestCase):
    def test_login_library_and_download_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "Test Movie.mp4"
            session = MagicMock()
            session.request.side_effect = [
                _FakeResponse(json_data={"success": True, "data": {"token": "jwt-123"}}),
                _FakeResponse(json_data={"success": True, "data": {"entries": [{"ID": 42}]}}),
                _FakeResponse(
                    json_data={
                        "success": True,
                        "data": {
                            "url": "https://cdn.example.com/file.mp4",
                            "data": {
                                "CloudFront-Expires": "999999",
                                "CloudFront-Key-Pair-Id": "KPAIR",
                                "CloudFront-Signature": "SIG==",
                            },
                        },
                    }
                ),
            ]
            session.get.return_value = _FakeResponse(
                headers={"Content-Length": "10"},
                chunks=[b"hello", b"world"],
            )

            client = PlayOnClient(session=session)
            jwt = client.login_with_auth_token("my-at")
            self.assertEqual(jwt, "jwt-123")

            entries = client.get_library()
            self.assertEqual(len(entries), 1)

            dl_auth = client.get_download_auth(42)
            self.assertIn("CloudFront-Expires=999999", dl_auth.cookie_header)
            self.assertIn("CloudFront-Key-Pair-Id=KPAIR", dl_auth.cookie_header)
            self.assertIn("CloudFront-Signature=SIG==", dl_auth.cookie_header)

            nbytes, speed = client.download_file(dl_auth, dest, expected_size=10)
            self.assertEqual(nbytes, 10)
            self.assertGreater(speed, 0)
            self.assertTrue(dest.exists())
            self.assertEqual(dest.read_bytes(), b"helloworld")
            self.assertFalse(dest.with_name(dest.name + "partial").exists())

    def test_download_interruption_cleans_up_partial(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "Show - S01E01.mp4"
            session = MagicMock()
            session.get.return_value = _FakeResponse(
                headers={"Content-Length": "10"},
                chunks=[b"12345", b"67890"],
            )
            client = PlayOnClient(session=session)
            dl_auth = DownloadAuth(
                url="https://cdn.example.com/a.mp4",
                cookies={
                    "CloudFront-Expires": "1",
                    "CloudFront-Key-Pair-Id": "2",
                    "CloudFront-Signature": "3",
                },
            )
            calls = {"n": 0}

            def _stop_on_second_chunk() -> bool:
                calls["n"] += 1
                return calls["n"] < 2

            with self.assertRaises(DownloadInterruptedError):
                client.download_file(dl_auth, dest, should_continue=_stop_on_second_chunk)

            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_name(dest.name + "partial").exists())


class ServiceIntegrationTests(unittest.TestCase):
    def test_sync_once_downloads_recent_and_skips_old_and_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = Config(appdata_dir=root / "appdata", videos_dir=root / "videos")
            store = StateStore(cfg.token_path, cfg.cfg_path)
            cfg.token_path.write_text("stored-auth-token\n", encoding="utf-8")
            cfg.cfg_path.write_text(
                "startHour=0\nendHour=24\ndownloadsEnabled=true\nblockSleep=false\nrids=\n",
                encoding="utf-8",
            )

            stale = cfg.videos_dir / "stale.mp4partial"
            stale.parent.mkdir(parents=True, exist_ok=True)
            stale.write_bytes(b"junk")

            now = datetime.now(timezone.utc)
            recent_ts = (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
            old_ts = (now - timedelta(hours=100)).strftime("%Y-%m-%d %H:%M:%S")

            mock_client = MagicMock(spec=PlayOnClient)
            mock_client.session_token = None

            def _fake_login(at: str) -> str:
                mock_client.session_token = "fresh-jwt"
                return "fresh-jwt"

            mock_client.login_with_auth_token.side_effect = _fake_login
            mock_client.get_library.return_value = [
                {
                    "ID": 101,
                    "Series": "Severance",
                    "Season": 1,
                    "Episode": 1,
                    "Name": "Good News About Hell",
                    "Updated": recent_ts,
                    "Size": 5,
                },
                {
                    "ID": 102,
                    "Series": None,
                    "Name": "Ancient Movie",
                    "ReleaseYear": "2010",
                    "Updated": old_ts,
                    "Size": 5,
                },
            ]
            mock_client.get_download_auth.return_value = DownloadAuth(
                url="https://cdn.example.com/101.mp4",
                cookies={
                    "CloudFront-Expires": "1",
                    "CloudFront-Key-Pair-Id": "2",
                    "CloudFront-Signature": "3",
                },
            )

            def _fake_download(dl_auth, dest: Path, **_kw):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"12345")
                return 5, 50.0

            mock_client.download_file.side_effect = _fake_download

            service = PlayOnDownloaderService(
                config=cfg,
                client=mock_client,
                store=store,
                min_free_bytes=0,
            )
            stats = service.sync_once()

            self.assertEqual(stats["downloaded"], 1)
            self.assertEqual(stats["skipped_age"], 1)
            self.assertFalse(stale.exists())
            self.assertTrue(store.is_downloaded(101))
            self.assertIn("rids=101", cfg.cfg_path.read_text(encoding="utf-8"))
            expected_path = cfg.videos_dir / "Severance - Good News About Hell.mp4"
            self.assertTrue(expected_path.exists())

            # Second sync should skip ID 101 via poc-downloader.cfg rids=
            stats2 = service.sync_once()
            self.assertEqual(stats2["downloaded"], 0)
            self.assertEqual(stats2["skipped_exists"], 1)

    def test_sync_once_respects_downloads_disabled_in_cfg(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = Config(appdata_dir=root / "appdata", videos_dir=root / "videos")
            store = StateStore(cfg.token_path, cfg.cfg_path)
            cfg.cfg_path.write_text(
                "startHour=0\nendHour=24\ndownloadsEnabled=false\nblockSleep=false\nrids=\n",
                encoding="utf-8",
            )
            mock_client = MagicMock(spec=PlayOnClient)
            service = PlayOnDownloaderService(config=cfg, client=mock_client, store=store)
            stats = service.sync_once()
            self.assertEqual(stats["downloaded"], 0)
            mock_client.get_library.assert_not_called()

    def test_expired_session_token_resets_and_waits_for_next_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = Config(appdata_dir=root / "appdata", videos_dir=root / "videos")
            store = StateStore(cfg.token_path, cfg.cfg_path)
            cfg.token_path.write_text("valid-at\n", encoding="utf-8")
            cfg.cfg_path.write_text(
                "startHour=0\nendHour=24\ndownloadsEnabled=true\nblockSleep=false\nrids=\n",
                encoding="utf-8",
            )

            mock_client = MagicMock(spec=PlayOnClient)
            mock_client.session_token = "expired-jwt"

            def _fake_login(at: str) -> str:
                mock_client.session_token = "renewed-jwt"
                return "renewed-jwt"

            mock_client.login_with_auth_token.side_effect = _fake_login
            call_count = {"n": 0}

            def _fake_library():
                call_count["n"] += 1
                if call_count["n"] == 1:
                    mock_client.session_token = None
                    raise SessionExpiredError("Expired")
                return []

            mock_client.get_library.side_effect = _fake_library

            service = PlayOnDownloaderService(config=cfg, client=mock_client, store=store)
            service.sync_once()
            self.assertIsNone(mock_client.session_token)
            mock_client.login_with_auth_token.assert_not_called()

            service.sync_once()
            mock_client.login_with_auth_token.assert_called_once_with("valid-at")
            self.assertEqual(mock_client.session_token, "renewed-jwt")

    def test_poc_downloader_log_format_matches_windows_mac(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "poc-downloader.log"
            log_path.write_text("old log line\n", encoding="utf-8")

            configure_logging(log_path, reset_log=True)
            logging.getLogger("playon_downloader").info("Doing auth_token login.")
            for h in list(logging.getLogger().handlers):
                h.flush()
                h.close()
                logging.getLogger().removeHandler(h)

            lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertRegex(lines[0], r"^\d{2}:\d{2}:\d{2}  Doing auth_token login\.$")
            self.assertIsInstance(PlayOnLogFormatter(), logging.Formatter)

    def test_missing_or_invalid_auth_token_deletes_token_file_on_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = Config(appdata_dir=root / "appdata", videos_dir=root / "videos")
            store = StateStore(cfg.token_path, cfg.cfg_path)

            mock_client = MagicMock(spec=PlayOnClient)
            mock_client.session_token = None
            service = PlayOnDownloaderService(config=cfg, client=mock_client, store=store)

            with self.assertRaises(AuthTokenInvalidError):
                service.ensure_session()

            cfg.token_path.write_text("revoked-at\n", encoding="utf-8")
            mock_client.login_with_auth_token.side_effect = AuthTokenInvalidError("revoked")
            with self.assertRaises(AuthTokenInvalidError):
                service.ensure_session()
            self.assertFalse(cfg.token_path.exists())

    def test_cleanup_partial_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            videos = Path(tmpdir)
            keep = videos / "Severance - S01E01.mp4"
            remove = videos / "Severance - S01E02.mp4partial"
            keep.write_bytes(b"ok")
            remove.write_bytes(b"incomplete")

            self.assertEqual(cleanup_partial_files(videos), 1)
            self.assertTrue(keep.exists())
            self.assertFalse(remove.exists())


if __name__ == "__main__":
    unittest.main()
