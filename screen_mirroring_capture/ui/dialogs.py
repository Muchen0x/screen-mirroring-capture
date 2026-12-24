"""Unified frameless dialogs: Confirm, Notice, Input, Ports, Record, and Player management."""

from __future__ import annotations

import re
import threading
from datetime import datetime
from pathlib import Path

try:
    import shiboken6
except ImportError:  # pragma: no cover
    shiboken6 = None  # type: ignore[assignment]

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .. import PROTOCOLS
from ..media import _FORMAT_OPTIONS, _detect_format, _format_duration, _get_duration
from ..storage import (
    _DEFAULT_PORTS,
    _PROTOCOL_HELP,
    _get_player_manual_protocol,
    _get_player_path,
    _get_player_protocol,
    _parse_port,
    _save_config,
)
from .controls import CardFrame, RoundButton, WheelSelector
from .frameless import FramelessDialog
from .theme import (
    ACCENT,
    BG_SURFACE,
    ERROR,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    WARNING,
    ui_font,
)


_WIN_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def validate_windows_filename(name: str) -> str | None:
    """Validate a base filename against Windows filesystem rules; return error string or None."""
    if not name or not name.strip():
        return "请输入文件名"
    if _WIN_INVALID_CHARS.search(name):
        return '文件名不能包含以下字符：< > : " / \\ | ? * 或控制字符'
    if name.endswith((" ", ".")):
        return "文件名不能以空格或英文句点（.）结尾"
    stem = name.split(".", 1)[0].strip().upper()
    if stem in _WIN_RESERVED_NAMES:
        return f"文件名“{name}”为 Windows 保留设备名，请更换其他名称"
    return None


def _qt_is_valid(obj: QObject | None) -> bool:
    if obj is None:
        return False
    if shiboken6 is not None:
        return bool(shiboken6.isValid(obj))
    return True


# ── Lightweight common dialogs ───────────────────────────────


def ask_yes_no(parent: QWidget | None, title: str, message: str, *, danger: bool = False) -> bool:
    dlg = FramelessDialog(title, parent, resizable=False)
    lay = QVBoxLayout(dlg.body_widget)
    lay.setContentsMargins(16, 12, 16, 14)
    lay.setSpacing(14)

    lbl = QLabel(message, dlg.body_widget)
    lbl.setWordWrap(True)
    lbl.setMaximumWidth(340)
    lbl.setFont(ui_font(9.2))
    lay.addWidget(lbl)

    row = QHBoxLayout()
    row.addStretch(1)
    btn_no = RoundButton("取消", parent=dlg.body_widget)
    btn_yes = RoundButton("确定", variant="danger" if danger else "primary", parent=dlg.body_widget)
    btn_no.clicked.connect(dlg.reject)
    btn_yes.clicked.connect(dlg.accept)
    row.addWidget(btn_no)
    row.addWidget(btn_yes)
    lay.addLayout(row)

    dlg.adjustSize()
    return dlg.exec() == FramelessDialog.Accepted


def show_notice(parent: QWidget | None, title: str, message: str, *, kind: str = "warning") -> None:
    dlg = FramelessDialog(title, parent, resizable=False)
    lay = QVBoxLayout(dlg.body_widget)
    lay.setContentsMargins(16, 12, 16, 14)
    lay.setSpacing(14)

    lbl = QLabel(message, dlg.body_widget)
    lbl.setWordWrap(True)
    lbl.setMaximumWidth(360)
    lbl.setFont(ui_font(9.2))
    if kind == "error":
        lbl.setStyleSheet(f"color: {ERROR};")
    lay.addWidget(lbl)

    row = QHBoxLayout()
    row.addStretch(1)
    btn_ok = RoundButton("知道了", variant="primary", parent=dlg.body_widget)
    btn_ok.clicked.connect(dlg.accept)
    row.addWidget(btn_ok)
    lay.addLayout(row)

    dlg.adjustSize()
    dlg.exec()


