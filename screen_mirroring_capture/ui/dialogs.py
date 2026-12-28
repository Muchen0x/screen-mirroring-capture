"""Unified frameless dialogs: Confirm, Notice, Input, Ports, Record, and Player editor."""

from __future__ import annotations

import re
import threading
from datetime import datetime
from pathlib import Path

try:
    import shiboken6
except ImportError:  # pragma: no cover
    shiboken6 = None  # type: ignore[assignment]

from PySide6.QtCore import QObject, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .. import PROTOCOLS
from ..media import (
    _FORMAT_OPTIONS,
    _detect_format,
    _format_duration,
    _get_duration,
    _is_safe_media_url,
)
from ..services.recorder_service import (
    DEFAULT_RECORD_TEMPLATE,
    RECORD_TEMPLATE_PRESETS,
    render_record_filename,
)
from ..storage import (
    _DEFAULT_PORTS,
    _PROTOCOL_HELP,
    _parse_port,
    suspend_crash_faulthandler,
)
from .controls import CardFrame, RoundButton, WheelSelector, install_overlay_scrollbar
from .frameless import FramelessDialog
from .theme import (
    ACCENT,
    BG_SURFACE,
    ERROR,
    SUCCESS,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    WARNING,
    resolve_player_icon,
    ui_font,
    wrap_url_lines,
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
    lbl.setFont(ui_font(9.0))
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
    return dlg.exec() == FramelessDialog.DialogCode.Accepted


def ask_stop_recording(
    parent: QWidget | None,
    filename: str = "",
    *,
    pending_count: int = 0,
) -> tuple[bool, bool]:
    """Ask user to confirm stopping the active recording and optionally deleting the file.

    Returns ``(confirmed, delete_file)``.
    """
    dlg = FramelessDialog("停止录制", parent, resizable=False)
    lay = QVBoxLayout(dlg.body_widget)
    lay.setContentsMargins(16, 12, 16, 14)
    lay.setSpacing(12)

    name_part = f"「{filename}」" if filename else "当前视频"
    msg = f"确认停止录制{name_part}吗？"
    if pending_count > 0:
        msg += f"\n待录队列中的 {pending_count} 项任务不受影响，将在停止后自动继续。"
    lbl = QLabel(msg, dlg.body_widget)
    lbl.setWordWrap(True)
    lbl.setMaximumWidth(360)
    lbl.setFont(ui_font(9.0))
    lay.addWidget(lbl)

    chk_delete = QCheckBox("同时删除已录制的本地文件", dlg.body_widget)
    chk_delete.setFont(ui_font(8.5))
    chk_delete.setChecked(True)
    lay.addWidget(chk_delete)

    row = QHBoxLayout()
    row.addStretch(1)
    btn_no = RoundButton("取消", parent=dlg.body_widget)
    btn_yes = RoundButton("停止录制", variant="danger", parent=dlg.body_widget)
    btn_no.clicked.connect(dlg.reject)
    btn_yes.clicked.connect(dlg.accept)
    row.addWidget(btn_no)
    row.addWidget(btn_yes)
    lay.addLayout(row)

    dlg.adjustSize()
    confirmed = dlg.exec() == FramelessDialog.DialogCode.Accepted
    return confirmed, (chk_delete.isChecked() if confirmed else False)


def ask_delete_recorded_item(
    parent: QWidget | None,
    filename: str = "",
    *,
    local_exists: bool = False,
) -> tuple[bool, bool]:
    """Ask user to confirm deleting a recorded entry and optionally its local file.

    Returns ``(confirmed, delete_file)`` with local-file deletion checked by default.
    """
    dlg = FramelessDialog("删除录制记录", parent, resizable=False)
    lay = QVBoxLayout(dlg.body_widget)
    lay.setContentsMargins(16, 12, 16, 14)
    lay.setSpacing(12)

    name_part = f"「{filename}」" if filename else "这条录制记录"
    lbl = QLabel(f"确定要删除{name_part}吗？", dlg.body_widget)
    lbl.setWordWrap(True)
    lbl.setMaximumWidth(360)
    lbl.setFont(ui_font(9.0))
    lay.addWidget(lbl)

    chk_delete: QCheckBox | None = None
    if local_exists:
        chk_delete = QCheckBox("同时删除本地录制文件", dlg.body_widget)
        chk_delete.setFont(ui_font(8.5))
        chk_delete.setChecked(True)
        lay.addWidget(chk_delete)

    row = QHBoxLayout()
    row.addStretch(1)
    btn_no = RoundButton("取消", parent=dlg.body_widget)
    btn_yes = RoundButton("删除", variant="danger", parent=dlg.body_widget)
    btn_no.clicked.connect(dlg.reject)
    btn_yes.clicked.connect(dlg.accept)
    row.addWidget(btn_no)
    row.addWidget(btn_yes)
    lay.addLayout(row)

    dlg.adjustSize()
    confirmed = dlg.exec() == FramelessDialog.DialogCode.Accepted
    delete_file = bool(confirmed and chk_delete is not None and chk_delete.isChecked())
    return confirmed, delete_file


def show_notice(parent: QWidget | None, title: str, message: str, *, kind: str = "warning") -> None:
    dlg = FramelessDialog(title, parent, resizable=False)
    lay = QVBoxLayout(dlg.body_widget)
    lay.setContentsMargins(16, 12, 16, 14)
    lay.setSpacing(14)

    lbl = QLabel(message, dlg.body_widget)
    lbl.setWordWrap(True)
    lbl.setMaximumWidth(360)
    lbl.setFont(ui_font(9.0))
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
    lbl.setFont(ui_font(9.0))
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
    if dlg.exec() == FramelessDialog.DialogCode.Accepted:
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
        *,
        template: str = DEFAULT_RECORD_TEMPLATE,
        remark: str = "",
        resolution: str = "",
        proto: str = "",
        is_recording: bool = False,
    ):
        super().__init__("录制设置", parent, resizable=True)
        self.resize(404, 386)
        self.setMinimumSize(368, 356)
        self._stream_duration = stream_duration
        self._fmt_touched = False
        self._dur_touched = False
        self._dur_token = 0
        self._created_at = datetime.now()
        self._remark = remark
        self._resolution = resolution
        self._proto = proto
        self._bridge = _DurationBridge(self)
        self._bridge.resolved.connect(self._on_duration_resolved)
        self.result_tuple: tuple[str, str, float | None] | None = None
        self.selected_template: str = (template or "").strip() or DEFAULT_RECORD_TEMPLATE

        default_ext, _ = _detect_format(url)
        self._ext = default_ext
        initial_name = render_record_filename(
            self.selected_template,
            remark=self._remark,
            resolution=self._resolution,
            proto=self._proto,
            now=self._created_at,
        )

        root = QVBoxLayout(self.body_widget)
        root.setContentsMargins(0, 6, 0, 10)
        root.setSpacing(8)

        scroll = QScrollArea(self.body_widget)
        scroll.setObjectName("RecordScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet(f"QScrollArea#RecordScroll {{ background: {BG_SURFACE}; border: none; }}")
        scroll.viewport().setObjectName("RecordScrollViewport")
        scroll.viewport().setStyleSheet(f"QWidget#RecordScrollViewport {{ background: {BG_SURFACE}; }}")
        inner = QWidget()
        inner.setObjectName("RecordInner")
        inner.setStyleSheet(f"QWidget#RecordInner {{ background: {BG_SURFACE}; }}")
        v = QVBoxLayout(inner)
        v.setContentsMargins(10, 0, 10, 0)
        v.setSpacing(8)
        scroll.setWidget(inner)
        self._vbar_overlay = install_overlay_scrollbar(scroll)
        root.addWidget(scroll, 1)

        # Card 1: Compact stream & output settings (4 tight rows)
        card1 = CardFrame(inner)
        g1 = QGridLayout(card1)
        g1.setContentsMargins(10, 8, 10, 8)
        g1.setHorizontalSpacing(6)
        g1.setVerticalSpacing(6)
        g1.setColumnStretch(1, 1)

        g1.addWidget(QLabel("流地址", card1), 0, 0)
        self._url_edit = QLineEdit(url, card1)
        self._url_edit.setFixedHeight(26)
        self._url_edit.setToolTip(wrap_url_lines(url))
        self._url_edit.editingFinished.connect(self._on_url_changed)
        g1.addWidget(self._url_edit, 0, 1, 1, 2)

        g1.addWidget(QLabel("保存目录", card1), 1, 0)
        self._dir_edit = QLineEdit(save_dir, card1)
        self._dir_edit.setFixedHeight(26)
        self._dir_edit.textChanged.connect(self._update_preview)
        btn_browse = RoundButton("浏览", height=26, parent=card1)
        btn_browse.clicked.connect(self._browse_dir)
        g1.addWidget(self._dir_edit, 1, 1)
        g1.addWidget(btn_browse, 1, 2)

        g1.addWidget(QLabel("命名模板", card1), 2, 0)
        self._tpl_combo = QComboBox(card1)
        self._tpl_combo.setFixedHeight(26)
        self._tpl_combo.setEditable(True)
        for preset in RECORD_TEMPLATE_PRESETS:
            self._tpl_combo.addItem(preset)
        self._tpl_combo.setCurrentText(self.selected_template)
        self._tpl_combo.setToolTip(
            "可用占位符：{date} {time} {datetime} {remark} {res} {proto}（自动清洗非法字符）"
        )
        self._tpl_combo.currentTextChanged.connect(self._on_template_changed)
        g1.addWidget(self._tpl_combo, 2, 1, 1, 2)

        g1.addWidget(QLabel("文件名", card1), 3, 0)
        self._name_edit = QLineEdit(initial_name, card1)
        self._name_edit.setFixedHeight(26)
        self._name_edit.textChanged.connect(self._update_preview)
        self._fmt_combo = QComboBox(card1)
        self._fmt_combo.setFixedHeight(26)
        self._fmt_combo.setFixedWidth(84)
        self._fmt_combo.setToolTip("输出封装格式")
        for ext, _name in _FORMAT_OPTIONS:
            self._fmt_combo.addItem(ext, ext)
        for i, (ext, _) in enumerate(_FORMAT_OPTIONS):
            if ext == default_ext:
                self._fmt_combo.setCurrentIndex(i)
                break
        self._fmt_combo.currentIndexChanged.connect(self._on_format_changed)
        g1.addWidget(self._name_edit, 3, 1)
        g1.addWidget(self._fmt_combo, 3, 2)

        v.addWidget(card1)

        # Card 2: Compact duration wheels (3-row wheels + 2x2 quick presets side by side)
        card2 = CardFrame(inner)
        v2 = QVBoxLayout(card2)
        v2.setContentsMargins(10, 8, 10, 8)
        v2.setSpacing(6)

        top_dur = QHBoxLayout()
        top_dur.setSpacing(6)
        lbl_dur_title = QLabel("录制时长", card2)
        lbl_dur_title.setFont(ui_font(9.0, bold=True))
        top_dur.addWidget(lbl_dur_title)
        self._lbl_hint = QLabel("", card2)
        self._lbl_hint.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 8.2pt;")
        top_dur.addWidget(self._lbl_hint, 1)
        self._lbl_dur_val = QLabel("00:00:00（不限）", card2)
        self._lbl_dur_val.setStyleSheet(f"color: {ACCENT}; font-weight: 600;")
        top_dur.addWidget(self._lbl_dur_val)
        v2.addLayout(top_dur)

        dur_body = QHBoxLayout()
        dur_body.setSpacing(8)

        wheels = QHBoxLayout()
        wheels.setSpacing(4)
        self._h_wheel = WheelSelector(0, 99, card2, item_h=24, visible=3, width=48)
        self._m_wheel = WheelSelector(0, 59, card2, item_h=24, visible=3, width=48)
        self._s_wheel = WheelSelector(0, 59, card2, item_h=24, visible=3, width=48)
        for idx_w, (w, unit) in enumerate([(self._h_wheel, "时"), (self._m_wheel, "分"), (self._s_wheel, "秒")]):
            w.valueChanged.connect(self._on_wheel_changed)
            wheels.addWidget(w)
            u = QLabel(unit, card2)
            u.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 8.3pt;")
            wheels.addWidget(u)
            if idx_w < 2:
                wheels.addSpacing(2)
        dur_body.addLayout(wheels)

        dur_body.addStretch(1)

        presets_grid = QGridLayout()
        presets_grid.setContentsMargins(0, 0, 0, 0)
        presets_grid.setHorizontalSpacing(5)
        presets_grid.setVerticalSpacing(5)
        preset_specs = [("30分钟", 0, 30, 0), ("1小时", 1, 0, 0), ("2小时", 2, 0, 0), ("不限", 0, 0, 0)]
        for i_p, (text, h, m, s) in enumerate(preset_specs):
            b = RoundButton(text, height=26, parent=card2)
            b.setMinimumWidth(56)
            b.clicked.connect(lambda _=False, hh=h, mm=m, ss=s: self._set_duration(hh, mm, ss))
            presets_grid.addWidget(b, i_p // 2, i_p % 2)
        dur_body.addLayout(presets_grid)
        v2.addLayout(dur_body)

        self._lbl_warn = QLabel("", card2)
        self._lbl_warn.setStyleSheet(f"color: {WARNING}; font-size: 8.2pt;")
        self._lbl_warn.setWordWrap(True)
        self._lbl_warn.setVisible(False)
        v2.addWidget(self._lbl_warn)
        v.addWidget(card2)

        # Output preview
        self._lbl_preview = QLabel("", inner)
        self._lbl_preview.setWordWrap(True)
        self._lbl_preview.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 8.1pt; padding: 0 2px;")
        v.addWidget(self._lbl_preview)

        # Footer buttons
        footer = QHBoxLayout()
        footer.setContentsMargins(10, 0, 10, 0)
        footer.setSpacing(6)
        footer.addStretch(1)
        btn_cancel = RoundButton("取消", height=26, parent=self.body_widget)
        btn_start = RoundButton(
            "加入录制队列" if is_recording else "开始录制",
            variant="primary",
            height=26,
            parent=self.body_widget,
        )
        btn_cancel.clicked.connect(self.reject)
        btn_start.clicked.connect(self._confirm)
        footer.addWidget(btn_cancel)
        footer.addWidget(btn_start)
        root.addLayout(footer)

        if stream_duration and stream_duration > 0:
            self._lbl_hint.setText(f"· 流 {_format_duration(stream_duration)}")
            self._prefill_duration(stream_duration)
        else:
            self._lbl_hint.setText("· 直播/未知时长")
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
            self._lbl_warn.setVisible(True)
        else:
            self._lbl_warn.setText("")
            self._lbl_warn.setVisible(False)

    def _browse_dir(self) -> None:
        with suspend_crash_faulthandler():
            path = QFileDialog.getExistingDirectory(self, "选择存储目录", self._dir_edit.text().strip())
        if path:
            self._dir_edit.setText(path)

    def _on_template_changed(self, text: str) -> None:
        tpl = (text or "").strip() or DEFAULT_RECORD_TEMPLATE
        self.selected_template = tpl
        rendered = render_record_filename(
            tpl,
            remark=self._remark,
            resolution=self._resolution,
            proto=self._proto,
            now=self._created_at,
        )
        self._name_edit.setText(rendered)

    def _on_format_changed(self, idx: int) -> None:
        self._fmt_touched = True
        ext = self._fmt_combo.itemData(idx)
        if ext:
            self._ext = ext
            self._update_preview()

    def _on_url_changed(self) -> None:
        url = self._url_edit.text().strip()
        self._url_edit.setToolTip(wrap_url_lines(url))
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
            self._lbl_hint.setText(f"· 流 {_format_duration(dur)}")
            if not self._dur_touched:
                self._prefill_duration(dur)
        else:
            self._lbl_hint.setText(f"· {text}" if text else "· 直播/未知时长")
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
        if not _is_safe_media_url(url):
            show_notice(self, "流地址无效", "流地址不能以 '-' 开头或包含换行/控制字符")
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


# ── PlayerEditDialog ─────────────────────────────────────────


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
        icon_path: str = "",
        parent: QWidget | None = None,
    ):
        super().__init__(title, parent, resizable=False)
        self.setFixedWidth(448)
        self.result_data: tuple[str, str, str, str, str] | None = None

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
        g.addWidget(self._name_edit, 0, 1, 1, 3)

        g.addWidget(QLabel("路径", card), 1, 0)
        self._path_edit = QLineEdit(path, card)
        self._path_edit.textChanged.connect(self._update_icon_preview)
        btn_browse = RoundButton("浏览", height=26, parent=card)
        btn_browse.clicked.connect(self._browse)
        g.addWidget(self._path_edit, 1, 1, 1, 2)
        g.addWidget(btn_browse, 1, 3)

        g.addWidget(QLabel("图标", card), 2, 0)
        icon_row = QHBoxLayout()
        icon_row.setContentsMargins(0, 0, 0, 0)
        icon_row.setSpacing(6)
        self._icon_preview = QLabel(card)
        self._icon_preview.setFixedSize(26, 26)
        self._icon_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_row.addWidget(self._icon_preview)
        self._icon_edit = QLineEdit(icon_path, card)
        self._icon_edit.setPlaceholderText("留空则自动提取播放器图标")
        self._icon_edit.textChanged.connect(self._update_icon_preview)
        icon_row.addWidget(self._icon_edit, 1)
        btn_icon_browse = RoundButton("选择", height=26, parent=card)
        btn_icon_browse.clicked.connect(self._browse_icon)
        icon_row.addWidget(btn_icon_browse)
        btn_icon_clear = RoundButton("默认", variant="subtle", height=26, parent=card)
        btn_icon_clear.setToolTip("清除自定义图标，恢复自动提取")
        btn_icon_clear.clicked.connect(self._icon_edit.clear)
        icon_row.addWidget(btn_icon_clear)
        g.addLayout(icon_row, 2, 1, 1, 3)

        g.addWidget(QLabel("自动协议", card), 3, 0)
        self._auto_combo = QComboBox(card)
        self._auto_combo.addItems(["auto", "direct", "playlist", "ipc"])
        self._auto_combo.setCurrentText(auto_proto)
        g.addWidget(self._auto_combo, 3, 1, 1, 3)

        g.addWidget(QLabel("手动协议", card), 4, 0)
        self._manual_combo = QComboBox(card)
        self._manual_combo.addItems(["auto", "direct", "playlist", "ipc"])
        self._manual_combo.setCurrentText(manual_proto)
        g.addWidget(self._manual_combo, 4, 1, 1, 3)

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

        self._update_icon_preview()
        self.adjustSize()

    def _update_icon_preview(self) -> None:
        ic = resolve_player_icon(self._path_edit.text().strip(), self._icon_edit.text().strip(), size=24)
        self._icon_preview.setPixmap(ic.pixmap(QSize(24, 24)))

    def _browse(self) -> None:
        with suspend_crash_faulthandler():
            p, _ = QFileDialog.getOpenFileName(
                self, "选择播放器可执行文件", "", "可执行文件 (*.exe);;所有文件 (*.*)"
            )
        if p:
            self._path_edit.setText(p)
            if not self._name_edit.text().strip():
                self._name_edit.setText(Path(p).stem)

    def _browse_icon(self) -> None:
        with suspend_crash_faulthandler():
            p, _ = QFileDialog.getOpenFileName(
                self,
                "选择播放器图标",
                self._icon_edit.text().strip() or self._path_edit.text().strip(),
                "图标或图片 (*.ico *.png *.svg *.jpg *.jpeg *.webp *.bmp *.exe);;所有文件 (*.*)",
            )
        if p:
            self._icon_edit.setText(p)

    def _confirm(self) -> None:
        n = self._name_edit.text().strip()
        p = self._path_edit.text().strip()
        if not n or not p:
            show_notice(self, "提示", "请填写播放器名称与路径")
            return
        self.result_data = (
            n,
            p,
            self._auto_combo.currentText(),
            self._manual_combo.currentText(),
            self._icon_edit.text().strip(),
        )
        self.accept()


# ── Diagnostics Dialog ───────────────────────────────────────


class DiagnosticsDialog(FramelessDialog):
    """Lightweight frameless dialog displaying LAN discovery & environment self-checks."""

    def __init__(self, report, *, on_export=None, parent: QWidget | None = None):
        super().__init__("网络与环境自检", parent, resizable=False)
        self._on_export = on_export
        self.setMinimumWidth(460)
        self.setMaximumWidth(520)

        lay = QVBoxLayout(self.body_widget)
        lay.setContentsMargins(16, 12, 16, 14)
        lay.setSpacing(10)

        counts = report.summary_counts()
        summary = QLabel(
            f"监听网卡：{report.bind_ip or '自动检测'}   ·   "
            f"正常 {counts['ok']} / 警告 {counts['warn']} / 异常 {counts['error']}",
            self.body_widget,
        )
        summary.setFont(ui_font(9.0, bold=True))
        summary.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        lay.addWidget(summary)

        scroll = QScrollArea(self.body_widget)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setMaximumHeight(320)
        scroll.setStyleSheet("background: transparent;")
        install_overlay_scrollbar(scroll)

        container = QWidget(scroll)
        container.setStyleSheet("background: transparent;")
        list_lay = QVBoxLayout(container)
        list_lay.setContentsMargins(0, 0, 4, 0)
        list_lay.setSpacing(6)

        status_meta = {
            "ok": ("正常", SUCCESS),
            "warn": ("警告", WARNING),
            "error": ("异常", ERROR),
        }
        for item in report.items:
            card = CardFrame(container)
            card_lay = QVBoxLayout(card)
            card_lay.setContentsMargins(10, 8, 10, 8)
            card_lay.setSpacing(3)

            head = QHBoxLayout()
            head.setSpacing(6)
            lbl_name = QLabel(item.name, card)
            lbl_name.setFont(ui_font(9.0, bold=True))
            lbl_name.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
            head.addWidget(lbl_name)
            head.addStretch(1)

            tag_text, tag_color = status_meta.get(item.status, (item.status, TEXT_SECONDARY))
            lbl_tag = QLabel(tag_text, card)
            lbl_tag.setFont(ui_font(8.5, bold=True))
            lbl_tag.setStyleSheet(f"color: {tag_color}; background: transparent;")
            head.addWidget(lbl_tag)
            card_lay.addLayout(head)

            lbl_detail = QLabel(item.detail, card)
            lbl_detail.setWordWrap(True)
            lbl_detail.setFont(ui_font(8.5))
            lbl_detail.setStyleSheet(f"color: {TEXT_SECONDARY}; background: transparent;")
            card_lay.addWidget(lbl_detail)

            if item.suggestion:
                lbl_sug = QLabel(f"建议：{item.suggestion}", card)
                lbl_sug.setWordWrap(True)
                lbl_sug.setFont(ui_font(8.5))
                lbl_sug.setStyleSheet(f"color: {ACCENT}; background: transparent;")
                card_lay.addWidget(lbl_sug)

            list_lay.addWidget(card)

        list_lay.addStretch(1)
        scroll.setWidget(container)
        lay.addWidget(scroll)

        footer = QHBoxLayout()
        footer.addStretch(1)
        if on_export is not None:
            btn_export = RoundButton("导出脱敏诊断包", variant="subtle", parent=self.body_widget)
            btn_export.clicked.connect(self._handle_export)
            footer.addWidget(btn_export)
        btn_close = RoundButton("关闭", variant="primary", parent=self.body_widget)
        btn_close.clicked.connect(self.accept)
        footer.addWidget(btn_close)
        lay.addLayout(footer)

        self.adjustSize()

    def _handle_export(self) -> None:
        if callable(self._on_export):
            self._on_export()
