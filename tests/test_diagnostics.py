"""Unit tests for Stage 3.2 LAN discovery self-diagnostics and redacted export."""

from __future__ import annotations

import io
import json
import os
import socket
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from screen_mirroring_capture import diagnostics


def _make_url(scheme: str, host: str, path: str, query: str = "") -> str:
    base = f"{scheme}://{host}{path}"
    return f"{base}?{query}" if query else base


class TestNetworkDiagnostics(unittest.TestCase):
    def test_real_tcp_port_conflict_detected_and_cleared(self) -> None:
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = blocker.getsockname()[1]

        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
        probe.close()

        cfg = {
            "bind_ip": "127.0.0.1",
            "protocols": {
                "dlna": {"enabled": True, "port": busy_port},
                "airplay": {"enabled": True, "port": free_port},
                "cast": {"enabled": False, "port": 8009},
            },
        }
        try:
            items = {it.id: it for it in diagnostics.check_protocol_ports(cfg, bind_ip="127.0.0.1")}
            self.assertEqual(items["port_dlna"].status, "error")
            self.assertIn(str(busy_port), items["port_dlna"].detail)
            self.assertEqual(items["port_airplay"].status, "ok")
            self.assertEqual(items["port_cast"].status, "ok")
        finally:
            blocker.close()

        items_after = {it.id: it for it in diagnostics.check_protocol_ports(cfg, bind_ip="127.0.0.1")}
        self.assertEqual(items_after["port_dlna"].status, "ok")

    def test_active_self_listening_ports_and_ssdp_report_ok(self) -> None:
        blocker_dlna = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker_dlna.bind(("127.0.0.1", 0))
        blocker_dlna.listen(1)
        dlna_port = blocker_dlna.getsockname()[1]

        blocker_airplay = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker_airplay.bind(("127.0.0.1", 0))
        blocker_airplay.listen(1)
        airplay_port = blocker_airplay.getsockname()[1]

        cfg = {
            "bind_ip": "127.0.0.1",
            "protocols": {
                "dlna": {"enabled": True, "port": dlna_port},
                "airplay": {"enabled": True, "port": airplay_port},
                "cast": {"enabled": False, "port": 8009},
            },
        }
        try:
            items = {
                it.id: it
                for it in diagnostics.check_protocol_ports(
                    cfg,
                    bind_ip="127.0.0.1",
                    active_ports={"dlna": dlna_port},
                )
            }
            self.assertEqual(items["port_dlna"].status, "ok")
            self.assertIn("本程序正在监听中", items["port_dlna"].detail)
            # Occupied port NOT owned by this app must still report error
            self.assertEqual(items["port_airplay"].status, "error")
        finally:
            blocker_dlna.close()
            blocker_airplay.close()

        fake_sock = mock.MagicMock()
        with mock.patch.object(diagnostics.socket, "socket", return_value=fake_sock):
            ssdp_item = diagnostics.check_ssdp_udp_1900(ssdp_active=True)
        self.assertEqual(ssdp_item.status, "ok")
        self.assertIn("本程序 DLNA 正在监听", ssdp_item.detail)

    def test_udp_1900_conflict_reports_error_with_ssdp_suggestion(self) -> None:
        fake_sock = mock.MagicMock()
        fake_sock.bind.side_effect = OSError("Address already in use")
        with mock.patch.object(diagnostics.socket, "socket", return_value=fake_sock):
            item = diagnostics.check_ssdp_udp_1900()
        self.assertEqual(item.id, "ssdp_udp_1900")
        self.assertEqual(item.status, "error")
        self.assertIn("1900", item.detail)
        self.assertIn("SSDP Discovery", item.suggestion)
        fake_sock.close.assert_called_once()

    def test_mdns_bind_failure_reports_error(self) -> None:
        fake_sock = mock.MagicMock()
        fake_sock.bind.side_effect = OSError("Permission denied")
        with mock.patch.object(diagnostics.socket, "socket", return_value=fake_sock):
            item = diagnostics.check_mdns_availability()
        self.assertEqual(item.id, "mdns_udp_5353")
        self.assertEqual(item.status, "error")
        self.assertIn("5353", item.detail)

    def test_vpn_and_virtual_adapters_detection(self) -> None:
        mixed = [
            ("192.168.1.50", "Wi-Fi"),
            ("198.18.0.1", "Clash Meta TUN"),
            ("100.64.0.2", "Tailscale"),
            ("172.25.0.1", "vEthernet (WSL)"),
            ("192.168.56.1", "VirtualBox Host-Only Ethernet Adapter"),
            ("10.10.0.2", "WireGuard Tunnel"),
        ]
        item_warn = diagnostics.check_vpn_virtual_adapters(mixed)
        self.assertEqual(item_warn.status, "warn")
        self.assertIn("VPN/虚拟网卡", item_warn.detail)
        self.assertIn("Clash Meta TUN", item_warn.detail)

        phys = [("192.168.1.50", "Wi-Fi"), ("192.168.1.51", "以太网")]
        item_ok = diagnostics.check_vpn_virtual_adapters(phys)
        self.assertEqual(item_ok.status, "ok")

        item_err = diagnostics.check_vpn_virtual_adapters([])
        self.assertEqual(item_err.status, "error")

    def test_ffmpeg_and_ffprobe_missing_detected(self) -> None:
        with (
            mock.patch.object(diagnostics, "_find_tool", return_value=None),
            mock.patch.object(diagnostics.shutil, "which", return_value=None),
        ):
            items = {it.id: it for it in diagnostics.check_media_tools()}
        self.assertEqual(items["tool_ffmpeg"].status, "warn")
        self.assertIn("未检测到 ffmpeg", items["tool_ffmpeg"].detail)
        self.assertEqual(items["tool_ffprobe"].status, "warn")
        self.assertIn("未检测到 ffprobe", items["tool_ffprobe"].detail)


