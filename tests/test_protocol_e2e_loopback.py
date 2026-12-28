"""Loopback E2E integration tests for DLNA, AirPlay, Cast, and network/sleep self-healing."""

from __future__ import annotations

import http.client
import json
import os
import plistlib
import socket
import ssl
import struct
import threading
import unittest
from unittest import mock

from screen_mirroring_capture import airplay, cast
from screen_mirroring_capture.http_util import ReceiverHTTPServer
from screen_mirroring_capture.services.net_monitor import NetworkChangeEvent, NetworkHealthMonitor
from screen_mirroring_capture.ssdp import SSDPAdvertiser
from screen_mirroring_capture.upnp import UPnPHandler


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _target_url(proto: str) -> str:
    return f"https://media.loopback.test/{proto}/live.m3u8?room=1"


class TestProtocolE2ELoopback(unittest.TestCase):
    def test_dlna_ssdp_and_upnp_soap_e2e_loopback(self) -> None:
        captured: list[str] = []
        url_ev = threading.Event()
        play_ev = threading.Event()
        target = _target_url("dlna")

        def on_url(u: str) -> None:
            captured.append(u)
            url_ev.set()

        def on_play() -> None:
            play_ev.set()

        handler_cls = type(
            "LoopbackUPnPHandler",
            (UPnPHandler,),
            {
                "device_uuid": "uuid:loopback-test-1234",
                "friendly_name": "LoopbackDLNA",
                "on_url": staticmethod(on_url),
                "on_play": staticmethod(on_play),
                "_captured": False,
                "_subscribers": {},
                "_sub_lock": threading.Lock(),
                "_callback_executor": None,
                "_executor_lock": threading.Lock(),
                "_executor_closed": False,
            },
        )
        server = ReceiverHTTPServer(("127.0.0.1", 0), handler_cls)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            # 1. SSDP M-SEARCH response over real loopback UDP sockets
            location = f"http://127.0.0.1:{port}/device.xml"
            adv = SSDPAdvertiser("uuid:loopback-test-1234", location, "127.0.0.1")
            with (
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender_sock,
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client_sock,
            ):
                client_sock.bind(("127.0.0.1", 0))
                client_sock.settimeout(2.0)
                client_addr = client_sock.getsockname()
                msearch = (
                    "M-SEARCH * HTTP/1.1\r\n"
                    "HOST: 239.255.255.250:1900\r\n"
                    'MAN: "ssdp:discover"\r\n'
                    "ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n"
                    "\r\n"
                ).encode("utf-8")
                adv._handle_datagram(sender_sock, msearch, client_addr)
                resp_pkt, _ = client_sock.recvfrom(4096)
                resp_txt = resp_pkt.decode("utf-8", errors="replace")
                self.assertIn("HTTP/1.1 200 OK", resp_txt)
                self.assertIn(f"LOCATION: {location}", resp_txt)
                self.assertIn("ST: ", resp_txt)
                self.assertIn("USN: uuid:loopback-test-1234::", resp_txt)

            # 2. HTTP GET /device.xml
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            try:
                conn.request("GET", "/device.xml")
                r = conn.getresponse()
                xml_body = r.read().decode("utf-8")
                self.assertEqual(r.status, 200)
                self.assertIn("LoopbackDLNA", xml_body)
                self.assertIn("AVTransport", xml_body)

                # 3. SOAP SetAVTransportURI
                soap_set = (
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
                    "<s:Body>"
                    '<u:SetAVTransportURI xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
                    "<InstanceID>0</InstanceID>"
                    f"<CurrentURI>{target}</CurrentURI>"
                    "<CurrentURIMetaData></CurrentURIMetaData>"
                    "</u:SetAVTransportURI>"
                    "</s:Body></s:Envelope>"
                ).encode("utf-8")
                conn.request(
                    "POST",
                    "/AVTransport/control",
                    body=soap_set,
                    headers={
                        "Content-Type": 'text/xml; charset="utf-8"',
                        "SOAPAction": '"urn:schemas-upnp-org:service:AVTransport:1#SetAVTransportURI"',
                    },
                )
                r2 = conn.getresponse()
                r2.read()
                self.assertEqual(r2.status, 200)

                # 4. SOAP Play
                soap_play = (
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
                    "<s:Body>"
                    '<u:Play xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
                    "<InstanceID>0</InstanceID><Speed>1</Speed>"
                    "</u:Play>"
                    "</s:Body></s:Envelope>"
                ).encode("utf-8")
                conn.request(
                    "POST",
                    "/AVTransport/control",
                    body=soap_play,
                    headers={
                        "Content-Type": 'text/xml; charset="utf-8"',
                        "SOAPAction": '"urn:schemas-upnp-org:service:AVTransport:1#Play"',
                    },
                )
                r3 = conn.getresponse()
                r3.read()
                self.assertEqual(r3.status, 200)
            finally:
                conn.close()

            self.assertTrue(url_ev.wait(timeout=3.0), "DLNA on_url was not triggered")
            self.assertTrue(play_ev.wait(timeout=3.0), "DLNA on_play was not triggered")
            self.assertEqual(captured, [target])
        finally:
            handler_cls.shutdown_executor(wait=True)
            server.shutdown()
            server.server_close()

    def test_airplay_receiver_info_and_play_e2e_loopback(self) -> None:
        captured: list[str] = []
        url_ev = threading.Event()
        target = _target_url("airplay")
        port = _free_tcp_port()

        def on_url(u: str) -> None:
            captured.append(u)
            url_ev.set()

        fake_zc = mock.MagicMock()
        with mock.patch.object(airplay, "Zeroconf", return_value=fake_zc):
            recv = airplay.AirPlayReceiver(
                friendly_name="LoopbackAirPlay",
                local_ip="127.0.0.1",
                port=port,
                on_url=on_url,
                bind_ip="127.0.0.1",
            )
            recv.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
                try:
                    # 1. GET /info returns valid binary plist
                    conn.request("GET", "/info")
                    r_info = conn.getresponse()
                    info_bytes = r_info.read()
                    self.assertEqual(r_info.status, 200)
                    info_plist = plistlib.loads(info_bytes)
                    self.assertIn("deviceID", info_plist)

                    # 2. POST /play with binary plist Content-Location
                    play_body = plistlib.dumps(
                        {"Content-Location": target, "Start-Position": 0.0},
                        fmt=plistlib.FMT_BINARY,
                    )
                    conn.request(
                        "POST",
                        "/play",
                        body=play_body,
                        headers={"Content-Type": "application/x-apple-binary-plist"},
                    )
                    r_play = conn.getresponse()
                    r_play.read()
                    self.assertEqual(r_play.status, 200)
                finally:
                    conn.close()

                self.assertTrue(url_ev.wait(timeout=3.0), "AirPlay on_url was not triggered")
                self.assertEqual(captured, [target])
            finally:
                recv.stop()
                fake_zc.close.assert_called_once()

    def test_cast_receiver_tls_protobuf_load_e2e_loopback(self) -> None:
        captured: list[str] = []
        url_ev = threading.Event()
        target = _target_url("cast")
        port = _free_tcp_port()

        def on_url(u: str) -> None:
            captured.append(u)
            url_ev.set()

        def recv_cast_frame(tls_sock: ssl.SSLSocket) -> cast.CastMessage:
            hdr = b""
            while len(hdr) < 4:
                chunk = tls_sock.recv(4 - len(hdr))
                if not chunk:
                    raise EOFError("unexpected EOF reading frame length")
                hdr += chunk
            length = struct.unpack(">I", hdr)[0]
            body = b""
            while len(body) < length:
                chunk = tls_sock.recv(length - len(body))
                if not chunk:
                    raise EOFError("unexpected EOF reading frame body")
                body += chunk
            msg = cast._parse_message(body)
            assert msg is not None
            return msg

        fake_zc = mock.MagicMock()
        with mock.patch.object(cast, "Zeroconf", return_value=fake_zc):
            recv = cast.CastReceiver(
                friendly_name="LoopbackCast",
                local_ip="127.0.0.1",
                port=port,
                on_url=on_url,
                bind_ip="127.0.0.1",
            )
            recv.start()
            try:
                client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                client_ctx.check_hostname = False
                client_ctx.verify_mode = ssl.CERT_NONE

                with socket.create_connection(("127.0.0.1", port), timeout=3.0) as raw:
                    with client_ctx.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
                        tls.settimeout(3.0)
                        # 1. CONNECT -> expect CONNECTED
                        tls.sendall(
                            cast._build_message(
                                "sender-0",
                                "receiver-0",
                                cast.NS_CONNECTION,
                                json.dumps({"type": "CONNECT"}),
                            )
                        )
                        conn_msg = recv_cast_frame(tls)
                        self.assertEqual(conn_msg.namespace, cast.NS_CONNECTION)
                        self.assertEqual(cast._payload_dict(conn_msg).get("type"), "CONNECTED")

                        # 2. LAUNCH -> expect RECEIVER_STATUS
                        tls.sendall(
                            cast._build_message(
                                "sender-0",
                                "receiver-0",
                                cast.NS_RECEIVER,
                                json.dumps({"type": "LAUNCH", "requestId": 1, "appId": "CC1AD845"}),
                            )
                        )
                        status_msg = recv_cast_frame(tls)
                        self.assertEqual(status_msg.namespace, cast.NS_RECEIVER)
                        self.assertEqual(cast._payload_dict(status_msg).get("type"), "RECEIVER_STATUS")

                        # 3. MEDIA/LOAD -> expect MEDIA_STATUS + on_url callback
                        tls.sendall(
                            cast._build_message(
                                "sender-0",
                                "transport-1",
                                cast.NS_MEDIA,
                                json.dumps(
                                    {
                                        "type": "LOAD",
                                        "requestId": 2,
                                        "media": {"contentId": target, "streamType": "LIVE"},
                                    }
                                ),
                            )
                        )
                        media_msg = recv_cast_frame(tls)
                        self.assertEqual(media_msg.namespace, cast.NS_MEDIA)
                        self.assertEqual(cast._payload_dict(media_msg).get("type"), "MEDIA_STATUS")

                self.assertTrue(url_ev.wait(timeout=3.0), "Cast on_url was not triggered")
                self.assertEqual(captured, [target])
            finally:
                recv.stop()
                fake_zc.close.assert_called_once()