def ask_text(
    parent: QWidget | None,
    title: str,
    label: str,
    initial: str = "",
    *,
    placeholder: str = "",
) -> str | None:
    dlg = FramelessDialog(title, parent, resizable=False)
    dlg.setMinimumWidth(340)
    lay = QVBoxLayout(dlg.body_widget)
    lay.setContentsMargins(16, 10, 16, 14)
    lay.setSpacing(8)

    lbl = QLabel(label, dlg.body_widget)
    lbl.setStyleSheet(f"color: {TEXT_SECONDARY};")
    lay.addWidget(lbl)

    edit = QLineEdit(initial, dlg.body_widget)
    edit.setPlaceholderText(placeholder)
    edit.selectAll()
    edit.returnPressed.connect(dlg.accept)
    lay.addWidget(edit)

    row = QHBoxLayout()
    row.addStretch(1)
    btn_cancel = RoundButton("取消", parent=dlg.body_widget)
    btn_ok = RoundButton("保存", variant="primary", parent=dlg.body_widget)
    btn_cancel.clicked.connect(dlg.reject)
    btn_ok.clicked.connect(dlg.accept)
    row.addWidget(btn_cancel)
    row.addWidget(btn_ok)
    lay.addLayout(row)

    dlg.adjustSize()
    edit.setFocus()
    if dlg.exec() == FramelessDialog.Accepted:
        return edit.text().strip()
    return None


# ── Protocol ports dialog ────────────────────────────────────


class PortsDialog(FramelessDialog):
    """Compact dialog for editing DLNA/AirPlay/Cast ports and resetting defaults."""

    def __init__(self, current_ports: dict[str, int], parent: QWidget | None = None):
        super().__init__("协议端口设置", parent, resizable=False)
        self.setFixedWidth(320)
        self._edits: dict[str, QLineEdit] = {}
        self.result_ports: dict[str, int] | None = None

        lay = QVBoxLayout(self.body_widget)
        lay.setContentsMargins(14, 10, 14, 14)
        lay.setSpacing(10)

        card = CardFrame(self.body_widget)
        grid = QGridLayout(card)
        grid.setContentsMargins(12, 12, 12, 12)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)

        for idx, proto in enumerate(PROTOCOLS):
            lbl = QLabel(f"{proto.upper()} 端口", card)
            ed = QLineEdit(str(current_ports.get(proto, _DEFAULT_PORTS[proto])), card)
            ed.setPlaceholderText(str(_DEFAULT_PORTS[proto]))
            grid.addWidget(lbl, idx, 0)
            grid.addWidget(ed, idx, 1)
            self._edits[proto] = ed

        lay.addWidget(card)

        row = QHBoxLayout()
        btn_reset = RoundButton("恢复默认", variant="subtle", parent=self.body_widget)
        btn_reset.clicked.connect(self._reset_defaults)
        btn_cancel = RoundButton("取消", parent=self.body_widget)
        btn_ok = RoundButton("保存", variant="primary", parent=self.body_widget)
        btn_cancel.clicked.connect(self.reject)
        btn_ok.clicked.connect(self._confirm)
        row.addWidget(btn_reset)
        row.addStretch(1)
        row.addWidget(btn_cancel)
        row.addWidget(btn_ok)
        lay.addLayout(row)

        self.adjustSize()

    def _reset_defaults(self) -> None:
        for proto in PROTOCOLS:
            self._edits[proto].setText(str(_DEFAULT_PORTS[proto]))

    def _confirm(self) -> None:
        parsed: dict[str, int] = {}
        for proto in PROTOCOLS:
            port = _parse_port(self._edits[proto].text())
            if port is None:
                show_notice(self, "提示", f"{proto.upper()} 端口无效，请填写 1–65535 之间的整数")
                return
            parsed[proto] = port
        self.result_ports = parsed
        self.accept()


# ── RecordDialog ─────────────────────────────────────────────


class _DurationBridge(QObject):
    resolved = Signal(object, str, int)  # (duration_sec | None, text, token)


