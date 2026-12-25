"""CaptureController: capture lifecycle, adapter/protocol settings, stream probing, and list callbacks."""

from __future__ import annotations

from datetime import datetime
import logging
from pathlib import Path
import sys
import threading
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QAction, QCursor
from PySide6.QtWidgets import QMenu

from ... import PROTOCOLS
from ...media import _format_stream_info, _make_playlist_item
from ...net import list_adapters
from ...storage import (
    _DEFAULT_PORTS,
    _HISTORY_LOCK,
    _META_FIELDS,
    _add_history_record,
    _get_ipc_mode,
    _load_history,
    _parse_port,
    _save_config,
    _save_history,
)
from ..dialogs import ask_text, show_notice
from ..stream_list import _item_uid
from ..theme import ACCENT, ERROR, SUCCESS, TEXT_MUTED, WARNING, wrap_url_lines
from ..widgets.flow import PlayerIconButton

if TYPE_CHECKING:
    from ..main_window import MainWindow

log = logging.getLogger(__name__)


def _mw():
    return sys.modules["screen_mirroring_capture.ui.main_window"]


def _format_stream_summary(info: dict) -> str:
    return _mw()._format_stream_summary(info)


class CaptureController:
    """Coordinates protocol/adapter config, background capture worker, probing, and stream list actions."""

    def __init__(self, window: MainWindow) -> None:
        self._w = window
        self._hot_restarting = False
        self._pending_hot_restart = False

    def refresh_adapters_data(self) -> None:
        w = self._w
        labels = ["自动检测"]
        mapping: dict[str, str] = {"自动检测": ""}
        for ip, name in list_adapters():
            lbl = f"{ip} ({name})"
            labels.append(lbl)
            mapping[lbl] = ip
        w._adapter_labels = labels
        w._adapter_map = mapping
        if w._bind_ip and w._bind_ip not in mapping.values():
            log.warning("上次选择的网卡 %s 已不在本机，已切回自动检测", w._bind_ip)
            w._bind_ip = ""

    def open_adapter_menu(self) -> None:
        w = self._w
        if w._running:
            return
        if w._last_adapter_menu_close_ms and (time.monotonic() * 1000.0 - w._last_adapter_menu_close_ms < 350.0):
            w._last_adapter_menu_close_ms = 0.0
            return
        menu = QMenu(w)
        act_ref = menu.addAction("↻ 刷新网卡列表")
        act_ref.triggered.connect(self.on_refresh_adapters_click)
        menu.addSeparator()
        for lbl in w._adapter_labels:
            ip = w._adapter_map[lbl]
            act = menu.addAction(lbl)
            act.setCheckable(True)
            act.setChecked(ip == w._bind_ip)
            act.triggered.connect(lambda _=False, target_ip=ip: self.select_adapter(target_ip))

        def _on_menu_hide() -> None:
            if w._btn_adapter.rect().contains(w._btn_adapter.mapFromGlobal(QCursor.pos())):
                w._last_adapter_menu_close_ms = time.monotonic() * 1000.0
            else:
                w._last_adapter_menu_close_ms = 0.0

        menu.aboutToHide.connect(_on_menu_hide)
        menu.exec(w._btn_adapter.mapToGlobal(QPoint(0, w._btn_adapter.height() + 2)))

    def on_refresh_adapters_click(self) -> None:
        w = self._w
        w._refresh_adapters_data()
        self.sync_receiver_header()
        w._toast.show_message(f"已刷新网卡（共 {len(w._adapter_labels) - 1} 个可用接口）")

    def select_adapter(self, ip: str) -> None:
        w = self._w
        w._bind_ip = ip
        w._config["bind_ip"] = ip
        _save_config(w._config)
        self.sync_receiver_header()

    def toggle_protocol(self, proto: str) -> None:
        w = self._w
        if w._running:
            w._toast.show_message("监听运行中，请先停止再调整协议")
            return
        w._proto_enabled[proto] = not w._proto_enabled[proto]
        self.persist_protocols()
        self.sync_receiver_header()

    def edit_single_port(self, proto: str) -> None:
        w = self._w
        if w._running:
            w._toast.show_message("监听运行中，请先停止再修改端口")
            return
        raw = ask_text(
            w,
            f"修改 {proto.upper()} 端口",
            f"请输入 {proto.upper()} 监听端口（1–65535，默认 {_DEFAULT_PORTS[proto]}）：",
            str(w._proto_ports[proto]),
        )
        if raw is None:
            return
        port = _parse_port(raw)
        if port is None:
            show_notice(w, "提示", "端口号必须是 1–65535 之间的整数")
            return
        w._proto_ports[proto] = port
        self.persist_protocols()
        self.sync_receiver_header()
        w._toast.show_message(f"{proto.upper()} 端口已更新为 {port}")

    def edit_device_name(self) -> None:
        w = self._w
        if w._running:
            w._toast.show_message("监听运行中，请先停止再修改设备名")
            return
        val = ask_text(w, "修改设备名称", "手机投屏列表中显示的接收器名称：", w._device_name)
        if val is None:
            return
        w._device_name = val or "screen-mirroring-capture"
        w._config["device_name"] = w._device_name
        _save_config(w._config)
        self.sync_receiver_header()

    def toggle_continuous_mode(self) -> None:
        w = self._w
        w._set_continuous(not w._continuous_event.is_set(), show_toast=True)

    def set_continuous(self, val: bool, *, show_toast: bool = False) -> None:
        w = self._w
        if val:
            w._continuous_event.set()
        else:
            w._continuous_event.clear()
        w._config["continuous"] = bool(val)
        _save_config(w._config)
        w._start_btn.set_continuous(bool(val))
        self.sync_start_btn_tooltip()
        mode_name = "持续捕获" if val else "单次捕获"
        if w._running:
            mode_txt = "持续监听中" if val else "等待投屏"
            bind_ip = w._active_bind_ip or w._bind_ip
            suffix = f" ({bind_ip})" if bind_ip else ""
            w._tray.setToolTip(f"投屏捕获 · {mode_txt}{suffix}")
            w._toast.show_message(f"已切换为{mode_name}模式（立即生效）")
        elif show_toast:
            w._toast.show_message(f"已切换为{mode_name}模式")

    def sync_start_btn_tooltip(self) -> None:
        w = self._w
        cont = w._continuous_event.is_set()
        mode_desc = "持续捕获" if cont else "单次捕获"
        next_desc = "单次捕获" if cont else "持续捕获"
        action = "停止投屏监听" if w._running else "开始投屏监听"
        w._start_btn.setToolTip(f"{action}（当前：{mode_desc}）\n右键切换为{next_desc}")

    def persist_protocols(self) -> None:
        w = self._w
        w._config["protocols"] = {
            p: {"enabled": w._proto_enabled[p], "port": w._proto_ports[p]}
            for p in PROTOCOLS
        }
        _save_config(w._config)

    def sync_receiver_header(self) -> None:
        w = self._w
        w._btn_dev_name.setText(w._device_name)
        if w._bind_ip:
            adapter_text = f"{w._bind_ip} ▾"
        elif w._running and w._active_bind_ip:
            adapter_text = f"{w._active_bind_ip} ▾"
        else:
            adapter_text = "自动检测 ▾"
        w._btn_adapter.setText(adapter_text)
        w._btn_adapter.setEnabled(not w._running)
        w._btn_dev_name.setEnabled(not w._running)

        audio_on = bool(w._config.get("audio_record", False)) and w._proto_enabled.get("airplay", False)
        for proto, chip in w._proto_chips.items():
            chip.set_active(w._proto_enabled[proto])
            chip.set_port(w._proto_ports[proto])
            chip.setEnabled(not w._running)
            if proto == "airplay":
                chip.set_show_mic(audio_on)
            tip = f"{proto.upper()} · 端口 {w._proto_ports[proto]}\n左键开关 · 右键修改端口"
            if proto == "airplay" and audio_on:
                tip += "\n🎙 已开启 AirPlay 音频同步录制"
            chip.setToolTip(tip)

    def toggle_capture(self) -> None:
        w = self._w
        if w._running:
            self.stop_capture()
        else:
            w._start_capture()

    def start_capture(self) -> None:
        w = self._w
        protos = [p for p in PROTOCOLS if w._proto_enabled[p]]
        if not protos:
            show_notice(w, "提示", "请至少启用一个协议（DLNA / AirPlay / Cast）")
            return

        used: dict[int, str] = {}
        for p in protos:
            port = w._proto_ports[p]
            if port in used:
                show_notice(w, "端口冲突", f"{used[port].upper()} 与 {p.upper()} 端口冲突（均为 {port}），请修改")
                return
            used[port] = p

        audio_output = None
        if w._config.get("audio_record", False):
            if "airplay" not in protos:
                show_notice(w, "提示", "录制 AirPlay 音频需要启用 AirPlay 协议")
                return
            folder = (w._config.get("audio_output") or w._config.get("save_dir") or "").strip()
            if not folder:
                folder = str(Path.home() / "Videos" / "ScreenMirroringCapture")
            try:
                Path(folder).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                show_notice(w, "提示", f"无法创建音频保存目录：{exc}")
                return
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            audio_output = str(Path(folder) / f"airplay_audio_{stamp}.aac")

        explicit_bind_ip = w._bind_ip or None
        log.info(
            "启动监听：设备=%s  IP=%s  协议=%s",
            w._device_name,
            explicit_bind_ip or "自动检测",
            ",".join(protos),
        )

        w._stop_event.clear()
        w._start_error = ""
        w._active_bind_ip = ""
        w._capture_count = 0
        w._running = True
        w._start_btn.set_mode("working")
        w._tray.setToolTip("投屏捕获 · 正在启动…")
        w._tray_act_toggle.setText("停止监听")
        self.sync_receiver_header()

        ports = dict(w._proto_ports)
        device_name = w._device_name
        dlna_port = ports.get("dlna", _DEFAULT_PORTS["dlna"])
        airplay_port = ports.get("airplay", _DEFAULT_PORTS["airplay"])
        cast_port = ports.get("cast", _DEFAULT_PORTS["cast"])

        def worker() -> None:
            try:
                def on_url(url: str) -> None:
                    w._bridge.urlCaptured.emit(url)

                def on_started(bound_ip: str, started_protos: list[str]) -> None:
                    log.info(
                        "监听已就绪：设备=%s  IP=%s  协议=%s",
                        device_name,
                        bound_ip,
                        ",".join(started_protos),
                    )
                    w._bridge.captureReady.emit(bound_ip)

                _mw().capture(
                    name=device_name,
                    port=dlna_port,
                    airplay_port=airplay_port,
                    cast_port=cast_port,
                    protocols=protos,
                    bind_ip=explicit_bind_ip,
                    stop_event=w._stop_event,
                    on_url=on_url,
                    on_started=on_started,
                    audio_output=audio_output,
                    continuous=w._continuous_event.is_set,
                )
            except Exception as exc:
                log.error("捕获服务启动/运行异常: %s", exc)
                w._bridge.captureFailed.emit(str(exc))
            finally:
                w._bridge.captureStopped.emit()

        w._capture_thread = threading.Thread(target=worker, daemon=True)
        w._capture_thread.start()

    def stop_capture(self) -> None:
        w = self._w
        w._stop_event.set()
        w._start_btn.set_mode("working")

    def on_capture_ready(self, bind_ip: str) -> None:
        w = self._w
        if not w._running:
            return
        w._active_bind_ip = bind_ip
        w._start_btn.set_mode("running")
        self.sync_start_btn_tooltip()
        mode_txt = "持续监听中" if w._continuous_event.is_set() else "等待投屏"
        w._tray.setToolTip(f"投屏捕获 · {mode_txt} ({bind_ip})")
        self.sync_receiver_header()
        w._net_monitor.start(initial_ip=bind_ip)

    def on_capture_failed(self, err: str) -> None:
        w = self._w
        w._start_error = err

    def on_capture_stopped(self) -> None:
        w = self._w
        w._net_monitor.stop()
        w._running = False
        w._active_bind_ip = ""
        w._start_btn.set_mode("idle")
        self.sync_start_btn_tooltip()
        w._tray_act_toggle.setText("开始监听")
        if w._start_error:
            w._tray.setToolTip("投屏捕获 · 启动失败")
            w._toast.show_message(f"启动失败：{w._start_error}")
            self._pending_hot_restart = False
            self._hot_restarting = False
        else:
            w._tray.setToolTip("投屏捕获 · 未监听")
        self.sync_receiver_header()

        if self._pending_hot_restart:
            self._pending_hot_restart = False
            if w._closing:
                self._hot_restarting = False
                return
            w._refresh_adapters_data()
            QTimer.singleShot(150, self._finish_hot_restart)

    def _finish_hot_restart(self) -> None:
        w = self._w
        self._hot_restarting = False
        if w._closing or w._running:
            return
        w._start_capture()

    def cancel_hot_restart(self) -> None:
        self._pending_hot_restart = False
        self._hot_restarting = False

    def hot_restart_capture(self, reason: str = "") -> bool:
        """Safely stop and re-bind active receivers (guarded against re-entrancy)."""
        w = self._w
        if w._closing or not w._running or self._hot_restarting:
            return False
        self._hot_restarting = True
        self._pending_hot_restart = True
        msg = f"{reason}，正在热重启监听…" if reason else "正在热重启监听…"
        log.info("触发热重启监听：%s", reason or "手动")
        w._toast.show_message(msg)
        self.stop_capture()
        return True

    def on_network_health_event(self, event) -> None:
        """React to LAN IP change or system sleep/resume while capture is active."""
        w = self._w
        if w._closing or not w._running:
            return
        detail = getattr(event, "detail", "") or "网络环境变化"
        log.warning("网络自愈监控触发：%s", detail)
        w._refresh_adapters_data()
        auto_heal = bool(w._config.get("auto_hot_restart", True))
        if auto_heal and (w._continuous_event.is_set() or getattr(event, "kind", "") in ("network_changed", "sleep_resume")):
            self.hot_restart_capture(detail)
        else:
            w._toast.show_message(f"{detail}（可在 ☰ 更多中热重启监听）")

    def on_url_captured(self, url: str) -> None:
        w = self._w
        w._capture_count += 1
        self.load_url_to_ui(url, record_history=True)
        w._toast.show_message("捕获到新的视频流")
        if w._effective_auto_play_player():
            w._player_bar_ctrl.try_auto_play(url)

    def load_url_to_ui(self, url: str, *, record_history: bool, remark: str = "", selected_uid: str = "") -> None:
        w = self._w
        w._current_url = url
        w._current_remark = remark
        w._selected_uid = selected_uid
        w._stream_duration = None
        w._url_edit.setText(url)
        w._url_edit.setToolTip(wrap_url_lines(url))

        if record_history:
            info = w._stream_info_cache.get(url, {})
            _add_history_record(url, info, remark=remark)
            w._history_records = _load_history()
            item = w._player_bar_ctrl.append_to_playlist(url, remark)
            if item is not None:
                w._selected_uid = str(item.get("uid", ""))

        w._sync_hero_state()
        if record_history:
            self.refresh_stream_list()
        else:
            w._stream_list.set_selected_url(url, uid=w._selected_uid)
        w._probe_url_async(url)

    def sync_hero_state(self) -> None:
        w = self._w
        has_url = bool(w._current_url)
        can_record = has_url
        w._btn_copy.setEnabled(has_url)
        w._btn_record.setEnabled(can_record)
        w._btn_record.setToolTip(
            "加入录制队列（当前录制完成后自动接续）" if w._recording else "录制当前流"
        )
        w._lbl_stream_info.set_record_enabled(can_record)
        w._meta_row_widget.setVisible(has_url)

        if has_url:
            cached = w._stream_info_cache.get(w._current_url)
            if cached:
                w._lbl_stream_info.setText(_format_stream_summary(cached))
                w._lbl_stream_info.setVisible(True)
            else:
                w._lbl_stream_info.setText("探测流信息…")
                w._lbl_stream_info.setVisible(True)
        w._dock_manager.sync_splitter_top_floor(enforce_sizes=True)

        can_play = has_url or bool(w._playlist_urls)
        for i in range(w._players_layout.count()):
            widget = w._players_layout.itemAt(i).widget()
            if widget is None:
                continue
            if isinstance(widget, PlayerIconButton):
                widget.setEnabled(True)
                widget.set_playable(can_play)
            else:
                widget.setEnabled(True if widget.property("always_enabled") else can_play)

    def probe_url_async(self, url: str) -> None:
        w = self._w
        if not url:
            return
        cached = w._probe_service.get_cached(url)
        if cached is not None:
            w._stream_duration = cached.get("duration_sec")
            w._sync_hero_state()
            return
        w._probe_service.probe_async(
            url,
            lambda u, info, seq: w._bridge.streamInfoReady.emit(u, info, seq),
        )

    def on_stream_info_ready(self, url: str, info: dict, seq: int) -> None:
        w = self._w
        is_current, cached_updated, has_error = w._probe_service.commit_result(url, info, seq)
        if cached_updated:
            # Sync metadata into playlist and history
            for entry in w._playlist_urls:
                if entry.get("url") == url:
                    for k in _META_FIELDS:
                        if info.get(k):
                            entry[k] = info[k]
            with _HISTORY_LOCK:
                records = _load_history()
                changed = False
                for rec in reversed(records):
                    if rec.get("url") == url:
                        for k in _META_FIELDS:
                            if info.get(k):
                                rec[k] = info[k]
                        changed = True
                        break
                if changed:
                    _save_history(records)
                    w._history_records = records
            self.refresh_stream_list()

        if is_current and url == w._current_url:
            if has_error:
                w._stream_duration = None
                w._lbl_stream_info.setText(_format_stream_summary(info))
            elif info:
                w._stream_duration = info.get("duration_sec")
                w._lbl_stream_info.setText(_format_stream_summary(info))
            else:
                w._stream_duration = None
                w._lbl_stream_info.setText("实时流 / 未知格式")
            w._dock_manager.sync_splitter_top_floor(enforce_sizes=True)

    def update_remark_everywhere(self, url: str, remark: str, record_id: int | None = None) -> None:
        w = self._w
        if url == w._current_url:
            w._current_remark = remark
        for entry in w._playlist_urls:
            if entry.get("url") == url:
                entry["remark"] = remark
        with _HISTORY_LOCK:
            records = _load_history()
            for rec in reversed(records):
                if (record_id is not None and rec.get("id") == record_id) or (record_id is None and rec.get("url") == url):
                    rec["remark"] = remark
                    break
            _save_history(records)
            w._history_records = records
        w._sync_hero_state()
        self.refresh_stream_list()

    def refresh_stream_list(self) -> None:
        w = self._w
        w._stream_list.set_data(
            queue_items=w._playlist_urls,
            history_items=w._history_records,
            selected_url=w._current_url,
            selected_uid=w._selected_uid,
            player_names=list(w._config.get("players", {}).keys()),
            ipc_mode=_get_ipc_mode(w._config),
            auto_dedupe=bool(w._config.get("auto_dedupe", False)),
        )

    def on_list_item_selected(self, item: dict, is_history: bool) -> None:
        w = self._w
        url = item.get("url", "")
        if not url:
            return
        uid = _item_uid(item, is_history=is_history)
        self.load_url_to_ui(url, record_history=False, remark=item.get("remark", ""), selected_uid=uid)

    def on_list_item_play(self, item: dict) -> None:
        w = self._w
        url = item.get("url", "")
        if not url:
            return
        players = list(w._config.get("players", {}).keys())
        target = w._config.get("auto_play_player", "")
        if target not in players:
            target = players[0] if players else ""
        if not target:
            w._copy_text(url, "未配置播放器，已复制链接")
            return
        w._player_bar_ctrl.play_single_url(target, url)

    def on_list_item_record(self, item: dict) -> None:
        w = self._w
        url = item.get("url", "")
        if not url:
            return
        self.load_url_to_ui(url, record_history=False, remark=item.get("remark", ""))
        w._player_bar_ctrl.on_record_click()

    def on_list_item_remark(self, item: dict, is_history: bool) -> None:
        w = self._w
        val = ask_text(w, "修改备注", "请输入新的备注内容：", item.get("remark", ""))
        if val is None:
            return
        self.update_remark_everywhere(item.get("url", ""), val, record_id=item.get("id") if is_history else None)
        w._toast.show_message("备注已更新")

    def on_history_add_to_queue(self, item: dict) -> None:
        w = self._w
        w._player_bar_ctrl.append_to_playlist(item.get("url", ""), item.get("remark", ""))
        self.refresh_stream_list()
        w._sync_hero_state()
        w._toast.show_message("已加入本次队列")

    def on_list_item_delete(self, item: dict, is_history: bool) -> None:
        w = self._w
        label = (item.get("remark") or "").strip() or (item.get("url") or "").strip()
        if "://" in label:
            label = wrap_url_lines(label, width=48, max_lines=3)
        elif len(label) > 64:
            label = label[:42] + "…" + label[-18:]
        title = "删除历史记录" if is_history else "删除队列项"
        msg = (
            f"确定要删除这条捕获历史吗？\n{label}"
            if is_history
            else f"确定要从本次队列中移除这条链接吗？\n{label}"
        )
        if not _mw().ask_yes_no(w, title, msg, danger=True):
            return
        if is_history:
            rec_id = item.get("id")
            with _HISTORY_LOCK:
                if rec_id is not None:
                    records = [r for r in _load_history() if r.get("id") != rec_id]
                else:
                    uid = item.get("uid")
                    records = [r for r in _load_history() if (uid is None or r.get("uid") != uid)]
                _save_history(records)
                w._history_records = records
        else:
            uid = item.get("uid")
            if uid is not None and str(uid) != "":
                w._playlist_urls = [e for e in w._playlist_urls if e.get("uid") != uid]
            else:
                w._playlist_urls = [e for e in w._playlist_urls if e is not item]
            w._player_bar_ctrl.write_playlist()
        self.refresh_stream_list()
        w._sync_hero_state()

    def dedupe_queue(self) -> None:
        w = self._w
        seen: set[str] = set()
        out = []
        for e in w._playlist_urls:
            u = e.get("url", "")
            if u not in seen:
                seen.add(u)
                out.append(e)
        removed = len(w._playlist_urls) - len(out)
        if removed == 0:
            w._toast.show_message("队列中无重复项")
            return
        w._playlist_urls = out
        w._player_bar_ctrl.write_playlist()
        self.refresh_stream_list()
        w._toast.show_message(f"已移除 {removed} 条重复链接")

    def clear_list(self, is_history: bool) -> None:
        w = self._w
        if is_history:
            if not w._history_records:
                return
            if not _mw().ask_yes_no(w, "清空历史", "确定要清空全部捕获历史吗？", danger=True):
                return
            with _HISTORY_LOCK:
                _save_history([])
                w._history_records = []
            self.refresh_stream_list()
            w._toast.show_message("捕获历史已清空")
        else:
            if not w._playlist_urls:
                return
            if not _mw().ask_yes_no(
                w,
                "清空队列",
                f"确定要清空本次队列中的全部 {len(w._playlist_urls)} 条链接吗？",
                danger=True,
            ):
                return
            w._player_bar_ctrl.stop_player()
            w._playlist_urls.clear()
            self.refresh_stream_list()
            w._sync_hero_state()
            w._toast.show_message("本次队列已清空")