class TestNetworkMonitorAndHotRestart(unittest.TestCase):
    def test_monitor_detects_lan_ip_change(self) -> None:
        events: list[NetworkChangeEvent] = []
        state = {"ip": "192.168.1.10", "wall": 1000.0, "mono": 100.0}

        mon = NetworkHealthMonitor(
            on_event=events.append,
            interval_sec=60.0,
            sleep_jump_sec=15.0,
            get_ip_fn=lambda: state["ip"],
            list_adapters_fn=lambda: [(state["ip"], "Wi-Fi")],
            time_fn=lambda: state["wall"],
            monotonic_fn=lambda: state["mono"],
        )
        mon.start(initial_ip="192.168.1.10")
        try:
            # Stable poll -> no event
            state["wall"] += 5.0
            state["mono"] += 5.0
            self.assertIsNone(mon.poll_once())

            # IP switches -> network_changed event
            state["ip"] = "192.168.2.25"
            state["wall"] += 5.0
            state["mono"] += 5.0
            ev = mon.poll_once()
            self.assertIsNotNone(ev)
            assert ev is not None
            self.assertEqual(ev.kind, "network_changed")
            self.assertEqual(ev.old_ip, "192.168.1.10")
            self.assertEqual(ev.new_ip, "192.168.2.25")
            self.assertEqual(len(events), 1)
        finally:
            mon.stop()

    def test_monitor_detects_sleep_resume_clock_jump_and_debounces_power_resume(self) -> None:
        events: list[NetworkChangeEvent] = []
        state = {"ip": "192.168.1.10", "wall": 1000.0, "mono": 100.0}

        mon = NetworkHealthMonitor(
            on_event=events.append,
            interval_sec=60.0,
            sleep_jump_sec=15.0,
            resume_debounce_sec=3.0,
            get_ip_fn=lambda: state["ip"],
            list_adapters_fn=lambda: [(state["ip"], "Wi-Fi")],
            time_fn=lambda: state["wall"],
            monotonic_fn=lambda: state["mono"],
        )
        mon.start(initial_ip="192.168.1.10")
        try:
            # Simulate laptop sleep: wall clock jumps +120s while monotonic advances +5s
            state["wall"] += 120.0
            state["mono"] += 5.0
            ev = mon.poll_once()
            self.assertIsNotNone(ev)
            assert ev is not None
            self.assertEqual(ev.kind, "sleep_resume")
            self.assertAlmostEqual(ev.drift_sec, 115.0, places=1)

            # Immediate OS WM_POWERBROADCAST within debounce window is suppressed
            state["mono"] += 1.0
            self.assertIsNone(mon.notify_power_resume())

            # After debounce window, OS power resume triggers cleanly
            state["mono"] += 5.0
            ev2 = mon.notify_power_resume()
            self.assertIsNotNone(ev2)
            assert ev2 is not None
            self.assertEqual(ev2.kind, "sleep_resume")
            self.assertEqual(len(events), 2)
        finally:
            mon.stop()

    def test_capture_controller_hot_restart_and_reentrancy_guard(self) -> None:
        import tempfile
        from pathlib import Path

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtWidgets import QApplication

        from screen_mirroring_capture import storage as storage_mod
        from screen_mirroring_capture.ui.main_window import MainWindow

        _app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with (
                mock.patch.object(storage_mod, "CONFIG_FILE", tmp_path / "config.json"),
                mock.patch.object(storage_mod, "HISTORY_FILE", tmp_path / "history.json"),
                mock.patch.object(storage_mod, "LOG_DIR", tmp_path / "logs"),
            ):
                win = MainWindow()
                try:
                    ctrl = win._capture_ctrl
                    # Not running -> hot_restart returns False
                    self.assertFalse(ctrl.hot_restart_capture("idle"))

                    # Simulate running capture
                    win._running = True
                    with (
                        mock.patch.object(ctrl, "stop_capture") as mock_stop,
                        mock.patch.object(win, "_start_capture") as mock_start,
                        mock.patch.object(win, "_refresh_adapters_data") as mock_refresh,
                    ):
                        # First network health event triggers hot restart
                        ctrl.on_network_health_event(
                            NetworkChangeEvent(
                                kind="network_changed",
                                old_ip="192.168.1.10",
                                new_ip="192.168.2.20",
                                detail="检测到局域网切换：192.168.1.10 → 192.168.2.20",
                            )
                        )
                        mock_stop.assert_called_once()
                        # Re-entrant call while restart is in flight must be ignored
                        self.assertFalse(ctrl.hot_restart_capture("duplicate"))
                        mock_stop.assert_called_once()

                        # Worker finishes stopping -> schedules _finish_hot_restart
                        ctrl.on_capture_stopped()
                        mock_refresh.assert_called()
                        ctrl._finish_hot_restart()
                        mock_start.assert_called_once()
                        self.assertFalse(ctrl._hot_restarting)
                finally:
                    win.close()
                    win.deleteLater()
                    QCoreApplication.processEvents()


if __name__ == "__main__":
    unittest.main()