class RecordDialog(FramelessDialog):
    """Unified frameless dialog for configuring ffmpeg recording parameters."""

    def __init__(
        self,
        parent: QWidget,
        url: str,
        save_dir: str,
        stream_duration: float | None = None,
    ):
        super().__init__("录制设置", parent, resizable=True)
        self.resize(450, 560)
        self._stream_duration = stream_duration
        self._fmt_touched = False
        self._dur_touched = False
        self._dur_token = 0
        self._bridge = _DurationBridge(self)
        self._bridge.resolved.connect(self._on_duration_resolved)
        self.result_tuple: tuple[str, str, float | None] | None = None

        default_ext, _ = _detect_format(url)
        self._ext = default_ext
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        root = QVBoxLayout(self.body_widget)
        root.setContentsMargins(12, 8, 12, 12)
        root.setSpacing(10)

        scroll = QScrollArea(self.body_widget)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setStyleSheet(f"background: {BG_SURFACE};")
        inner = QWidget()
        inner.setStyleSheet(f"background: {BG_SURFACE};")
        v = QVBoxLayout(inner)
        v.setContentsMargins(0, 0, 4, 0)
        v.setSpacing(10)
        scroll.setWidget(inner)
        root.addWidget(scroll, 1)

        # Card 1: Stream & output
        card1 = CardFrame(inner)
        g1 = QGridLayout(card1)
        g1.setContentsMargins(12, 12, 12, 12)
        g1.setHorizontalSpacing(8)
        g1.setVerticalSpacing(8)

        g1.addWidget(QLabel("流地址", card1), 0, 0)
        self._url_edit = QLineEdit(url, card1)
        self._url_edit.editingFinished.connect(self._on_url_changed)
        g1.addWidget(self._url_edit, 0, 1, 1, 2)

        g1.addWidget(QLabel("保存目录", card1), 1, 0)
        self._dir_edit = QLineEdit(save_dir, card1)
        self._dir_edit.textChanged.connect(self._update_preview)
        btn_browse = RoundButton("浏览", height=26, parent=card1)
        btn_browse.clicked.connect(self._browse_dir)
        g1.addWidget(self._dir_edit, 1, 1)
        g1.addWidget(btn_browse, 1, 2)

        g1.addWidget(QLabel("文件名", card1), 2, 0)
        self._name_edit = QLineEdit(f"recording_{timestamp}", card1)
        self._name_edit.textChanged.connect(self._update_preview)
        g1.addWidget(self._name_edit, 2, 1, 1, 2)

        g1.addWidget(QLabel("输出格式", card1), 3, 0)
        self._fmt_combo = QComboBox(card1)
        for ext, name in _FORMAT_OPTIONS:
            self._fmt_combo.addItem(f"{name} ({ext})", ext)
        for i, (ext, _) in enumerate(_FORMAT_OPTIONS):
            if ext == default_ext:
                self._fmt_combo.setCurrentIndex(i)
                break
        self._fmt_combo.currentIndexChanged.connect(self._on_format_changed)
        g1.addWidget(self._fmt_combo, 3, 1, 1, 2)

        v.addWidget(card1)

        # Card 2: Duration wheels
        card2 = CardFrame(inner)
        v2 = QVBoxLayout(card2)
        v2.setContentsMargins(12, 10, 12, 12)
        v2.setSpacing(8)

        top_dur = QHBoxLayout()
        lbl_dur_title = QLabel("录制时长", card2)
        lbl_dur_title.setFont(ui_font(9.2, bold=True))
        top_dur.addWidget(lbl_dur_title)
        top_dur.addStretch(1)
        self._lbl_dur_val = QLabel("00:00:00（不限）", card2)
        self._lbl_dur_val.setStyleSheet(f"color: {ACCENT}; font-weight: 600;")
        top_dur.addWidget(self._lbl_dur_val)
        v2.addLayout(top_dur)

        presets = QHBoxLayout()
        presets.setSpacing(6)
        for text, h, m, s in [("30分钟", 0, 30, 0), ("1小时", 1, 0, 0), ("2小时", 2, 0, 0), ("不限", 0, 0, 0)]:
            b = RoundButton(text, height=24, parent=card2)
            b.clicked.connect(lambda _=False, hh=h, mm=m, ss=s: self._set_duration(hh, mm, ss))
            presets.addWidget(b)
        presets.addStretch(1)
        v2.addLayout(presets)

        wheels = QHBoxLayout()
        wheels.addStretch(1)
        self._h_wheel = WheelSelector(0, 99, card2)
        self._m_wheel = WheelSelector(0, 59, card2)
        self._s_wheel = WheelSelector(0, 59, card2)
        for w, unit in [(self._h_wheel, "时"), (self._m_wheel, "分"), (self._s_wheel, "秒")]:
            w.valueChanged.connect(self._on_wheel_changed)
            wheels.addWidget(w)
            u = QLabel(unit, card2)
            u.setStyleSheet(f"color: {TEXT_SECONDARY};")
            wheels.addWidget(u)
            wheels.addSpacing(8)
        wheels.addStretch(1)
        v2.addLayout(wheels)

        self._lbl_hint = QLabel("", card2)
        self._lbl_hint.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 8.5pt;")
        self._lbl_warn = QLabel("", card2)
        self._lbl_warn.setStyleSheet(f"color: {WARNING}; font-size: 8.5pt;")
        self._lbl_warn.setWordWrap(True)
        v2.addWidget(self._lbl_hint)
        v2.addWidget(self._lbl_warn)
        v.addWidget(card2)

        # Output preview
        self._lbl_preview = QLabel("", inner)
        self._lbl_preview.setWordWrap(True)
        self._lbl_preview.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 8.3pt; padding: 0 4px;")
        v.addWidget(self._lbl_preview)

        # Footer buttons
        footer = QHBoxLayout()
        footer.addStretch(1)
        btn_cancel = RoundButton("取消", parent=self.body_widget)
        btn_start = RoundButton("开始录制", variant="primary", parent=self.body_widget)
        btn_cancel.clicked.connect(self.reject)
        btn_start.clicked.connect(self._confirm)
        footer.addWidget(btn_cancel)
        footer.addWidget(btn_start)
        root.addLayout(footer)

        if stream_duration and stream_duration > 0:
            self._lbl_hint.setText(f"流时长：{_format_duration(stream_duration)}")
            self._prefill_duration(stream_duration)
        else:
            self._lbl_hint.setText("直播流或未知时长，建议设置录制时长")
            self._on_url_changed()

        self._update_preview()
        self._update_duration_display()

    def _set_duration(self, h: int, m: int, s: int) -> None:
        self._h_wheel.setValue(h)
        self._m_wheel.setValue(m)
        self._s_wheel.setValue(s)
        self._on_wheel_changed()

    def _prefill_duration(self, sec: float) -> None:
        total = int(sec)
        self._h_wheel.setValue(min(99, total // 3600))
        self._m_wheel.setValue((total % 3600) // 60)
        self._s_wheel.setValue(total % 60)
        self._update_duration_display()

    def _on_wheel_changed(self) -> None:
        self._dur_touched = True
        self._update_duration_display()
        self._update_duration_warning()

    def _update_duration_display(self) -> None:
        h, m, s = self._h_wheel.value(), self._m_wheel.value(), self._s_wheel.value()
        self._lbl_dur_val.setText("00:00:00（不限）" if h == m == s == 0 else f"{h:02d}:{m:02d}:{s:02d}")

    def _update_duration_warning(self) -> None:
        selected = self._h_wheel.value() * 3600 + self._m_wheel.value() * 60 + self._s_wheel.value()
        if selected > 0 and self._stream_duration and self._stream_duration > 0 and selected > self._stream_duration:
            self._lbl_warn.setText(f"超过流时长（{_format_duration(self._stream_duration)}），流结束时将自动停止")
        else:
            self._lbl_warn.setText("")

    def _browse_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择存储目录", self._dir_edit.text().strip())
        if path:
            self._dir_edit.setText(path)

    def _on_format_changed(self, idx: int) -> None:
        self._fmt_touched = True
        ext = self._fmt_combo.itemData(idx)
        if ext:
            self._ext = ext
            self._update_preview()

    def _on_url_changed(self) -> None:
        url = self._url_edit.text().strip()
        if not url:
            return
        if not self._fmt_touched:
            new_ext, _ = _detect_format(url)
            self._ext = new_ext
            for i in range(self._fmt_combo.count()):
                if self._fmt_combo.itemData(i) == new_ext:
                    self._fmt_combo.blockSignals(True)
                    self._fmt_combo.setCurrentIndex(i)
                    self._fmt_combo.blockSignals(False)
                    break
            self._update_preview()
        self._lbl_hint.setText("正在探测流时长…")
        self._dur_token += 1
        token = self._dur_token

        def worker() -> None:
            dur, text = _get_duration(url)
            if not _qt_is_valid(self) or not _qt_is_valid(self._bridge):
                return
            try:
                self._bridge.resolved.emit(dur, text, token)
            except RuntimeError:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _on_duration_resolved(self, dur: float | None, text: str, token: int) -> None:
        if not _qt_is_valid(self) or token != self._dur_token:
            return
        self._stream_duration = dur
        if dur and dur > 0:
            self._lbl_hint.setText(f"流时长：{_format_duration(dur)}")
            if not self._dur_touched:
                self._prefill_duration(dur)
        else:
            self._lbl_hint.setText(text or "直播流，建议设置录制时长")
        self._update_duration_warning()

    def done(self, result: int) -> None:
        self._dur_token += 1
        super().done(result)

    def _update_preview(self) -> None:
        d = self._dir_edit.text().strip() or "."
        name = self._name_edit.text().strip() or "recording"
        self._lbl_preview.setText(f"输出路径：{Path(d) / f'{name}{self._ext}'}")

    def _confirm(self) -> None:
        url = self._url_edit.text().strip()
        if not url:
            show_notice(self, "提示", "请输入流地址")
            return
        d = self._dir_edit.text().strip()
        if not d:
            show_notice(self, "提示", "请选择保存目录")
            return
        name = self._name_edit.text().strip()
        name_err = validate_windows_filename(name)
        if name_err:
            show_notice(self, "文件名无效", name_err)
            return
        out_path = Path(d) / f"{name}{self._ext}"
        if out_path.exists():
            if not ask_yes_no(
                self,
                "文件已存在",
                f"目标文件已存在：\n{out_path}\n\n是否覆盖原文件？",
                danger=True,
            ):
                return
        total = self._h_wheel.value() * 3600 + self._m_wheel.value() * 60 + self._s_wheel.value()
        self.result_tuple = (url, str(out_path), float(total) if total > 0 else None)
        self.accept()


# ── PlayerDialog ─────────────────────────────────────────────


class _PlayerEditDialog(FramelessDialog):
    """Add or edit a single player entry."""

    def __init__(
        self,
        title: str,
        *,
        name: str = "",
        path: str = "",
        auto_proto: str = "auto",
        manual_proto: str = "auto",
        parent: QWidget | None = None,
    ):
        super().__init__(title, parent, resizable=False)
        self.setFixedWidth(420)
        self.result_data: tuple[str, str, str, str] | None = None

        lay = QVBoxLayout(self.body_widget)
        lay.setContentsMargins(14, 10, 14, 14)
        lay.setSpacing(10)

        card = CardFrame(self.body_widget)
        g = QGridLayout(card)
        g.setContentsMargins(12, 12, 12, 12)
        g.setHorizontalSpacing(8)
        g.setVerticalSpacing(8)

        g.addWidget(QLabel("名称", card), 0, 0)
        self._name_edit = QLineEdit(name, card)
        g.addWidget(self._name_edit, 0, 1, 1, 2)

        g.addWidget(QLabel("路径", card), 1, 0)
        self._path_edit = QLineEdit(path, card)
        btn_browse = RoundButton("浏览", height=26, parent=card)
        btn_browse.clicked.connect(self._browse)
        g.addWidget(self._path_edit, 1, 1)
        g.addWidget(btn_browse, 1, 2)

        g.addWidget(QLabel("自动协议", card), 2, 0)
        self._auto_combo = QComboBox(card)
        self._auto_combo.addItems(["auto", "direct", "playlist", "ipc"])
        self._auto_combo.setCurrentText(auto_proto)
        g.addWidget(self._auto_combo, 2, 1, 1, 2)

        g.addWidget(QLabel("手动协议", card), 3, 0)
        self._manual_combo = QComboBox(card)
        self._manual_combo.addItems(["auto", "direct", "playlist", "ipc"])
        self._manual_combo.setCurrentText(manual_proto)
        g.addWidget(self._manual_combo, 3, 1, 1, 2)

        lay.addWidget(card)

        row = QHBoxLayout()
        btn_help = RoundButton("协议说明", variant="subtle", parent=self.body_widget)
        btn_help.clicked.connect(lambda: show_notice(self, "协议说明", _PROTOCOL_HELP, kind="info"))
        btn_cancel = RoundButton("取消", parent=self.body_widget)
        btn_ok = RoundButton("保存", variant="primary", parent=self.body_widget)
        btn_cancel.clicked.connect(self.reject)
        btn_ok.clicked.connect(self._confirm)
        row.addWidget(btn_help)
        row.addStretch(1)
        row.addWidget(btn_cancel)
        row.addWidget(btn_ok)
        lay.addLayout(row)

        self.adjustSize()

    def _browse(self) -> None:
        p, _ = QFileDialog.getOpenFileName(
            self, "选择播放器可执行文件", "", "可执行文件 (*.exe);;所有文件 (*.*)"
        )
        if p:
            self._path_edit.setText(p)
            if not self._name_edit.text().strip():
                self._name_edit.setText(Path(p).stem)

    def _confirm(self) -> None:
        n = self._name_edit.text().strip()
        p = self._path_edit.text().strip()
        if not n or not p:
            show_notice(self, "提示", "请填写播放器名称与路径")
            return
        self.result_data = (n, p, self._auto_combo.currentText(), self._manual_combo.currentText())
        self.accept()


class PlayerDialog(FramelessDialog):
    """Manage configured media players (add/edit/remove/reorder)."""

    playersChanged = Signal()

    def __init__(self, config: dict, parent: QWidget | None = None):
        super().__init__("播放器管理", parent, resizable=True)
        self.resize(520, 380)
        self._config = config
        self._players: dict = config.setdefault("players", {})

        lay = QVBoxLayout(self.body_widget)
        lay.setContentsMargins(12, 8, 12, 12)
        lay.setSpacing(10)

        card = CardFrame(self.body_widget)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(6, 6, 6, 6)

        self._list = QListWidget(card)
        self._list.setStyleSheet(
            "QListWidget { border: none; background: transparent; }"
            "QListWidget::item { padding: 7px 10px; border-radius: 6px; }"
            "QListWidget::item:selected { background-color: #E8F2FC; color: #0078D7; }"
            "QListWidget::item:hover:!selected { background-color: #F6F7F9; }"
        )
        self._list.itemDoubleClicked.connect(lambda _item: self._edit())
        self._list.currentRowChanged.connect(self._on_select)
        cl.addWidget(self._list)
        lay.addWidget(card, 1)

        self._lbl_path = QLabel("", self.body_widget)
        self._lbl_path.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 8.4pt;")
        self._lbl_path.setWordWrap(True)
        lay.addWidget(self._lbl_path)

        row = QHBoxLayout()
        row.setSpacing(6)
        for text, fn in [
            ("添加", self._add),
            ("编辑", self._edit),
            ("上移", lambda: self._move(-1)),
            ("下移", lambda: self._move(1)),
            ("删除", self._remove),
        ]:
            b = RoundButton(text, variant="danger" if text == "删除" else "outline", parent=self.body_widget)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch(1)
        btn_close = RoundButton("完成", variant="primary", parent=self.body_widget)
        btn_close.clicked.connect(self.accept)
        row.addWidget(btn_close)
        lay.addLayout(row)

        self._refresh()

    def _refresh(self, select_name: str | None = None) -> None:
        self._list.clear()
        for name, entry in self._players.items():
            ap = _get_player_protocol(entry)
            mp = _get_player_manual_protocol(entry)
            item = QListWidgetItem(f"{name}    ·  自动:{ap}  /  手动:{mp}")
            item.setData(Qt.UserRole, name)
            item.setToolTip(_get_player_path(entry))
            self._list.addItem(item)
            if select_name and name == select_name:
                self._list.setCurrentItem(item)
        if self._list.count() > 0 and self._list.currentRow() < 0:
            self._list.setCurrentRow(0)
        self._on_select(self._list.currentRow())

    def _selected_name(self) -> str | None:
        item = self._list.currentItem()
        return item.data(Qt.UserRole) if item else None

    def _on_select(self, _row: int) -> None:
        name = self._selected_name()
        if name and name in self._players:
            self._lbl_path.setText(f"路径：{_get_player_path(self._players[name])}")
        else:
            self._lbl_path.setText("")

    def _add(self) -> None:
        p, _ = QFileDialog.getOpenFileName(
            self, "选择播放器可执行文件", "", "可执行文件 (*.exe);;所有文件 (*.*)"
        )
        if not p:
            return
        dlg = _PlayerEditDialog("添加播放器", name=Path(p).stem, path=p, parent=self)
        if dlg.exec() == FramelessDialog.Accepted and dlg.result_data:
            name, path, ap, mp = dlg.result_data
            self._players[name] = {"path": path, "protocol": ap, "manual_protocol": mp}
            _save_config(self._config)
            self._refresh(select_name=name)
            self.playersChanged.emit()

    def _edit(self) -> None:
        old_name = self._selected_name()
        if not old_name or old_name not in self._players:
            return
        entry = self._players[old_name]
        dlg = _PlayerEditDialog(
            "编辑播放器",
            name=old_name,
            path=_get_player_path(entry),
            auto_proto=_get_player_protocol(entry),
            manual_proto=_get_player_manual_protocol(entry),
            parent=self,
        )
        if dlg.exec() == FramelessDialog.Accepted and dlg.result_data:
            new_name, path, ap, mp = dlg.result_data
            new_dict = {}
            for k, v in self._players.items():
                if k == old_name:
                    new_dict[new_name] = {"path": path, "protocol": ap, "manual_protocol": mp}
                else:
                    new_dict[k] = v
            self._players.clear()
            self._players.update(new_dict)
            if self._config.get("auto_play_player") == old_name:
                self._config["auto_play_player"] = new_name
            _save_config(self._config)
            self._refresh(select_name=new_name)
            self.playersChanged.emit()

    def _move(self, delta: int) -> None:
        name = self._selected_name()
        if not name:
            return
        keys = list(self._players.keys())
        idx = keys.index(name)
        nxt = idx + delta
        if not (0 <= nxt < len(keys)):
            return
        keys[idx], keys[nxt] = keys[nxt], keys[idx]
        ordered = {k: self._players[k] for k in keys}
        self._players.clear()
        self._players.update(ordered)
        _save_config(self._config)
        self._refresh(select_name=name)
        self.playersChanged.emit()

    def _remove(self) -> None:
        name = self._selected_name()
        if not name:
            return
        if not ask_yes_no(self, "删除播放器", f"确定要删除播放器「{name}」吗？", danger=True):
            return
        self._players.pop(name, None)
        if self._config.get("auto_play_player") == name:
            self._config["auto_play_player"] = ""
        _save_config(self._config)
        self._refresh()
        self.playersChanged.emit()
