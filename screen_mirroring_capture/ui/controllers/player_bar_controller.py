"""PlayerBarController: player icon bar, drag-reorder, launch/IPC, and stream recording."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QSize, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QDialog, QMenu

from ...media import _make_playlist_item
from ...services.recorder_service import DEFAULT_RECORD_TEMPLATE, RecordJobEvent, RecordTask
from ...storage import (
    _find_tool,
    _get_player_icon,
    _get_player_manual_protocol,
    _get_player_path,
    _get_player_protocol,
    _load_history,
    _save_config,
    default_videos_dir,
)
from ..dialogs import RecordDialog, ask_stop_recording, show_notice
from ..theme import (
    ERROR,
    SUCCESS,
    TEXT_BUTTON,
    TEXT_PRIMARY,
    make_vector_icon,
    resolve_player_icon,
)
from ..widgets.buttons import RoundButton
from ..widgets.flow import AddPlayerButton, PlayerIconButton

if TYPE_CHECKING:
    from ..main_window import MainWindow

log = logging.getLogger(__name__)


class PlayerBarController:
    """Coordinates player buttons, drag-reordering, playback/IPC dispatch, and FFmpeg recording."""

    def __init__(self, window: MainWindow) -> None:
        self._w = window
        # Unified job-ID keyed registry for active recordings driven by RecordJobEvent.
        self._active_jobs: dict[str, str] = {}        # job_id -> output path
        self._output_to_job_id: dict[str, str] = {}   # output path -> job_id
        self._banner_job_id: str = ""                 # job_id bound to the main rec_strip banner

    def _register_job(self, job_id: str, output: str) -> None:
        if not job_id:
            return
        self._active_jobs[job_id] = output
        if output:
            self._output_to_job_id[output] = job_id

    def _unregister_job(self, *, job_id: str = "", output: str = "") -> str:
        jid = job_id or (self._output_to_job_id.get(output, "") if output else "")
        if jid:
            old_out = self._active_jobs.pop(jid, output)
            if old_out:
                self._output_to_job_id.pop(old_out, None)
        if output:
            self._output_to_job_id.pop(output, None)
        if jid and jid == self._banner_job_id:
            self._banner_job_id = ""
        elif not jid and output and self._banner_job_id and self._active_jobs.get(self._banner_job_id) == output:
            self._banner_job_id = ""
        return jid

    def _resolve_job_id(self, target: str | None) -> str | None:
        if not target:
            return self._banner_job_id or next(iter(self._active_jobs), None)
        if target in self._active_jobs:
            return target
        return self._output_to_job_id.get(target, target)

    @property
    def _banner_output(self) -> str:
        return self._active_jobs.get(self._banner_job_id, "")

    def resolve_player_icon(self, player_entry) -> QIcon:
        w = self._w
        raw_path = _get_player_path(player_entry).strip()
        icon_path = _get_player_icon(player_entry).strip()
        key = (raw_path, icon_path)
        if key in w._player_icon_cache:
            return w._player_icon_cache[key]
        icon = resolve_player_icon(raw_path, icon_path, size=32)
        w._player_icon_cache[key] = icon
        return icon

    def refresh_player_buttons(self) -> None:
        w = self._w
        w._drag_player_btn = None
        w._drag_initial_order = []
        while w._players_layout.count():
            child = w._players_layout.takeAt(0)
            widget = child.widget() if child is not None else None
            if widget is not None:
                widget.deleteLater()

        players = w._config.get("players", {})
        auto_target = w._effective_auto_play_player()

        container = w._players_area.content_widget
        for name, entry in players.items():
            is_auto = name == auto_target
            btn = PlayerIconButton(
                self.resolve_player_icon(entry),
                size=34,
                active=is_auto,
                player_name=name,
                parent=container,
            )
            tip = (
                f"{name}（自动播放已开启）\n左键播放 · 长按拖动排序 · 右键取消自动播放/编辑/删除"
                if is_auto
                else f"{name}\n左键播放 · 长按拖动排序 · 右键设为自动播放/编辑/删除"
            )
            btn.setToolTip(tip)
            btn.clicked.connect(lambda _=False, n=name: self.on_player_btn_click(n))
            btn.rightClicked.connect(lambda pos, n=name: self.show_player_context_menu(n, pos))
            btn.dragStarted.connect(w._on_player_drag_started)
            btn.dragMoved.connect(w._on_player_drag_moved)
            btn.dragFinished.connect(w._on_player_drag_finished)
            w._players_layout.addWidget(btn)
            btn.show()

        if players:
            btn_add_icon = AddPlayerButton(size=34, parent=container)
            btn_add_icon.setToolTip("添加播放器")
            btn_add_icon.setProperty("always_enabled", True)
            btn_add_icon.clicked.connect(w._add_player_inline)
            w._players_layout.addWidget(btn_add_icon)
            btn_add_icon.show()
        else:
            btn_add = RoundButton("+ 添加播放器", variant="subtle", height=26, parent=container)
            btn_add.setIcon(make_vector_icon("player", size=14, color=TEXT_BUTTON))
            btn_add.setIconSize(QSize(14, 14))
            btn_add.setProperty("always_enabled", True)
            btn_add.clicked.connect(w._add_player_inline)
            w._players_layout.addWidget(btn_add)
            btn_add.show()

        w._players_area.sync_height()
        QTimer.singleShot(0, w._players_area.sync_height)
        w._sync_hero_state()

    def current_player_button_names(self) -> list[str]:
        w = self._w
        names: list[str] = []
        for i in range(w._players_layout.count()):
            item = w._players_layout.itemAt(i)
            widget = item.widget() if item is not None else None
            if isinstance(widget, PlayerIconButton) and widget.player_name:
                names.append(widget.player_name)
        return names

    def on_player_drag_started(self, btn: PlayerIconButton, _global_pos: QPointF) -> None:
        w = self._w
        w._drag_player_btn = btn
        w._drag_initial_order = self.current_player_button_names()

    def on_player_drag_moved(self, btn: PlayerIconButton, global_pos: QPointF) -> None:
        w = self._w
        if btn is not w._drag_player_btn:
            return
        btns: list[PlayerIconButton] = []
        for i in range(w._players_layout.count()):
            item = w._players_layout.itemAt(i)
            widget = item.widget() if item is not None else None
            if isinstance(widget, PlayerIconButton):
                btns.append(widget)
        if btn not in btns or len(btns) < 2:
            return

        # Auto-scroll vertically if dragging near top/bottom edge with >2 rows
        vbar = w._players_area.verticalScrollBar()
        if vbar is not None and vbar.maximum() > 0:
            vp_pos = w._players_area.viewport().mapFromGlobal(global_pos.toPoint())
            vp_h = w._players_area.viewport().height()
            if vp_pos.y() < 12:
                vbar.setValue(vbar.value() - 10)
            elif vp_pos.y() > vp_h - 12:
                vbar.setValue(vbar.value() + 10)

        cur_idx = btns.index(btn)
        local_pos = w._players_area.content_widget.mapFromGlobal(global_pos.toPoint())
        lx, ly = local_pos.x(), local_pos.y()
        min_cy = min(item.geometry().center().y() for item in btns)
        max_cy = max(item.geometry().center().y() for item in btns)
        clamped_y = max(min_cy, min(max_cy, ly))

        target_idx = 0
        for pbtn in btns:
            if pbtn is btn:
                continue
            g = pbtn.geometry()
            if g.bottom() + 2 < clamped_y:
                target_idx += 1
            elif g.top() - 3 <= clamped_y <= g.bottom() + 2 and g.center().x() < lx:
                target_idx += 1

        if target_idx != cur_idx:
            w._players_layout.moveWidget(btn, target_idx)
            w._players_area.sync_height()

    def on_player_drag_finished(self, btn: PlayerIconButton, _global_pos: QPointF) -> None:
        w = self._w
        if btn is not w._drag_player_btn:
            return
        w._drag_player_btn = None
        new_order = self.current_player_button_names()
        initial_order = w._drag_initial_order
        w._drag_initial_order = []
        if not new_order or new_order == initial_order:
            return
        players = w._config.get("players", {})
        ordered = {k: players[k] for k in new_order if k in players}
        for k, v in players.items():
            if k not in ordered:
                ordered[k] = v
        w._config["players"] = ordered
        _save_config(w._config)
        w._capture_ctrl.refresh_stream_list()
        w._toast.show_message("已保存播放器顺序")

    def show_player_context_menu(self, player_name: str, global_pos: QPointF) -> None:
        w = self._w
        players = w._config.get("players", {})
        if player_name not in players:
            return
        menu = QMenu(w)
        act_edit = menu.addAction("编辑播放器…")
        is_auto_target = w._effective_auto_play_player() == player_name
        act_auto = menu.addAction("取消自动播放" if is_auto_target else "设为自动播放目标")
        menu.addSeparator()
        act_del = menu.addAction("删除播放器")

        chosen = menu.exec(global_pos.toPoint())
        if chosen is act_edit:
            w._edit_player_inline(player_name)
        elif chosen is act_auto:
            w._set_auto_play_player("" if is_auto_target else player_name)
        elif chosen is act_del:
            w._delete_player_inline(player_name)

    def add_player_inline(self) -> None:
        w = self._w
        dlg_cls = w.player_edit_dialog_cls()
        dlg = dlg_cls("添加播放器", parent=w)
        if dlg.exec() == int(QDialog.DialogCode.Accepted) and dlg.result_data:
            name, path, ap, mp, icon_path = dlg.result_data
            entry = {"path": path, "protocol": ap, "manual_protocol": mp}
            if icon_path:
                entry["icon"] = icon_path
            players = w._config.setdefault("players", {})
            players[name] = entry
            _save_config(w._config)
            self.on_players_changed()
            w._toast.show_message(f"已添加播放器：{name}")

    def edit_player_inline(self, old_name: str) -> None:
        w = self._w
        players = w._config.setdefault("players", {})
        if old_name not in players:
            return
        entry = players[old_name]
        dlg_cls = w.player_edit_dialog_cls()
        dlg = dlg_cls(
            "编辑播放器",
            name=old_name,
            path=_get_player_path(entry),
            auto_proto=_get_player_protocol(entry),
            manual_proto=_get_player_manual_protocol(entry),
            icon_path=_get_player_icon(entry),
            parent=w,
        )
        if dlg.exec() == int(QDialog.DialogCode.Accepted) and dlg.result_data:
            new_name, path, ap, mp, icon_path = dlg.result_data
            updated = {"path": path, "protocol": ap, "manual_protocol": mp}
            if icon_path:
                updated["icon"] = icon_path
            new_dict = {}
            for k, v in players.items():
                if k == old_name:
                    new_dict[new_name] = updated
                elif k != new_name:
                    new_dict[k] = v
            players.clear()
            players.update(new_dict)
            if w._config.get("auto_play_player") == old_name:
                w._config["auto_play_player"] = new_name
            _save_config(w._config)
            self.on_players_changed()
            w._toast.show_message(f"已更新播放器：{new_name}")

    def delete_player_inline(self, player_name: str) -> None:
        w = self._w
        players = w._config.setdefault("players", {})
        if player_name not in players:
            return
        if not w.ask_yes_no_dialog(w, "删除播放器", f"确定要删除播放器「{player_name}」吗？", danger=True):
            return
        players.pop(player_name, None)
        if w._config.get("auto_play_player") == player_name:
            w._config["auto_play_player"] = ""
            w._config["auto_play"] = False
        _save_config(w._config)
        self.on_players_changed()
        w._toast.show_message(f"已删除播放器：{player_name}")

    def on_players_changed(self) -> None:
        w = self._w
        w._player_icon_cache.clear()
        w._refresh_player_buttons()
        w._capture_ctrl.refresh_stream_list()

    def on_player_btn_click(self, player_name: str) -> None:
        w = self._w
        if not w._player_service.allow_manual_click(w._config):
            return
        url = w._current_url or (w._playlist_urls[0]["url"] if w._playlist_urls else "")
        if not url:
            return
        if not self.launch_player(player_name, url, manual=True):
            show_notice(w, "启动失败", f"未能启动播放器 {player_name}，请检查路径配置", kind="error")

    def try_auto_play(self, url: str) -> None:
        w = self._w
        if not w._player_service.allow_auto_play(url):
            return
        player = w._effective_auto_play_player()
        if player:
            self.launch_player(player, url, manual=False)

    def launch_player(self, player_name: str, url: str, *, manual: bool) -> bool:
        w = self._w
        if not any(i["url"] == url for i in w._playlist_urls):
            self.append_to_playlist(url)
            w._capture_ctrl.refresh_stream_list()
        return w._player_service.launch(
            w._config,
            player_name,
            url,
            w._playlist_urls,
            manual=manual,
        )

    def play_single_url(self, player_name: str, url: str) -> bool:
        w = self._w
        ok, reason = w._player_service.play_single(w._config, player_name, url)
        if not ok and reason == "executable_not_found":
            show_notice(w, "提示", f"未找到播放器 {player_name}，请检查路径")
        return ok

    def on_mpv_exited(self, gen: int) -> None:
        w = self._w
        w._player_service.on_mpv_exited(gen)

    def stop_player(self) -> None:
        w = self._w
        w._player_service.stop_all()

    def append_to_playlist(
        self,
        url: str,
        remark: str = "",
        *,
        recorded: bool = False,
        output: str = "",
    ) -> dict | None:
        w = self._w
        if not url and not output:
            return None
        cached = w._stream_info_cache.get(url) if url else None
        item = _make_playlist_item(url, remark=remark, info=cached)
        if recorded:
            item["recorded"] = True
            if output:
                item["output"] = str(output)
        w._next_queue_uid += 1
        item["uid"] = f"q:{w._next_queue_uid}"
        w._playlist_urls.append(item)
        return item

    def write_playlist(self) -> None:
        w = self._w
        w._player_service.write_playlist(w._playlist_urls)

    def on_record_click(self, *, duration_hint: float | None = None, host=None) -> None:
        w = self._w
        if not w._current_url:
            return
        parent_win = host or w
        ffmpeg = _find_tool("ffmpeg")
        if not ffmpeg:
            show_notice(parent_win, "未找到 ffmpeg", "录制功能需要 ffmpeg，请将其放入 PATH 或播放器同目录", kind="error")
            return
        save_dir = (w._config.get("save_dir") or "").strip() or default_videos_dir()
        tpl = str(w._config.get("record_filename_template", "") or DEFAULT_RECORD_TEMPLATE)
        cached_info = w._stream_info_cache.get(w._current_url) or {}
        resolution = str(cached_info.get("resolution", "") or "")
        proto = "hls" if ".m3u8" in w._current_url.lower() else (
            "flv" if ".flv" in w._current_url.lower() else "http"
        )
        effective_duration = (
            w._stream_duration
            or (float(cached_info["duration_sec"]) if cached_info.get("duration_sec") else None)
            or (float(duration_hint) if (duration_hint and duration_hint > 0) else None)
        )
        dlg = RecordDialog(
            parent_win,
            w._current_url,
            save_dir,
            effective_duration,
            template=tpl,
            remark=w._current_remark,
            resolution=resolution,
            proto=proto,
            is_recording=w._recording,
        )
        if dlg.exec() == int(QDialog.DialogCode.Accepted) and dlg.result_tuple:
            if dlg.selected_template and dlg.selected_template != w._config.get("record_filename_template"):
                w._config["record_filename_template"] = dlg.selected_template
                _save_config(w._config)
            rec_url, output, duration = dlg.result_tuple
            try:
                Path(output).parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                show_notice(parent_win, "无法创建保存目录", f"无法创建录制目录：{exc}", kind="error")
                return
            if w._recording:
                task = RecordTask(
                    url=rec_url,
                    output=output,
                    duration=duration,
                    ffmpeg=ffmpeg,
                    remark=w._current_remark,
                )
                started = w._recorder_service.enqueue(
                    task,
                    on_progress=lambda text, pct: w._bridge.recordProgress.emit(text, pct),
                    on_job_progress=lambda out, text, pct: w._bridge.recordJobProgress.emit(out, text, pct),
                    on_finished=lambda ok, msg, out: w._bridge.recordFinished.emit(ok, msg, out),
                    on_next_started=lambda next_task: w._bridge.recordQueueStarted.emit(next_task),
                    on_job_event=lambda ev: w._bridge.recordJobEvent.emit(ev),
                    popen_fn=subprocess.Popen,
                )
                if not started:
                    q_size = w._recorder_service.queue_size
                    w._capture_ctrl.refresh_stream_list()
                    w._toast.show_message(f"已加入录制队列（待录 {q_size} 项）")
                else:
                    self._bind_started_job(task.job_id, task.output, task.duration)
            else:
                w._start_recording(rec_url, output, duration, ffmpeg)

    def _bind_started_job(self, job_id: str, output: str, duration: float | None) -> None:
        w = self._w
        self._register_job(job_id, output)
        if not self._banner_job_id or self._banner_job_id == job_id:
            self._show_recording_strip(output, duration, job_id=job_id)
        else:
            w._stream_list.upsert_extra_active_job(output, duration)
            w._stream_list.set_recording_active(True)
            w._stream_list.switch_to_tab("recorded")
            w._capture_ctrl.refresh_stream_list()

    def _show_recording_strip(self, output: str, duration: float | None, *, job_id: str = "") -> None:
        w = self._w
        effective_id = job_id or self._output_to_job_id.get(output) or output
        self._register_job(effective_id, output)
        self._banner_job_id = effective_id
        has_url = bool(w._current_url)
        w._lbl_stream_info.set_record_enabled(has_url)
        w._btn_open_rec_dir.setVisible(False)
        w._btn_pause_rec.set_glyph("pause")
        w._btn_pause_rec.setToolTip("暂停录制")
        w._btn_pause_rec.setVisible(True)
        w._btn_stop_rec.setVisible(True)
        w._stream_list.btn_dismiss_rec.setVisible(False)
        w._stream_list.set_rec_status_style("active")
        w._rec_progress.setRange(0, 100 if (duration and duration > 0) else 0)
        w._rec_progress.setValue(0)
        w._lbl_rec_name.setText(Path(output).name)
        w._lbl_rec_name.setToolTip(str(output))
        w._lbl_rec_info.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        w._lbl_rec_info.setText("准备录制…")
        w._lbl_rec_info.setToolTip(str(output))
        w._stream_list.set_recording_active(True)
        w._stream_list.set_rec_strip_active(True)
        w._stream_list.switch_to_tab("recorded")
        w._capture_ctrl.refresh_stream_list()
        w._dock_manager.sync_splitter_top_floor(enforce_sizes=True)

    def on_record_queue_started(self, task: object) -> None:
        if isinstance(task, RecordTask):
            self._bind_started_job(task.job_id, task.output, task.duration)

    def start_recording(self, url: str, output: str, duration: float | None, ffmpeg: str) -> None:
        w = self._w
        self._show_recording_strip(output, duration)

        try:
            job_id = w._recorder_service.start(
                url,
                output,
                duration,
                ffmpeg,
                on_progress=lambda text, pct: w._bridge.recordProgress.emit(text, pct),
                on_job_progress=lambda out, text, pct: w._bridge.recordJobProgress.emit(out, text, pct),
                on_finished=lambda ok, msg, out: w._bridge.recordFinished.emit(ok, msg, out),
                on_job_event=lambda ev: w._bridge.recordJobEvent.emit(ev),
                popen_fn=subprocess.Popen,
                remark=w._current_remark,
            )
            # Re-key banner from provisional output key to the real immutable job_id.
            actual_out = w._recorder_service.last_output_path or output
            self._unregister_job(output=output)
            self._register_job(job_id, actual_out)
            self._banner_job_id = job_id
        except OSError as exc:
            self._unregister_job(output=output)
            w._lbl_stream_info.set_record_enabled(bool(w._current_url))
            w._stream_list.set_rec_strip_active(False)
            w._dock_manager.sync_splitter_top_floor(enforce_sizes=True)
            show_notice(w, "录制失败", f"无法创建输出目录：{exc}", kind="error")

    def _apply_banner_progress(self, text: str, pct: int) -> None:
        w = self._w
        w._lbl_rec_info.setText(text)
        if pct >= 0:
            w._rec_progress.setRange(0, 100)
            w._rec_progress.setValue(pct)

    def on_record_job_event(self, event: object) -> None:
        """Unified RecordJobEvent handler keyed by immutable job_id."""
        if not isinstance(event, RecordJobEvent):
            return
        w = self._w
        jid = event.job_id
        out = event.output
        if event.state == "started":
            self._register_job(jid, out)
            if not self._banner_job_id:
                self._banner_job_id = jid
        elif event.state == "queued":
            w._capture_ctrl.refresh_stream_list()
        elif event.state == "progress":
            self._register_job(jid, out)
            if jid == self._banner_job_id:
                self._apply_banner_progress(event.text, event.pct)
            elif out and w._stream_list.has_extra_active_job(out):
                w._stream_list.update_extra_active_progress(out, event.text, event.pct)
            elif not self._banner_job_id:
                self._banner_job_id = jid
                self._apply_banner_progress(event.text, event.pct)
        elif event.state == "paused":
            if out and w._stream_list.has_extra_active_job(out):
                w._stream_list.set_extra_active_paused(out, True)
            elif jid == self._banner_job_id:
                w._btn_pause_rec.set_glyph("play")
                w._btn_pause_rec.setToolTip("继续录制")
                w._stream_list.set_rec_status_style("paused")
        elif event.state == "resumed":
            if out and w._stream_list.has_extra_active_job(out):
                w._stream_list.set_extra_active_paused(out, False)
            elif jid == self._banner_job_id:
                w._btn_pause_rec.set_glyph("pause")
                w._btn_pause_rec.setToolTip("暂停录制")
                w._stream_list.set_rec_status_style("active")
        elif event.state == "finalizing":
            if out and w._stream_list.has_extra_active_job(out):
                w._stream_list.set_extra_active_info(out, event.text or "正在封装文件…")
            elif jid == self._banner_job_id:
                w._lbl_rec_info.setText(event.text or "正在封装文件…")
        elif event.state == "finished":
            if jid != self._banner_job_id:
                self._unregister_job(job_id=jid, output=out)

    def on_record_progress(self, text: str, pct: int) -> None:
        if not self._banner_job_id:
            return
        self._apply_banner_progress(text, pct)

    def on_record_job_progress(self, output: str, text: str, pct: int) -> None:
        w = self._w
        jid = self._output_to_job_id.get(output, "")
        if w._stream_list.has_extra_active_job(output):
            w._stream_list.update_extra_active_progress(output, text, pct)
            return
        if self._banner_job_id and (jid == self._banner_job_id or output == self._banner_output):
            self._apply_banner_progress(text, pct)
            return
        if not self._banner_job_id:
            self._register_job(jid or output, output)
            self._banner_job_id = jid or output
            self._apply_banner_progress(text, pct)

    def on_record_finished(self, ok: bool, msg: str, output: str) -> None:
        w = self._w
        is_extra = w._stream_list.has_extra_active_job(output)
        if is_extra:
            self._unregister_job(output=output)
            w._stream_list.remove_extra_active_job(output)
            still_recording = w._recorder_service.is_recording
            w._stream_list.set_recording_active(still_recording)
            w._history_records = _load_history()
            w._capture_ctrl.refresh_stream_list()
            w._sync_hero_state()
            if ok and msg.startswith("已停止并删除"):
                w._toast.show_message("已停止录制并删除文件")
            else:
                w._toast.show_message("录制已完成" if ok else "录制失败")
            return

        if output:
            self._unregister_job(output=output)
        else:
            self._unregister_job(job_id=self._banner_job_id)
        w._btn_pause_rec.set_glyph("pause")
        w._btn_pause_rec.setToolTip("暂停录制")
        w._btn_pause_rec.setVisible(False)
        w._btn_stop_rec.setVisible(False)
        w._btn_open_rec_dir.setVisible(ok)
        w._stream_list.btn_dismiss_rec.setVisible(not ok)
        w._stream_list.set_rec_status_style("ok" if ok else "error")
        w._rec_progress.setRange(0, 100)
        w._rec_progress.setValue(100 if ok else 0)
        w._lbl_rec_info.setText(msg)
        w._lbl_rec_info.setToolTip(msg)
        w._lbl_rec_info.setStyleSheet(f"color: {SUCCESS if ok else ERROR}; background: transparent;")
        # Completed recordings appear directly as standard cards in the "录制" list;
        # keep the banner only when a recording failed so the error remains visible.
        still_recording = w._recorder_service.is_recording
        w._stream_list.set_recording_active(still_recording)
        w._stream_list.set_rec_strip_active(not ok)
        w._history_records = _load_history()
        w._capture_ctrl.refresh_stream_list()
        w._sync_hero_state()
        if ok and msg.startswith("已停止并删除"):
            w._toast.show_message("已停止录制并删除文件")
        else:
            w._toast.show_message("录制已完成" if ok else "录制失败")

    def cancel_pending_recording(self, output: str) -> None:
        w = self._w
        removed = w._recorder_service.cancel_pending(output)
        if removed is not None:
            w._capture_ctrl.refresh_stream_list()
            w._toast.show_message(f"已取消待录：{Path(removed.output).name}")

    def toggle_pause_recording(self, output: str | None = None) -> None:
        w = self._w
        target_id = self._resolve_job_id(output)
        paused = w._recorder_service.toggle_pause(target_id)
        if paused is None:
            w._toast.show_message("当前录制暂不支持暂停")
            return
        target_out = output or (self._active_jobs.get(target_id, "") if target_id else "")
        if target_out and w._stream_list.has_extra_active_job(target_out):
            w._stream_list.set_extra_active_paused(target_out, paused)
            w._toast.show_message("已暂停录制" if paused else "已继续录制")
            return
        if paused:
            w._btn_pause_rec.set_glyph("play")
            w._btn_pause_rec.setToolTip("继续录制")
            w._stream_list.set_rec_status_style("paused")
            cur = w._lbl_rec_info.text()
            if cur.startswith("录制中"):
                w._lbl_rec_info.setText("已暂停" + cur[len("录制中") :])
            elif not cur.startswith("已暂停"):
                w._lbl_rec_info.setText(f"已暂停 · {cur}" if cur else "已暂停")
            w._toast.show_message("已暂停录制")
        else:
            w._btn_pause_rec.set_glyph("pause")
            w._btn_pause_rec.setToolTip("暂停录制")
            w._stream_list.set_rec_status_style("active")
            cur = w._lbl_rec_info.text()
            if cur.startswith("已暂停"):
                w._lbl_rec_info.setText("录制中" + cur[len("已暂停") :])
            w._toast.show_message("已继续录制")

    def stop_recording(self, output: str | None = None) -> None:
        w = self._w
        target_id = self._resolve_job_id(output)
        target_out = output or (self._active_jobs.get(target_id, "") if target_id else "")
        had_queue = w._recorder_service.queue_size
        name_src = target_out or w._recorder_service.last_output_path
        out_name = Path(name_src).name if name_src else ""
        host = w._stream_list.window() or w
        confirmed, delete_file = ask_stop_recording(host, out_name, pending_count=had_queue)
        if not confirmed:
            return
        if output:
            stopped = w._recorder_service.stop_async(
                clear_queue=False,
                delete_file=delete_file,
                output=target_id or output,
            )
        else:
            stopped = w._recorder_service.stop_async(clear_queue=False, delete_file=delete_file)
        if stopped:
            text = (
                "正在停止录制并删除文件…"
                if delete_file
                else (
                    "正在停止当前录制，完成后将自动开始下一项…"
                    if had_queue > 0
                    else "正在停止录制并封装文件…"
                )
            )
            if target_out and w._stream_list.has_extra_active_job(target_out):
                w._stream_list.set_extra_active_info(target_out, text)
            else:
                w._lbl_rec_info.setText(text)

    def _reveal_recorded_path(self, raw_path: str) -> bool:
        if not raw_path:
            return False
        p = Path(raw_path)
        if sys.platform == "win32":
            if p.exists():
                subprocess.Popen(["explorer", "/select,", str(p)])
                return True
            if p.parent.is_dir():
                os.startfile(str(p.parent))
                return True
            return False
        if sys.platform == "darwin":
            if p.exists():
                subprocess.Popen(["open", "-R", str(p)])
                return True
            if p.parent.is_dir():
                subprocess.Popen(["open", str(p.parent)])
                return True
            return False
        target = p.parent if p.parent.is_dir() else (p if p.is_dir() else None)
        if target is not None:
            subprocess.Popen(["xdg-open", str(target)])
            return True
        return False

    @staticmethod
    def _open_directory(folder: Path) -> bool:
        if not folder.is_dir():
            return False
        if sys.platform == "win32":
            os.startfile(str(folder))
            return True
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(folder)])
            return True
        subprocess.Popen(["xdg-open", str(folder)])
        return True

    def open_recorded_folder(self) -> None:
        w = self._w
        if self._reveal_recorded_path(w._recorder_service.last_output_path):
            return
        folder = Path(w._effective_save_dir())
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self._open_directory(folder)

    def open_recorded_item(self, item: dict) -> None:
        w = self._w
        out_path = str(item.get("output") or "").strip()
        if not out_path:
            w._toast.show_message("未记录本地文件路径")
            return
        p = Path(out_path)
        try:
            exists = p.is_file()
        except OSError:
            exists = False
        if exists:
            if not self._reveal_recorded_path(out_path):
                w._toast.show_message("无法打开文件所在目录")
            return
        w._capture_ctrl.refresh_stream_list()
        if self._reveal_recorded_path(out_path):
            w._toast.show_message("本地文件已删除或移动，已打开所在目录")
        else:
            w._toast.show_message("本地文件已删除或移动，原目录也不存在")
