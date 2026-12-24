"""Application dialogs: History, Playlist, Record, and Player management."""

from __future__ import annotations

import logging
import queue
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, ttk
from typing import Callable

from .media import _FORMAT_OPTIONS, _detect_format, _format_duration, _get_duration
from .storage import (
    IPC_MODE_QUEUE,
    IPC_MODE_REPLACE,
    _HISTORY_LOCK,
    _IPC_MODE_HINT,
    _find_player_executable,
    _get_ipc_mode,
    _get_player_manual_protocol,
    _get_player_path,
    _get_player_protocol,
    _load_history,
    _save_config,
    _save_history,
)
from .widgets import (
    ScrollableFrame,
    ToolTip,
    TreeviewToolTip,
    WheelSelector,
    _DialogToplevel,
    _ask_yes_no,
    _bind_enter_commit,
    _new_toplevel,
    _show_protocol_help,
    _show_toast,
    _show_warning,
    _tame_combobox,
)

log = logging.getLogger(__name__)

class HistoryDialog(_DialogToplevel):
    """Dialog for viewing capture history."""

    def __init__(self, parent: tk.Tk):
        super().__init__(parent)
        self.title("捕获历史")
        self.resizable(True, True)
        self.minsize(500, 400)
        self.grab_set()

        self._parent = parent
        self._records = _load_history()

        # Buttons at bottom
        frm_btn = ttk.Frame(self, padding=8)
        frm_btn.pack(fill="x", side="bottom")
        ttk.Button(frm_btn, text="清空捕获历史", command=self._clear_history).pack(side="left", padx=4)
        self._confirm_btn = ttk.Button(frm_btn, text="加载", command=self._confirm_and_close, width=8, state="disabled")
        self._confirm_btn.pack(side="right", padx=4)
        self._add_to_playlist_btn = ttk.Button(frm_btn, text="加入播放列表", command=self._add_to_playlist, width=10, state="disabled")
        self._add_to_playlist_btn.pack(side="right", padx=4)
        ttk.Button(frm_btn, text="关闭", command=self.destroy, width=8).pack(side="right", padx=4)

        # Treeview
        columns = ("time", "url", "duration", "resolution", "remark")
        self._tree = ttk.Treeview(self, columns=columns, show="headings", selectmode="browse")

        self._tree.heading("time", text="时间")
        self._tree.heading("url", text="URL")
        self._tree.heading("duration", text="时长")
        self._tree.heading("resolution", text="分辨率")
        self._tree.heading("remark", text="备注")

        self._tree.column("time", width=110, minwidth=90)
        self._tree.column("url", width=250, minwidth=150, stretch=True)
        self._tree.column("duration", width=70, minwidth=60)
        self._tree.column("resolution", width=70, minwidth=60)
        self._tree.column("remark", width=100, minwidth=60, stretch=True)

        scrollbar = ttk.Scrollbar(self, orient="vertical", command=self._tree.yview)
        self._tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")

        self._tree.pack(fill="both", expand=True)

        self._tree.bind("<Double-1>", self._on_double_click)
        self._tree.bind("<Button-3>", self._on_right_click)
        self._tree.bind("<<TreeviewSelect>>", self._on_select)
        self._tree.tag_configure("even", background="#ffffff")
        self._tree.tag_configure("odd", background="#f2f2f2")

        self._load_records()
        self._center_on_parent()
        TreeviewToolTip(self._tree)

    def destroy(self) -> None:
        self._parent.focus_set()
        super().destroy()

    def _center_on_parent(self) -> None:
        self.update_idletasks()
        dialog_w, dialog_h = 600, 450
        p = self._parent
        x = p.winfo_x() + (p.winfo_width() - dialog_w) // 2
        y = p.winfo_y() + (p.winfo_height() - dialog_h) // 2
        self.geometry(f"{dialog_w}x{dialog_h}+{x}+{y}")
        self.lift()
        self.focus()

    def _load_records(self) -> None:
        for item in self._tree.get_children():
            self._tree.delete(item)
        for i, record in enumerate(reversed(self._records)):
            tag = "even" if i % 2 == 0 else "odd"
            self._tree.insert("", "end", values=(
                record["time"],
                record["url"],
                record.get("duration", ""),
                record.get("resolution", ""),
                record.get("remark", ""),
            ), tags=(str(record["id"]), tag))

    def _get_selected_record(self) -> dict | None:
        selection = self._tree.selection()
        if not selection:
            return None
        item = self._tree.item(selection[0])
        record_id = int(item["tags"][0])
        for record in self._records:
            if record["id"] == record_id:
                return record
        return None

    def _on_select(self, event=None) -> None:
        record = self._get_selected_record()
        state = "normal" if record else "disabled"
        self._confirm_btn.configure(state=state)
        self._add_to_playlist_btn.configure(state=state)

    def _on_double_click(self, event: tk.Event) -> None:
        record = self._get_selected_record()
        if record:
            self._parent._load_url_to_ui(record["url"], record_history=False, remark=record.get("remark", ""), from_history=True)
            self.destroy()

    def _confirm_and_close(self) -> None:
        record = self._get_selected_record()
        if record:
            self._parent._load_url_to_ui(record["url"], record_history=False, remark=record.get("remark", ""), from_history=True)
            self.destroy()

    def _on_right_click(self, event: tk.Event) -> None:
        selection = self._tree.identify_row(event.y)
        if not selection:
            return
        self._tree.selection_set(selection)
        record = self._get_selected_record()
        if not record:
            return

        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="复制 URL", command=self._copy_selected_url)
        menu.add_command(label="修改备注", command=self._edit_remark_selected)
        menu.add_command(label="录制", command=self._record_selected_url)
        menu.add_command(label="加入播放列表", command=self._add_to_playlist)

        players = self._parent._config.get("players", {})
        if players:
            play_menu = tk.Menu(menu, tearoff=0)
            for name in players:
                play_menu.add_command(
                    label=f"▶ {name}",
                    command=lambda n=name, u=record["url"]: self._parent._play_single_url(n, u)
                )
            menu.add_cascade(label="播放", menu=play_menu)

        menu.add_command(label="删除", command=self._delete_selected)

        menu.tk_popup(event.x_root, event.y_root)

    def _copy_selected_url(self) -> None:
        selection = self._tree.selection()
        if not selection:
            return
        item = self._tree.item(selection[0])
        record_id = int(item["tags"][0])
        for record in self._records:
            if record["id"] == record_id:
                self.clipboard_clear()
                self.clipboard_append(record["url"])
                _show_toast(self, "URL 已复制到剪贴板")
                break

    def _delete_selected(self) -> None:
        selection = self._tree.selection()
        if not selection:
            return
        item = self._tree.item(selection[0])
        record_id = int(item["tags"][0])
        with _HISTORY_LOCK:
            # Re-read from disk so entries added in the meantime are not lost.
            records = [r for r in _load_history() if r["id"] != record_id]
            _save_history(records)
            self._records = records
        self._load_records()

    def _add_to_playlist(self) -> None:
        record = self._get_selected_record()
        if not record:
            return
        self._parent._append_to_playlist(record["url"], record.get("remark", ""))
        _show_toast(self, "已加入播放列表")

    def _edit_remark_selected(self) -> None:
        record = self._get_selected_record()
        if not record:
            return
        dialog = _new_toplevel(self)
        dialog.title("修改备注")
        dialog.resizable(False, False)

        frm = ttk.Frame(dialog, padding=16)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="备注:").pack(anchor="w")
        var = tk.StringVar(value=record.get("remark", ""))
        entry = ttk.Entry(frm, textvariable=var, width=40)
        entry.pack(fill="x", pady=(4, 12))
        entry.focus_set()
        entry.selection_range(0, "end")

        btn_frm = ttk.Frame(frm)
        btn_frm.pack(fill="x")
        result = [False]

        def on_save() -> None:
            remark_text = var.get().strip()
            with _HISTORY_LOCK:
                records = _load_history()
                for rec in records:
                    if rec["id"] == record["id"]:
                        rec["remark"] = remark_text
                        break
                _save_history(records)
                self._records = records
            self._load_records()
            result[0] = True
            dialog.destroy()

        def on_cancel() -> None:
            dialog.destroy()

        ttk.Button(btn_frm, text="取消", command=on_cancel, width=8).pack(side="right", padx=(4, 0))
        ttk.Button(btn_frm, text="保存", command=on_save, width=8).pack(side="right")
        entry.bind("<Return>", lambda e: on_save())

        dialog.update_idletasks()
        dw, dh = dialog.winfo_width(), dialog.winfo_height()
        x = self.winfo_rootx() + (self.winfo_width() - dw) // 2
        y = self.winfo_rooty() + (self.winfo_height() - dh) // 2
        dialog.geometry(f"+{x}+{y}")
        dialog.grab_set()
        dialog.wait_window()
        self.grab_set()
        self.focus_set()

    def _record_selected_url(self) -> None:
        record = self._get_selected_record()
        if not record:
            return
        url = record["url"]
        self._parent._load_url_to_ui(url, record_history=False, remark=record.get("remark", ""), from_history=True)
        save_dir = self._parent._save_dir_var.get().strip()
        dialog = RecordDialog(self._parent, url, save_dir)
        result = dialog.show()
        if result:
            rec_url, output, duration = result
            self.destroy()
            self._parent._start_recording(rec_url, output, duration)

    def _clear_history(self) -> None:
        if _ask_yes_no(self, "确认", "确定要清空所有捕获历史记录吗？"):
            with _HISTORY_LOCK:
                _save_history([])
                self._records = []
            self._load_records()


