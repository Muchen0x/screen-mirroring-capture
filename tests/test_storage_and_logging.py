"""Milestone C regression tests: SQLite WAL history + JSON migration, _dirty retry, per-session logs, diagnostics."""

from __future__ import annotations

import json
import logging
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from screen_mirroring_capture import diagnostics, storage
from screen_mirroring_capture.history_db import HistoryRepository
from screen_mirroring_capture.log_system import (
    AsyncSessionLogger,
    classify_log_level,
    format_friendly_log,
    shorten_log_urls,
)


class TestSQLiteHistoryAndConfigResilience(unittest.TestCase):
    def test_sqlite_wal_migration_from_legacy_json_and_crud(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            legacy_json = tmp_dir / "history.json"
            legacy_json.write_text(
                json.dumps(
                    {
                        "records": [
                            {
                                "id": 10,
                                "time": "2026-12-28 10:00:00",
                                "url": "https://cdn.example.test/old.m3u8",
                                "duration": "05:00",
                                "recorded": True,
                                "output": r"D:\Videos\old.mp4",
                                "remark": "旧记录",
                                "custom_tag": "vip",
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            db_path = tmp_dir / "history.db"
            repo = HistoryRepository(db_path, max_records=5)
            try:
                migrated = repo.migrate_from_json(legacy_json)
                self.assertEqual(migrated, 1)
                self.assertFalse(legacy_json.exists())
                self.assertTrue((tmp_dir / "history.json.migrated.bak").is_file())

                recs = repo.list_records()
                self.assertEqual(len(recs), 1)
                self.assertEqual(recs[0]["id"], 10)
                self.assertEqual(recs[0]["remark"], "旧记录")
                self.assertEqual(recs[0]["custom_tag"], "vip")

                # Add + mark recorded + update + delete
                added = repo.add_record("https://cdn.example.test/new.m3u8", {"resolution": "1920x1080"}, remark="新流")
                self.assertGreater(added["id"], 10)
                marked = repo.mark_recorded("https://cdn.example.test/new.m3u8", r"D:\Videos\new.mp4")
                self.assertTrue(marked["recorded"])
                self.assertEqual(marked["output"], r"D:\Videos\new.mp4")

                self.assertTrue(repo.update_record(added["id"], {"remark": "已修改"}))
                all_recs = repo.list_records()
                self.assertEqual(all_recs[-1]["remark"], "已修改")

                self.assertTrue(repo.delete_record(10))
                self.assertEqual(len(repo.list_records()), 1)

                # Max records cap trimming
                for i in range(10):
                    repo.add_record(f"https://cdn.example.test/cap_{i}.m3u8", {})
                self.assertEqual(len(repo.list_records()), 5)
            finally:
                repo.close()

    def test_config_and_history_store_retain_dirty_flag_on_write_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.json"
            hist_file = Path(tmp) / "history.json"
            cstore = storage.ConfigStore(lambda: cfg_file, debounce_sec=0.0)
            hstore = storage.HistoryStore(lambda: hist_file, debounce_sec=0.0)

            with mock.patch.object(storage, "_atomic_write_text", side_effect=PermissionError("locked")):
                cstore.save({"players": {}, "device_name": "SurviveLock"})
                hstore.save([{"id": 1, "url": "https://cdn.example.test/a.m3u8"}])

            self.assertTrue(cstore._dirty)
            self.assertTrue(hstore._dirty)
            self.assertFalse(cfg_file.exists())
            self.assertFalse(hist_file.exists())

            # Subsequent flush succeeds and persists state
            cstore.flush()
            hstore.flush()
            self.assertFalse(cstore._dirty)
            self.assertFalse(hstore._dirty)
            self.assertEqual(json.loads(cfg_file.read_text(encoding="utf-8"))["device_name"], "SurviveLock")
            self.assertEqual(len(json.loads(hist_file.read_text(encoding="utf-8"))["records"]), 1)

    def test_atomic_write_retries_transient_permission_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "retry.json"
            real_replace = storage.os.replace
            attempts = 0

            def flaky_replace(src, dst):
                nonlocal attempts
                attempts += 1
                if attempts < 3:
                    raise PermissionError("antivirus lock")
                return real_replace(src, dst)

            with mock.patch.object(storage.os, "replace", side_effect=flaky_replace):
                storage._atomic_write_text(target, '{"ok": true}', max_retries=5)

            self.assertEqual(attempts, 3)
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}')


class TestPerSessionLogsAndDiagnostics(unittest.TestCase):
    def test_per_session_archive_blank_lines_o1_delete_and_whole_file_eviction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            with mock.patch.object(storage, "LOG_DIR", log_dir):
                # Session with blank lines and multiline traceback stays 1 single session
                s1 = log_dir / "session_2026-12-28_10-00-00.log"
                s1.write_text(
                    "10:00:01 [INFO] [app] 启动监听\n\n"
                    "10:00:02 [ERROR] [app] Traceback:\n"
                    "  File \"a.py\", line 1\n\n"
                    "  ValueError: boom\n",
                    encoding="utf-8",
                )
                archived1 = storage._archive_session_log(s1)
                self.assertIsNotNone(archived1)
                assert archived1 is not None
                self.assertTrue(archived1.is_file())
                self.assertFalse(s1.exists())

                s2 = log_dir / "session_2026-12-28_11-00-00.log"
                s2.write_text("11:00:01 [WARNING] [app] 测试告警\n", encoding="utf-8")
                archived2 = storage._archive_session_log(s2)
                self.assertIsNotNone(archived2)

                sessions = storage._load_history_log_sessions(max_sessions=20)
                self.assertEqual(len(sessions), 2)
                # O(1) delete of first session removes its file without rewriting the other
                kept = sessions[1:]
                storage._save_history_log_sessions(kept)
                sessions_after = storage._load_history_log_sessions(max_sessions=20)
                self.assertEqual(len(sessions_after), 1)

                # Legacy history.log with blank lines inside a session is also NOT split
                (log_dir / "history.log").write_text(
                    "=== 会话 2026-12-27 09:00:00 ===\n"
                    "09:00:01 [INFO] [app] line A\n\n"
                    "09:00:02 [ERROR] [app] line B\n\n",
                    encoding="utf-8",
                )
                all_sessions = storage._load_history_log_sessions(max_sessions=20)
                self.assertEqual(len(all_sessions), 2)
                legacy_sess = [s for s in all_sessions if not s.get("source_file")]
                self.assertEqual(len(legacy_sess), 1)
                self.assertEqual(legacy_sess[0]["count"], 2)

    def test_diagnostics_bundle_includes_active_session_log_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            log_dir = tmp_dir / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            active = log_dir / "session_2026-12-29_01-00-00.log"
            active.write_text(
                "01:00:01 [INFO] [app] 捕获到视频链接：https://live.example.test/a.m3u8?token=ACTIVE_SECRET_999&ch=1\n",
                encoding="utf-8",
            )
            out_zip = diagnostics.export_diagnostics_bundle(
                tmp_dir / "diag.zip",
                config={"device_name": "DiagTV"},
                history=[],
                log_dir=log_dir,
                report=diagnostics.DiagnosticReport(
                    timestamp="2026-12-29 01:00:00",
                    platform="TestOS",
                    python_version="3.10",
                    bind_ip="192.168.1.5",
                    items=[],
                ),
            )
            with zipfile.ZipFile(out_zip, "r") as zf:
                recent = zf.read("recent_logs.txt").decode("utf-8")
                self.assertIn("捕获到视频链接", recent)
                self.assertIn("token=***", recent)
                self.assertNotIn("ACTIVE_SECRET_999", recent)

    def test_async_session_logger_and_log_system_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "async_session.log"
            async_logger = AsyncSessionLogger(log_path, flush_interval_sec=0.05)
            logger = logging.getLogger("smc.test.async_logger")
            logger.setLevel(logging.DEBUG)
            logger.propagate = False
            logger.addHandler(async_logger.queue_handler)
            async_logger.start()
            try:
                logger.info("hello async line 1")
                logger.warning("warn async line 2")
            finally:
                logger.removeHandler(async_logger.queue_handler)
                async_logger.stop()

            text = log_path.read_text(encoding="utf-8")
            self.assertIn("hello async line 1", text)
            self.assertIn("warn async line 2", text)

        self.assertEqual(classify_log_level("10:00:00 [ERROR] [x] fail"), "ERROR")
        self.assertEqual(classify_log_level("10:00:00 [WARNING] [x] warn"), "WARNING")
        self.assertEqual(classify_log_level("10:00:00 [INFO] [x] ok"), "INFO")
        long_url = "https://cdn.example.com/" + ("a" * 80) + "/live.m3u8"
        self.assertIn("…", shorten_log_urls(long_url))
        self.assertIsNone(format_friendly_log("10:00:00 [DEBUG] [x] hidden", "INFO"))
        friendly = format_friendly_log("10:00:00 [INFO] [app] 启动监听：协议=DLNA IP=192.168.1.2", "INFO")
        self.assertIsNotNone(friendly)
        assert friendly is not None
        self.assertIn("正在开启投屏接收", friendly)


if __name__ == "__main__":
    unittest.main()