class TestRedactionAndBundleExport(unittest.TestCase):
    REQUIRED_KEYS = (
        "token",
        "access_token",
        "auth",
        "auth_key",
        "sign",
        "signature",
        "sig",
        "key",
        "api_key",
        "apikey",
        "secret",
        "password",
        "passwd",
        "pwd",
        "cookie",
        "session",
        "sessionid",
        "sid",
        "expires",
        "e",
        "st",
        "k",
    )

    def test_url_redaction_covers_all_required_sensitive_params_case_insensitively(self) -> None:
        for idx, key in enumerate(self.REQUIRED_KEYS):
            secret_val = f"SUPER_SECRET_VAL_{idx}_{key}"
            for variant in (key, key.upper()):
                url = _make_url(
                    "https",
                    "live.local.test",
                    "/stream/room42.m3u8",
                    f"channel=cctv1&{variant}={secret_val}&quality=1080p",
                )
                redacted = diagnostics.redact_url(url)
                self.assertNotIn(secret_val, redacted, f"Leaked value for key {variant}")
                self.assertIn(f"{variant}=***", redacted, f"Missing *** mask for key {variant}")
                self.assertIn("channel=cctv1", redacted)
                self.assertIn("quality=1080p", redacted)
                self.assertIn("/stream/room42.m3u8", redacted)

        u = diagnostics.redact_url(
            _make_url("http", "alice:topsecret@192.168.1.9:8080", "/live.ts", "fmt=hd&token=xyz999")
        )
        self.assertNotIn("topsecret", u)
        self.assertNotIn("xyz999", u)
        self.assertIn("***@192.168.1.9:8080/live.ts", u)
        self.assertIn("fmt=hd", u)

    def test_redact_text_masks_embedded_urls_and_headers(self) -> None:
        sample_url = _make_url(
            "https",
            "cdn.local.test",
            "/a.m3u8",
            "room=7&Access_Token=ABC123SECRET&sig=DEAD999",
        )
        raw = (
            f"2026-12-26 [INFO] Captured {sample_url}, done.\n"
            "Authorization: Bearer MY_BEARER_SECRET\n"
            "Cookie: sid=COOKIE_SECRET_VALUE\n"
        )
        cleaned = diagnostics.redact_text(raw)
        for leaked in ("ABC123SECRET", "DEAD999", "MY_BEARER_SECRET", "COOKIE_SECRET_VALUE"):
            self.assertNotIn(leaked, cleaned)
        self.assertIn("room=7", cleaned)
        self.assertIn("Access_Token=***", cleaned)
        self.assertIn("sig=***", cleaned)
        self.assertIn("Authorization: ***", cleaned)
        self.assertIn("Cookie: ***", cleaned)

    def test_export_diagnostics_bundle_zero_leakage(self) -> None:
        secrets = [
            "SEC_CFG_TOKEN_01",
            "SEC_HIST_AUTH_02",
            "SEC_HIST_SIG_03",
            "SEC_LOG_KEY_04",
            "SEC_CRASH_PWD_05",
            "SEC_COOKIE_06",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            log_dir = tmp_dir / "logs"
            log_dir.mkdir()
            log_url = _make_url("https", "v.local.test", "/live.m3u8", f"room=9&api_key={secrets[3]}&e=999999")
            crash_url = _make_url("https", "v.local.test", "/err", f"pwd={secrets[4]}&channel=3")
            hist_url = _make_url(
                "https",
                "stream.local.test",
                "/x.m3u8",
                f"ch=1&auth_key={secrets[1]}&sign={secrets[2]}",
            )
            (log_dir / "history.log").write_text(
                f"12:00:00 [INFO] play {log_url}\nCookie: session={secrets[5]}\n",
                encoding="utf-8",
            )
            (log_dir / "crash.log").write_text(
                f"Fatal at {crash_url}\n",
                encoding="utf-8",
            )

            cfg = {
                "device_name": "TestTV",
                "api_token": secrets[0],
                "protocols": {"dlna": {"enabled": True, "port": 9090}},
            }
            history = [{"id": 1, "url": hist_url, "remark": "测试流"}]
            rep = diagnostics.DiagnosticReport(
                timestamp="2026-12-26 04:00:00",
                platform="TestOS",
                python_version="3.10.8",
                bind_ip="192.168.1.10",
                items=[diagnostics.DiagnosticItem("test", "测试项", "ok", "正常")],
            )

            out_zip = diagnostics.export_diagnostics_bundle(
                tmp_dir / "diag_out.zip",
                config=cfg,
                history=history,
                log_dir=log_dir,
                report=rep,
            )
            self.assertTrue(out_zip.is_file())

            with zipfile.ZipFile(out_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertEqual(
                    names,
                    {"diagnostics_report.json", "config.json", "history.json", "recent_logs.txt", "crash.log"},
                )
                for member in names:
                    content = zf.read(member).decode("utf-8")
                    for secret in secrets:
                        self.assertNotIn(secret, content, f"Secret {secret} leaked in {member}")

                hist_loaded = json.loads(zf.read("history.json").decode("utf-8"))
                self.assertIn("ch=1", hist_loaded[0]["url"])
                self.assertIn("auth_key=***", hist_loaded[0]["url"])
                self.assertIn("sign=***", hist_loaded[0]["url"])

    def test_redact_non_http_streams_bearer_and_user_paths_in_bundle(self) -> None:
        secrets = [
            "RTMP_PASS_01",
            "RTMP_AUTH_02",
            "RTSP_TOK_03",
            "WSS_SIG_04",
            "JWT_BEARER_05",
            "AliceWinUser",
            "BobMacUser",
            "CharlieLinuxUser",
        ]
        rtmp_url = _make_url("rtmp", f"u1:{secrets[0]}@live.local.test", "/app/ch1", f"auth_key={secrets[1]}&hd=1")
        rtsp_url = _make_url("rtsp", "cam.local.test:554", "/stream", f"token={secrets[2]}&fps=30")
        wss_url = _make_url("wss", "ws.local.test", "/feed", f"sig={secrets[3]}&room=2")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            log_dir = tmp_dir / "logs"
            log_dir.mkdir()
            (log_dir / "history.log").write_text(
                "\n".join(
                    [
                        f"12:00:01 [INFO] push {rtmp_url}",
                        f"12:00:02 [INFO] pull {rtsp_url}",
                        f"12:00:03 [INFO] ws {wss_url}",
                        f"12:00:04 [INFO] auth Bearer {secrets[4]} ok",
                        f"12:00:05 [INFO] path /home/{secrets[7]}/videos/clip.mp4",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cfg = {
                "save_dir": rf"C:\Users\{secrets[5]}\Videos",
                "ffmpeg_dir": f"/Users/{secrets[6]}/bin",
            }
            rep = diagnostics.DiagnosticReport(
                timestamp="2026-12-26 08:00:00",
                platform="TestOS",
                python_version="3.10.8",
                bind_ip="192.168.1.10",
                items=[
                    diagnostics.DiagnosticItem(
                        "tool_ffmpeg",
                        "ffmpeg 可用性",
                        "ok",
                        rf"已检测到 ffmpeg：C:\Users\{secrets[5]}\AppData\Local\ffmpeg.exe",
                    )
                ],
            )
            out_zip = diagnostics.export_diagnostics_bundle(
                tmp_dir / "diag_p13.zip",
                config=cfg,
                history=[{"id": 1, "url": rtmp_url, "remark": f"Bearer {secrets[4]}"}],
                log_dir=log_dir,
                report=rep,
            )
            with zipfile.ZipFile(out_zip, "r") as zf:
                for member in zf.namelist():
                    content = zf.read(member).decode("utf-8")
                    for secret in secrets:
                        self.assertNotIn(secret, content, f"Secret {secret} leaked in {member}")
                logs_txt = zf.read("recent_logs.txt").decode("utf-8")
                self.assertIn("hd=1", logs_txt)
                self.assertIn("fps=30", logs_txt)
                self.assertIn("Bearer ***", logs_txt)
                self.assertIn("/home/<USER>/videos/clip.mp4", logs_txt)
                cfg_txt = zf.read("config.json").decode("utf-8")
                self.assertIn(r"C:\\Users\\<USER>\\Videos", cfg_txt)
                self.assertIn("/Users/<USER>/bin", cfg_txt)


class TestDiagnosticsCliAndGuiWiring(unittest.TestCase):
    def test_cli_diagnose_and_export_diagnostics(self) -> None:
        from screen_mirroring_capture import __main__ as cli_main

        fake_report = diagnostics.DiagnosticReport(
            timestamp="2026-12-26 04:00:00",
            platform="TestOS",
            python_version="3.10.8",
            bind_ip="192.168.1.10",
            items=[diagnostics.DiagnosticItem("ssdp_udp_1900", "UDP 1900 (SSDP)", "ok", "正常")],
        )

        buf = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["smc", "--diagnose"]),
            mock.patch.object(diagnostics, "run_diagnostics", return_value=fake_report),
            mock.patch.object(sys, "stdout", buf),
        ):
            cli_main.main()
        self.assertIn("UDP 1900 (SSDP)", buf.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "cli_diag.zip"
            buf2 = io.StringIO()
            with (
                mock.patch.object(sys, "argv", ["smc", "--export-diagnostics", str(dest)]),
                mock.patch.object(diagnostics, "run_diagnostics", return_value=fake_report),
                mock.patch.object(sys, "stdout", buf2),
            ):
                cli_main.main()
            self.assertTrue(dest.is_file())
            self.assertIn(str(dest.resolve()), buf2.getvalue())

    def test_gui_flyout_and_diagnostics_dialog(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QLabel

        from screen_mirroring_capture.ui.dialogs import DiagnosticsDialog
        from screen_mirroring_capture.ui.flyout import SettingsFlyout

        app = QApplication.instance() or QApplication([])
        called = []
        fly = SettingsFlyout(
            callbacks={
                "run_diagnostics": lambda: called.append("diag"),
                "export_diagnostics": lambda: called.append("export"),
            },
            state={},
        )
        labels = [lbl.text() for lbl in fly.findChildren(QLabel)]
        self.assertIn("运行网络自检", labels)
        self.assertIn("导出脱敏诊断包", labels)
        fly.close()
        fly.deleteLater()

        rep = diagnostics.DiagnosticReport(
            timestamp="2026-12-26 04:00:00",
            platform="TestOS",
            python_version="3.10.8",
            bind_ip="192.168.1.10",
            items=[
                diagnostics.DiagnosticItem("ssdp_udp_1900", "UDP 1900 (SSDP)", "ok", "正常"),
                diagnostics.DiagnosticItem("port_dlna", "DLNA 端口 (TCP 9090)", "error", "已被占用", "更换端口"),
            ],
        )
        dlg = DiagnosticsDialog(rep, on_export=lambda: called.append("dlg_export"))
        dlg_labels = [lbl.text() for lbl in dlg.findChildren(QLabel)]
        self.assertTrue(any("UDP 1900 (SSDP)" in t for t in dlg_labels))
        self.assertTrue(any("DLNA 端口 (TCP 9090)" in t for t in dlg_labels))
        dlg._handle_export()
        self.assertIn("dlg_export", called)
        dlg.close()
        dlg.deleteLater()
        app.processEvents()


if __name__ == "__main__":
    unittest.main()