# ── Playlist dialog ────────────────────────────────────────────


class PlaylistDialog(_DialogToplevel):
    """Dialog for viewing and managing the playback queue."""

    DEFAULT_WIDTH, DEFAULT_HEIGHT = 640, 400
    MIN_WIDTH, MIN_HEIGHT = 540, 320

    def __init__(self, parent: tk.Tk):
        super().__init__(parent)
        self.title("播放列表")
        self.resizable(True, True)
        self.minsize(self.MIN_WIDTH, self.MIN_HEIGHT)
        self.grab_set()

        self._parent = parent

        # ── Bottom button row (pack first so Treeview fills remaining space) ──
        frm_btn = ttk.Frame(self, padding=8)
        frm_btn.pack(fill="x", side="bottom")

        self._auto_dedupe_var = tk.BooleanVar(value=self._parent._config.get("auto_dedupe", False))
        ttk.Checkbutton(frm_btn, text="自动去重", variable=self._auto_dedupe_var,
                        command=self._on_auto_dedupe_toggle).pack(side="left", padx=4)
        ttk.Button(frm_btn, text="去重", command=self._on_dedupe_click, width=8).pack(side="left", padx=4)
        ttk.Button(frm_btn, text="添加当前URL", command=self._on_add_current, width=10).pack(side="left", padx=4)
        self._ipc_mode_btn = ttk.Button(frm_btn, text="", width=16, command=self._on_toggle_ipc_mode)
        self._ipc_mode_btn.pack(side="left", padx=(12, 4))
        ToolTip(self._ipc_mode_btn, lambda: _IPC_MODE_HINT)
        self._refresh_ipc_mode_button()
        ttk.Button(frm_btn, text="清空", command=self._on_clear_click, width=8).pack(side="right", padx=4)
        ttk.Button(frm_btn, text="关闭", command=self.destroy, width=8).pack(side="right", padx=4)

        # ── Treeview ──
        columns = ("idx", "time", "url", "duration", "resolution", "remark")
        self._tree = ttk.Treeview(self, columns=columns, show="headings", selectmode="browse")

        self._tree.heading("idx", text="#")
        self._tree.heading("time", text="时间")
        self._tree.heading("url", text="URL")
        self._tree.heading("duration", text="时长")
        self._tree.heading("resolution", text="分辨率")
        self._tree.heading("remark", text="备注")

        self._tree.column("idx", width=40, minwidth=30, stretch=False)
        self._tree.column("time", width=110, minwidth=90, stretch=False)
        self._tree.column("url", width=250, minwidth=150, stretch=True)
        self._tree.column("duration", width=70, minwidth=60, stretch=False)
        self._tree.column("resolution", width=70, minwidth=60, stretch=False)
        self._tree.column("remark", width=100, minwidth=60, stretch=True)

        scrollbar = ttk.Scrollbar(self, orient="vertical", command=self._tree.yview)
        self._tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self._tree.pack(fill="both", expand=True)

        self._tree.bind("<Double-1>", self._on_double_click)
        self._tree.bind("<Button-3>", self._on_right_click)
        self._tree.tag_configure("even", background="#ffffff")
        self._tree.tag_configure("odd", background="#f2f2f2")
        TreeviewToolTip(self._tree)

        self._load_list()
        self._center_on_parent()

    def destroy(self) -> None:
        self._parent.focus_set()
        super().destroy()

    def _center_on_parent(self) -> None:
        self.update_idletasks()
        dialog_w, dialog_h = self.DEFAULT_WIDTH, self.DEFAULT_HEIGHT
        p = self._parent
        x = p.winfo_x() + (p.winfo_width() - dialog_w) // 2
        y = p.winfo_y() + (p.winfo_height() - dialog_h) // 2
        self.geometry(f"{dialog_w}x{dialog_h}+{x}+{y}")
        self.lift()
        self.focus()

    def _load_list(self) -> None:
        for item in self._tree.get_children():
            self._tree.delete(item)
        items = self._parent._playlist_urls
        for i, entry in enumerate(items):
            tag = "even" if i % 2 == 0 else "odd"
            self._tree.insert("", "end", values=(
                i + 1,
                entry.get("time", ""),
                entry.get("url", ""),
                entry.get("duration", ""),
                entry.get("resolution", ""),
                entry.get("remark", ""),
            ), tags=(tag,))
        self.title(f"播放列表 ({len(items)})")

    def _get_selected_url(self) -> str | None:
        selection = self._tree.selection()
        if not selection:
            return None
        item = self._tree.item(selection[0])
        return item["values"][2] if len(item["values"]) > 2 else None

    def _get_selected_index(self) -> int | None:
        selection = self._tree.selection()
        if not selection:
            return None
        item = self._tree.item(selection[0])
        idx = item["values"][0]
        return int(idx) - 1 if idx else None

    def _on_double_click(self, event: tk.Event) -> None:
        url = self._get_selected_url()
        if not url:
            return
        self.clipboard_clear()
        self.clipboard_append(url)
        _show_toast(self, "URL 已复制到剪贴板")

    def _on_right_click(self, event: tk.Event) -> None:
        row = self._tree.identify_row(event.y)
        if not row:
            return
        self._tree.selection_set(row)

        url = self._get_selected_url()
        if not url:
            return

        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="复制 URL", command=self._on_copy_url)
        menu.add_command(label="修改备注", command=self._on_edit_remark)
        menu.add_command(label="录制", command=self._on_record_url)

        players = self._parent._config.get("players", {})
        if players:
            play_menu = tk.Menu(menu, tearoff=0)
            for name in players:
                play_menu.add_command(
                    label=f"▶ {name}",
                    command=lambda n=name: self._parent._play_single_url(n, url)
                )
            menu.add_cascade(label="播放", menu=play_menu)

        menu.add_separator()
        menu.add_command(label="删除", command=self._on_delete_selected)

        menu.tk_popup(event.x_root, event.y_root)

    def _on_copy_url(self) -> None:
        url = self._get_selected_url()
        if url:
            self.clipboard_clear()
            self.clipboard_append(url)
            _show_toast(self, "URL 已复制到剪贴板")

    def _on_edit_remark(self) -> None:
        idx = self._get_selected_index()
        if idx is None or idx < 0 or idx >= len(self._parent._playlist_urls):
            return
        entry = self._parent._playlist_urls[idx]
        dialog = _new_toplevel(self)
        dialog.title("修改备注")
        dialog.resizable(False, False)
        frm = ttk.Frame(dialog, padding=16)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="备注:").pack(anchor="w")
        var = tk.StringVar(value=entry.get("remark", ""))
        entry_w = ttk.Entry(frm, textvariable=var, width=40)
        entry_w.pack(fill="x", pady=(4, 12))
        entry_w.focus_set()
        entry_w.selection_range(0, "end")

        btn_frm = ttk.Frame(frm)
        btn_frm.pack(fill="x")

        def on_save():
            entry["remark"] = var.get().strip()
            self._load_list()
            dialog.destroy()

        ttk.Button(btn_frm, text="取消", command=dialog.destroy, width=8).pack(side="right", padx=(4, 0))
        ttk.Button(btn_frm, text="保存", command=on_save, width=8).pack(side="right")
        entry_w.bind("<Return>", lambda e: on_save())

        dialog.update_idletasks()
        dw, dh = dialog.winfo_width(), dialog.winfo_height()
        x = self.winfo_rootx() + (self.winfo_width() - dw) // 2
        y = self.winfo_rooty() + (self.winfo_height() - dh) // 2
        dialog.geometry(f"+{x}+{y}")
        dialog.grab_set()
        dialog.wait_window()

    def _on_record_url(self) -> None:
        url = self._get_selected_url()
        if not url:
            return
        self._parent._load_url_to_ui(url, record_history=False, from_history=True)
        save_dir = self._parent._save_dir_var.get().strip()
        dialog = RecordDialog(self._parent, url, save_dir)
        result = dialog.show()
        if result:
            rec_url, output, duration = result
            self._parent._start_recording(rec_url, output, duration)

    def _on_delete_selected(self) -> None:
        idx = self._get_selected_index()
        if idx is None or idx < 0 or idx >= len(self._parent._playlist_urls):
            return
        self._parent._playlist_urls.pop(idx)
        self._parent._write_playlist()
        self._parent._update_player_button_states()
        self._load_list()

    def _on_dedupe_click(self) -> None:
        items = self._parent._playlist_urls
        seen = set()
        deduped = []
        for entry in items:
            u = entry["url"]
            if u not in seen:
                seen.add(u)
                deduped.append(entry)
        removed = len(items) - len(deduped)
        if removed == 0:
            _show_toast(self, "无重复项")
            return
        self._parent._playlist_urls = deduped
        self._parent._write_playlist()
        self._parent._update_player_button_states()
        self._load_list()
        _show_toast(self, f"已移除 {removed} 个重复项")

    def _on_add_current(self) -> None:
        url = self._parent._url_var.get().strip()
        if not url:
            _show_toast(self, "无可用 URL")
            return
        if any(i["url"] == url for i in self._parent._playlist_urls):
            _show_toast(self, "URL 已在播放列表中")
            return
        self._parent._append_to_playlist(url)
        self._load_list()
        _show_toast(self, "已添加当前 URL")

    def _on_clear_click(self) -> None:
        self._parent._clear_queue()
        self._parent._playlist_urls.clear()
        self._parent._playlist_path = None
        self._parent._ipc_pipe = ""
        self._parent._update_player_button_states()
        self.destroy()

    def _on_auto_dedupe_toggle(self) -> None:
        self._parent._config["auto_dedupe"] = self._auto_dedupe_var.get()
        _save_config(self._parent._config)

    def _refresh_ipc_mode_button(self) -> None:
        mode = _get_ipc_mode(self._parent._config)
        self._ipc_mode_btn.configure(
            text="播放方式: 立即切换" if mode == IPC_MODE_REPLACE else "播放方式: 排队"
        )

    def _on_toggle_ipc_mode(self) -> None:
        current = _get_ipc_mode(self._parent._config)
        new_mode = IPC_MODE_REPLACE if current == IPC_MODE_QUEUE else IPC_MODE_QUEUE
        self._parent._config["mpv_ipc_mode"] = new_mode
        _save_config(self._parent._config)
        self._refresh_ipc_mode_button()
        log.info("mpv 点播方式切换为: %s", new_mode)
        if new_mode == IPC_MODE_REPLACE:
            _show_toast(self, "点播将立即切换，不排队")
        else:
            _show_toast(self, "点播将加入队列，播完当前内容再播")


# ── Record dialog ──────────────────────────────────────────────


class RecordDialog(_DialogToplevel):
    """Dialog for configuring recording settings."""

    def __init__(self, parent: tk.Tk, url: str, save_dir: str,
                 stream_duration: float | None = None):
        super().__init__(parent)
        self._parent = parent
        self.title("录制设置")
        self.resizable(True, True)
        self.minsize(400, 300)
        self.grab_set()

        self._url = url
        self._stream_duration = stream_duration
        self._result: tuple[str, str, float | None] | None = None
        self._fmt_touched = False
        self._dur_touched = False
        self._dur_token = 0
        self._dur_queue: queue.Queue[tuple[float | None, str, int]] = queue.Queue()
        self._url_var = tk.StringVar(value=url)
        self._poll_after_id = self.after(50, self._poll_duration_queue)

        default_ext, _ = _detect_format(url)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        pad = dict(padx=8, pady=4)

        # Buttons at bottom
        frm_btn = ttk.Frame(self, padding=8)
        frm_btn.pack(fill="x", side="bottom")
        ttk.Button(frm_btn, text="取消", command=self._cancel, width=10).pack(side="right", padx=4)
        ttk.Button(frm_btn, text="开始录制", command=self._confirm, width=10).pack(side="right", padx=4)

        # Scrollable content
        scrollable = ScrollableFrame(self)
        scrollable.pack(fill="both", expand=True)
        content = scrollable.inner

        # Stream URL
        frm_url = ttk.LabelFrame(content, text="流地址", padding=8)
        frm_url.pack(fill="x", **pad)
        self._url_entry = ttk.Entry(frm_url, textvariable=self._url_var, width=40)
        self._url_entry.pack(fill="x")
        self._url_entry.bind("<KeyRelease>", self._on_url_changed)
        _bind_enter_commit(self._url_entry, self._on_url_changed)

        # Save directory
        frm_dir = ttk.LabelFrame(content, text="存储目录", padding=8)
        frm_dir.pack(fill="x", **pad)
        row_dir = ttk.Frame(frm_dir)
        row_dir.pack(fill="x")
        self._dir_var = tk.StringVar(value=save_dir)
        self._dir_entry = ttk.Entry(row_dir, textvariable=self._dir_var, width=40)
        self._dir_entry.pack(side="left", fill="x", expand=True, padx=(0, 4))
        _bind_enter_commit(self._dir_entry, self._commit_dir)
        ttk.Button(row_dir, text="浏览...", command=self._browse_dir).pack(side="left")

        # Filename
        frm_name = ttk.LabelFrame(content, text="文件名", padding=8)
        frm_name.pack(fill="x", **pad)
        self._name_var = tk.StringVar(value=f"recording_{timestamp}")
        self._name_entry = ttk.Entry(frm_name, textvariable=self._name_var, width=40)
        self._name_entry.pack(fill="x")
        self._name_entry.bind("<KeyRelease>", lambda e: self._update_preview())
        _bind_enter_commit(self._name_entry, self._commit_name)

        # Format
        frm_fmt = ttk.LabelFrame(content, text="格式 (自动匹配，可手动切换)", padding=8)
        frm_fmt.pack(fill="x", **pad)
        self._ext_var = tk.StringVar(value=default_ext)
        self._fmt_combo = ttk.Combobox(frm_fmt, state="readonly", width=30)
        self._fmt_combo["values"] = [f"{name} ({ext})" for ext, name in _FORMAT_OPTIONS]
        for i, (ext, _) in enumerate(_FORMAT_OPTIONS):
            if ext == default_ext:
                self._fmt_combo.current(i)
                break
        self._fmt_combo.pack(fill="x")
        self._fmt_combo.bind("<<ComboboxSelected>>", self._on_format_change)
        _tame_combobox(self._fmt_combo)

        # Duration with wheels
        frm_dur = ttk.LabelFrame(content, text="录制时长", padding=8)
        frm_dur.pack(fill="x", **pad)

        frm_presets = ttk.Frame(frm_dur)
        frm_presets.pack(fill="x", pady=(0, 8))
        for text, h, m, s in [("30分钟", 0, 30, 0), ("1小时", 1, 0, 0), ("2小时", 2, 0, 0), ("不限", 0, 0, 0)]:
            ttk.Button(frm_presets, text=text, command=lambda h=h, m=m, s=s: self._set_duration(h, m, s), width=8).pack(side="left", padx=2)

        frm_wheels = ttk.Frame(frm_dur)
        frm_wheels.pack(fill="x", pady=4)
        self._hour_wheel = WheelSelector(frm_wheels, min_val=0, max_val=99)
        self._hour_wheel.pack(side="left", padx=(20, 2))
        ttk.Label(frm_wheels, text="时", font=("Microsoft YaHei", 10)).pack(side="left", padx=(0, 10))
        self._min_wheel = WheelSelector(frm_wheels, min_val=0, max_val=59)
        self._min_wheel.pack(side="left", padx=2)
        ttk.Label(frm_wheels, text="分", font=("Microsoft YaHei", 10)).pack(side="left", padx=(0, 10))
        self._sec_wheel = WheelSelector(frm_wheels, min_val=0, max_val=59)
        self._sec_wheel.pack(side="left", padx=2)
        ttk.Label(frm_wheels, text="秒", font=("Microsoft YaHei", 10)).pack(side="left", padx=(0, 20))

        for wheel in (self._hour_wheel, self._min_wheel, self._sec_wheel):
            wheel.bind("<<WheelChanged>>", lambda e: self._on_wheel_change())

        # Fixed-height hints
        frm_hints = ttk.Frame(frm_dur, height=80)
        frm_hints.pack(fill="x", pady=(4, 0))
        frm_hints.pack_propagate(False)

        self._duration_display_var = tk.StringVar(value="00:00:00 (不限)")
        ttk.Label(frm_hints, textvariable=self._duration_display_var, font=("Microsoft YaHei", 10, "bold")).pack(fill="x")
        self._hint_var = tk.StringVar()
        if stream_duration and stream_duration > 0:
            self._hint_var.set(f"流时长: {_format_duration(stream_duration)}")
        else:
            self._hint_var.set("直播流，建议设置时长")
        ttk.Label(frm_hints, textvariable=self._hint_var, foreground="gray").pack(fill="x")
        self._warning_var = tk.StringVar()
        ttk.Label(frm_hints, textvariable=self._warning_var, foreground="orange", wraplength=450).pack(fill="x")

        # Preview
        frm_preview = ttk.LabelFrame(content, text="完整路径预览", padding=8)
        frm_preview.pack(fill="x", **pad)
        self._preview_var = tk.StringVar()
        ttk.Label(frm_preview, textvariable=self._preview_var, foreground="gray", wraplength=450).pack(fill="x")

        self._update_preview()
        self._update_duration_display()

        if stream_duration and stream_duration > 0:
            self._prefill_duration(stream_duration)

        self.update_idletasks()
        dialog_w, dialog_h = 400, 600
        x = parent.winfo_x() + (parent.winfo_width() - dialog_w) // 2
        y = parent.winfo_y() + (parent.winfo_height() - dialog_h) // 2
        self.geometry(f"{dialog_w}x{dialog_h}+{x}+{y}")

        if not (stream_duration and stream_duration > 0):
            self._on_url_changed()

    def _set_duration(self, h: int, m: int, s: int) -> None:
        self._hour_wheel.set(h)
        self._min_wheel.set(m)
        self._sec_wheel.set(s)
        self._on_wheel_change()

    def _on_wheel_change(self) -> None:
        self._dur_touched = True
        self._update_duration_display()
        self._update_duration_warning()

    def _update_duration_display(self) -> None:
        h, m, s = self._hour_wheel.get(), self._min_wheel.get(), self._sec_wheel.get()
        self._duration_display_var.set("00:00:00 (不限)" if h == m == s == 0 else f"{h:02d}:{m:02d}:{s:02d}")

    def _update_duration_warning(self) -> None:
        selected = self._hour_wheel.get() * 3600 + self._min_wheel.get() * 60 + self._sec_wheel.get()
        if selected > 0 and self._stream_duration and self._stream_duration > 0 and selected > self._stream_duration:
            self._warning_var.set(f"⚠ 超过流时长({_format_duration(self._stream_duration)})，将自动停止")
        else:
            self._warning_var.set("")

    def _browse_dir(self) -> None:
        path = filedialog.askdirectory(title="选择存储目录", initialdir=self._dir_var.get(), parent=self)
        if path:
            self._dir_var.set(path)
            self._update_preview()

    def _commit_dir(self) -> None:
        """Trim the directory typed by hand and refresh the path preview."""
        self._dir_var.set(self._dir_var.get().strip())
        self._update_preview()

    def _commit_name(self) -> None:
        """Trim the file name typed by hand and refresh the path preview."""
        self._name_var.set(self._name_var.get().strip())
        self._update_preview()

    def _on_format_change(self, event: tk.Event) -> None:
        self._fmt_touched = True
        idx = self._fmt_combo.current()
        if 0 <= idx < len(_FORMAT_OPTIONS):
            self._ext_var.set(_FORMAT_OPTIONS[idx][0])
            self._update_preview()

    def _on_url_changed(self, event: tk.Event = None) -> None:
        new_url = self._url_var.get().strip()
        if not new_url:
            return
        if not self._fmt_touched:
            new_ext, _ = _detect_format(new_url)
            self._ext_var.set(new_ext)
            for i, (ext, _) in enumerate(_FORMAT_OPTIONS):
                if ext == new_ext:
                    self._fmt_combo.current(i)
                    break
            self._update_preview()
        self._hint_var.set("获取流时长中...")
        self._warning_var.set("")
        self._dur_token += 1
        token = self._dur_token
        threading.Thread(target=self._refresh_duration, args=(new_url, token), daemon=True).start()

    def _refresh_duration(self, url: str, token: int) -> None:
        duration, text = _get_duration(url)
        if token == self._dur_token:
            self._dur_queue.put((duration, text, token))

    def _poll_duration_queue(self) -> None:
        try:
            while True:
                duration, text, token = self._dur_queue.get_nowait()
                self._apply_duration(duration, text, token)
        except queue.Empty:
            pass
        except Exception:
            log.debug("RecordDialog: duration poll failed", exc_info=True)
        self._poll_after_id = self.after(50, self._poll_duration_queue)

    def _apply_duration(self, duration: float | None, text: str, token: int) -> None:
        if token != self._dur_token:
            return
        self._stream_duration = duration
        if duration and duration > 0:
            self._hint_var.set(f"流时长: {text}")
            if not self._dur_touched:
                self._prefill_duration(duration)
        else:
            self._hint_var.set("直播流，建议设置时长")
        self._update_duration_warning()

    def _prefill_duration(self, seconds: float) -> None:
        total = int(seconds)
        if total >= 360000:
            return
        self._hour_wheel.set(total // 3600)
        self._min_wheel.set(total % 3600 // 60)
        self._sec_wheel.set(total % 60)
        self._update_duration_display()
        self._update_duration_warning()

    def _update_preview(self) -> None:
        save_dir, filename, ext = self._dir_var.get().strip(), self._name_var.get().strip(), self._ext_var.get()
        self._preview_var.set(str(Path(save_dir) / f"{filename}{ext}") if save_dir and filename else "(请填写存储目录和文件名)")

    def _cancel(self) -> None:
        self._result = None
        self.destroy()

    def _confirm(self) -> None:
        save_dir, filename, ext = self._dir_var.get().strip(), self._name_var.get().strip(), self._ext_var.get()
        url = self._url_var.get().strip()
        if not url:
            _show_warning(self, "提示", "请输入流地址")
            return
        if not save_dir:
            _show_warning(self, "提示", "请选择存储目录")
            return
        if not filename:
            _show_warning(self, "提示", "请输入文件名")
            return
        h, m, s = self._hour_wheel.get(), self._min_wheel.get(), self._sec_wheel.get()
        duration = h * 3600 + m * 60 + s if (h > 0 or m > 0 or s > 0) else None
        Path(save_dir).mkdir(parents=True, exist_ok=True)
        self._result = (url, str(Path(save_dir) / f"{filename}{ext}"), duration)
        self.destroy()

    def show(self) -> tuple[str, str, float | None] | None:
        self.wait_window()
        return self._result

    def destroy(self) -> None:
        self._parent.focus_set()
        try:
            self.after_cancel(self._poll_after_id)
        except Exception:
            pass
        super().destroy()


class PlayerDialog(_DialogToplevel):
    """Dialog for managing media players (add/edit/delete)."""

    def __init__(self, parent: App, players: dict, on_change: callable):
        super().__init__(parent)
        self.title("播放器管理")
        self.minsize(480, 320)
        self.resizable(True, True)
        self.grab_set()

        self._parent = parent
        self._players = players
        self._on_change = on_change

        self._build_ui()
        self._refresh_list()
        self._center_on_parent()

    def destroy(self) -> None:
        self._parent.focus_set()
        super().destroy()

    def _center_on_parent(self) -> None:
        self.update_idletasks()
        pw = self._parent.winfo_width()
        ph = self._parent.winfo_height()
        px = self._parent.winfo_x()
        py = self._parent.winfo_y()
        dw = self.winfo_width()
        dh = self.winfo_height()
        w = max(500, dw)
        h = max(360, dh)
        self.geometry(f"{w}x{h}+{px + (pw - w) // 2}+{py + (ph - dh) // 2}")

    def _build_ui(self) -> None:
        pad = dict(padx=8, pady=4)

        columns = ("name", "path", "protocol", "manual_protocol")
        self._tree = ttk.Treeview(self, columns=columns, show="headings", selectmode="browse")

        self._tree.heading("name", text="名称")
        self._tree.heading("path", text="路径")
        self._tree.heading("protocol", text="自动协议")
        self._tree.heading("manual_protocol", text="手动协议")

        self._tree.column("name", width=100, minwidth=80)
        self._tree.column("path", width=220, minwidth=160, stretch=True)
        self._tree.column("protocol", width=80, minwidth=60)
        self._tree.column("manual_protocol", width=80, minwidth=60)

        scrollbar = ttk.Scrollbar(self, orient="vertical", command=self._tree.yview)
        self._tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")

        self._tree.pack(fill="both", expand=True, **pad)

        self._tree.bind("<<TreeviewSelect>>", self._on_select)
        self._tree.bind("<Button-3>", self._on_right_click)
        self._tree.tag_configure("even", background="#ffffff")
        self._tree.tag_configure("odd", background="#f2f2f2")
        TreeviewToolTip(self._tree)

        self._path_var = tk.StringVar()
        ttk.Label(self, textvariable=self._path_var, foreground="gray", wraplength=600).pack(fill="x", padx=8, pady=(0, 4))

        btn_bottom = ttk.Frame(self)
        btn_bottom.pack(fill="x", **pad)
        btn_bottom.columnconfigure((0, 1, 2, 3, 4, 5), weight=1)
        ttk.Button(btn_bottom, text="删除", command=self._remove).grid(row=0, column=0, padx=2)
        ttk.Button(btn_bottom, text="上移", command=self._move_up).grid(row=0, column=1, padx=2)
        ttk.Button(btn_bottom, text="下移", command=self._move_down).grid(row=0, column=2, padx=2)
        ttk.Button(btn_bottom, text="添加", command=self._add).grid(row=0, column=3, padx=2)
        ttk.Button(btn_bottom, text="编辑", command=self._edit).grid(row=0, column=4, padx=2)
        ttk.Button(btn_bottom, text="关闭", command=self.destroy).grid(row=0, column=5, padx=2)

    def _refresh_list(self) -> None:
        for item in self._tree.get_children():
            self._tree.delete(item)
        for i, (name, entry) in enumerate(self._players.items()):
            tag = "even" if i % 2 == 0 else "odd"
            self._tree.insert("", "end", values=(
                name,
                _get_player_path(entry),
                _get_player_protocol(entry),
                _get_player_manual_protocol(entry),
            ), tags=(tag,)) 
        children = self._tree.get_children()
        if children:
            self._tree.selection_set(children[0])
            self._on_select()

    def _on_select(self, event=None) -> None:
        sel = self._tree.selection()
        if sel:
            values = self._tree.item(sel[0], "values")
            self._path_var.set(f"路径: {values[1]}")
        else:
            self._path_var.set("")

    def _on_right_click(self, event: tk.Event) -> None:
        row = self._tree.identify_row(event.y)
        if not row:
            return
        self._tree.selection_set(row)
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="编辑", command=self._edit)
        menu.add_separator()
        menu.add_command(label="上移", command=self._move_up)
        menu.add_command(label="下移", command=self._move_down)
        menu.add_separator()
        menu.add_command(label="删除", command=self._remove)
        menu.add_separator()
        menu.add_command(label="复制路径", command=self._copy_selected_path)
        menu.tk_popup(event.x_root, event.y_root)

    def _copy_selected_path(self) -> None:
        sel = self._tree.selection()
        if sel:
            values = self._tree.item(sel[0], "values")
            self.clipboard_clear()
            self.clipboard_append(values[1])

    def _move_up(self) -> None:
        sel = self._tree.selection()
        if not sel:
            _show_warning(self, "提示", "请先选择一个播放器")
            return
        name = self._tree.item(sel[0], "values")[0]
        keys = list(self._players.keys())
        idx = keys.index(name)
        if idx == 0:
            return
        keys[idx], keys[idx - 1] = keys[idx - 1], keys[idx]
        ordered = {k: self._players[k] for k in keys}
        self._players.clear()
        self._players.update(ordered)
        _save_config(self._parent._config)
        self._refresh_list()
        for item in self._tree.get_children():
            if self._tree.item(item, "values")[0] == name:
                self._tree.selection_set(item)
                break
        self._on_change()

    def _move_down(self) -> None:
        sel = self._tree.selection()
        if not sel:
            _show_warning(self, "提示", "请先选择一个播放器")
            return
        name = self._tree.item(sel[0], "values")[0]
        keys = list(self._players.keys())
        idx = keys.index(name)
        if idx == len(keys) - 1:
            return
        keys[idx], keys[idx + 1] = keys[idx + 1], keys[idx]
        ordered = {k: self._players[k] for k in keys}
        self._players.clear()
        self._players.update(ordered)
        _save_config(self._parent._config)
        self._refresh_list()
        for item in self._tree.get_children():
            if self._tree.item(item, "values")[0] == name:
                self._tree.selection_set(item)
                break
        self._on_change()

    def _add(self) -> None:
        path = filedialog.askopenfilename(
            title="选择播放器可执行文件",
            filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")],
            parent=self,
        )
        if not path:
            return

        dialog = _new_toplevel(self)
        dialog.title("添加播放器")
        dialog.minsize(420, 0)
        dialog.resizable(True, True)

        ttk.Label(dialog, text="播放器名称:").pack(anchor="w", padx=10, pady=(6, 2))
        name_var = tk.StringVar(value=Path(path).stem)
        name_entry = ttk.Entry(dialog, textvariable=name_var)
        name_entry.pack(fill="x", padx=10, pady=(0, 2))
        name_entry.select_range(0, tk.END)
        name_entry.focus_set()

        ttk.Label(dialog, text="播放器路径:").pack(anchor="w", padx=10, pady=(2, 2))
        row_path = ttk.Frame(dialog)
        row_path.pack(fill="x", padx=10)
        path_var = tk.StringVar(value=path)
        path_entry = ttk.Entry(row_path, textvariable=path_var)
        path_entry.pack(side="left", fill="x", expand=True)

        def browse_path():
            p = filedialog.askopenfilename(
                title="选择播放器可执行文件",
                filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")],
                parent=dialog,
            )
            if p:
                path_var.set(p)

        ttk.Button(row_path, text="浏览...", command=browse_path).pack(side="left", padx=(4, 0))

        ttk.Label(dialog, text="自动播放协议:").pack(anchor="w", padx=10, pady=(4, 2))
        protocol_var = tk.StringVar(value="auto")
        protocol_combo = ttk.Combobox(dialog, textvariable=protocol_var,
                                       values=["auto", "direct", "playlist", "ipc"],
                                       state="readonly")
        protocol_combo.pack(fill="x", padx=10, pady=(0, 2))
        _tame_combobox(protocol_combo)

        ttk.Label(dialog, text="手动播放协议:").pack(anchor="w", padx=10, pady=(4, 2))
        manual_var = tk.StringVar(value="auto")
        manual_combo = ttk.Combobox(dialog, textvariable=manual_var,
                                     values=["auto", "direct", "playlist", "ipc"],
                                     state="readonly")
        manual_combo.pack(fill="x", padx=10, pady=(0, 2))
        _tame_combobox(manual_combo)

        ttk.Button(dialog, text="协议说明",
                   command=lambda: _show_protocol_help(dialog)
                   ).pack(fill="x", padx=10, pady=(6, 0))

        result = {"ok": False}

        def confirm():
            name = name_var.get().strip()
            if not name:
                _show_warning(dialog, "提示", "播放器名称不能为空")
                return
            result["ok"] = True
            result["name"] = name
            result["path"] = path_var.get().strip()
            result["protocol"] = protocol_var.get()
            result["manual_protocol"] = manual_var.get()
            dialog.destroy()

        def cancel():
            dialog.destroy()

        btn_frame = ttk.Frame(dialog)
        btn_frame.pack(fill="x", pady=(4, 4))
        btn_frame.columnconfigure((0, 2, 4), weight=1)
        ttk.Button(btn_frame, text="取消", command=cancel, width=8).grid(row=0, column=1, padx=4)
        ttk.Button(btn_frame, text="确定", command=confirm, width=8).grid(row=0, column=3, padx=4)
        name_entry.bind("<Return>", lambda e: confirm())
        path_entry.bind("<Return>", lambda e: confirm())

        dialog.update_idletasks()
        pw, ph = self.winfo_width(), self.winfo_height()
        px, py = self.winfo_x(), self.winfo_y()
        dw = 460
        dh = dialog.winfo_reqheight()
        x = px + (pw - dw) // 2
        y = py + (ph - dh) // 2
        dialog.geometry(f"{dw}x{dh}+{x}+{y}")
        dialog.grab_set()

        self.wait_window(dialog)
        if not result.get("ok"):
            return

        name = result.get("name", "")
        player_path = result.get("path", path)
        protocol = result.get("protocol", "auto")
        manual_protocol = result.get("manual_protocol", "auto")
        self._players[name] = {"path": player_path, "protocol": protocol, "manual_protocol": manual_protocol}
        _save_config(self._parent._config)
        self._refresh_list()
        self._on_change()

    def _remove(self) -> None:
        sel = self._tree.selection()
        if not sel:
            _show_warning(self, "提示", "请先选择一个播放器")
            return
        name = self._tree.item(sel[0], "values")[0]
        if len(self._players) <= 1:
            _show_warning(self, "提示", "至少保留一个播放器")
            return
        if not _ask_yes_no(self, "确认删除", f"确定要删除播放器 \"{name}\" 吗？"):
            return
        del self._players[name]
        _save_config(self._parent._config)
        self._refresh_list()
        self._on_change()

    def _edit(self) -> None:
        sel = self._tree.selection()
        if not sel:
            _show_warning(self, "提示", "请先选择一个播放器")
            return
        old_name = self._tree.item(sel[0], "values")[0]
        old_entry = self._players.get(old_name, "")
        old_path = _get_player_path(old_entry)
        old_protocol = _get_player_protocol(old_entry)
        old_manual = _get_player_manual_protocol(old_entry)

        dialog = _new_toplevel(self)
        dialog.title("编辑播放器")
        dialog.minsize(420, 0)
        dialog.resizable(True, True)

        ttk.Label(dialog, text="播放器名称:").pack(anchor="w", padx=10, pady=(6, 2))
        name_var = tk.StringVar(value=old_name)
        name_entry = ttk.Entry(dialog, textvariable=name_var)
        name_entry.pack(fill="x", padx=10, pady=(0, 2))
        name_entry.select_range(0, tk.END)
        name_entry.focus_set()

        ttk.Label(dialog, text="播放器路径:").pack(anchor="w", padx=10, pady=(2, 2))
        row_path = ttk.Frame(dialog)
        row_path.pack(fill="x", padx=10)
        path_var = tk.StringVar(value=old_path)
        path_entry = ttk.Entry(row_path, textvariable=path_var)
        path_entry.pack(side="left", fill="x", expand=True)

        def browse_path():
            p = filedialog.askopenfilename(
                title="选择播放器可执行文件",
                filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")],
                parent=dialog,
            )
            if p:
                path_var.set(p)

        ttk.Button(row_path, text="浏览...", command=browse_path).pack(side="left", padx=(4, 0))

        ttk.Label(dialog, text="自动播放协议:").pack(anchor="w", padx=10, pady=(4, 2))
        protocol_var = tk.StringVar(value=old_protocol)
        protocol_combo = ttk.Combobox(dialog, textvariable=protocol_var,
                                       values=["auto", "direct", "playlist", "ipc"],
                                       state="readonly")
        protocol_combo.pack(fill="x", padx=10, pady=(0, 2))
        _tame_combobox(protocol_combo)

        ttk.Label(dialog, text="手动播放协议:").pack(anchor="w", padx=10, pady=(4, 2))
        manual_var = tk.StringVar(value=old_manual)
        manual_combo = ttk.Combobox(dialog, textvariable=manual_var,
                                     values=["auto", "direct", "playlist", "ipc"],
                                     state="readonly")
        manual_combo.pack(fill="x", padx=10, pady=(0, 2))
        _tame_combobox(manual_combo)

        ttk.Button(dialog, text="协议说明",
                   command=lambda: _show_protocol_help(dialog)
                   ).pack(fill="x", padx=10, pady=(6, 0))

        result = {"ok": False}
        def confirm():
            new_name = name_var.get().strip()
            new_path = path_var.get().strip()
            if not new_name or not new_path:
                _show_warning(dialog, "提示", "名称和路径不能为空")
                return
            result["ok"] = True
            result["name"] = new_name
            result["path"] = new_path
            result["protocol"] = protocol_var.get()
            result["manual_protocol"] = manual_var.get()
            dialog.destroy()

        def cancel():
            dialog.destroy()

        btn_frame = ttk.Frame(dialog)
        btn_frame.pack(fill="x", pady=(4, 4))
        btn_frame.columnconfigure((0, 2, 4), weight=1)
        ttk.Button(btn_frame, text="取消", command=cancel, width=8).grid(row=0, column=1, padx=4)
        ttk.Button(btn_frame, text="确定", command=confirm, width=8).grid(row=0, column=3, padx=4)
        name_entry.bind("<Return>", lambda e: confirm())
        path_entry.bind("<Return>", lambda e: confirm())

        dialog.update_idletasks()
        pw, ph = self.winfo_width(), self.winfo_height()
        px, py = self.winfo_x(), self.winfo_y()
        dw = 460
        dh = dialog.winfo_reqheight()
        x = px + (pw - dw) // 2
        y = py + (ph - dh) // 2
        dialog.geometry(f"{dw}x{dh}+{x}+{y}")
        dialog.grab_set()

        self.wait_window(dialog)
        self.grab_set()
        self.focus_set()
        if not result.get("ok"):
            return

        new_name = result["name"]
        new_path = result["path"]
        new_protocol = result.get("protocol", "auto")
        new_manual = result.get("manual_protocol", "auto")
        new_entry = {"path": new_path, "protocol": new_protocol, "manual_protocol": new_manual}
        if new_name == old_name:
            self._players[old_name] = new_entry
        else:
            items = [(new_name, new_entry) if k == old_name else (k, v) for k, v in self._players.items()]
            self._players.clear()
            self._players.update(items)
        _save_config(self._parent._config)
        self._refresh_list()
        self._on_change()

