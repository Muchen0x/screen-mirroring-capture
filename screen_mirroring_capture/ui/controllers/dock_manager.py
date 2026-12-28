"""DockManager: magnetic QueueWindow popup, swappable bottom slot, and layout constraints."""

from __future__ import annotations

import ctypes
import sys
from typing import TYPE_CHECKING

from PySide6.QtCore import QRect, QSize
from PySide6.QtWidgets import QApplication

from ...storage import _save_config
from ..queue_window import (
    _SWP_NOACTIVATE,
    _SWP_NOSIZE,
    _SWP_NOZORDER,
    _WIN32_RECT,
    _WM_ENTERSIZEMOVE,
    _WM_EXITSIZEMOVE,
    _WM_SIZING,
    WMSZ_BOTTOM,
    WMSZ_BOTTOMLEFT,
    WMSZ_BOTTOMRIGHT,
    WMSZ_LEFT,
    WMSZ_RIGHT,
    WMSZ_TOP,
    WMSZ_TOPLEFT,
    WMSZ_TOPRIGHT,
    DockEdge,
    QueueWindow,
    SnapAxisState,
    _edges,
    _from_ltrb,
    _get_cursor_pos_phys,
    _is_alt_pressed,
    _win32_get_window_rect,
    _win32_set_window_pos,
    apply_axis_detent,
    compute_docked_bounds,
    detect_dock,
    get_win32_window_rect,
    resolve_initial_bounds,
)
from ..rounded_shell import _SWP_HIDEWINDOW, _SWP_NOMOVE, _WINDOWPOS, _WM_WINDOWPOSCHANGING

if TYPE_CHECKING:
    from ..main_window import MainWindow


class DockManager:
    """Coordinates the magnetic popup window, swappable bottom slot, and splitter constraints."""

    def __init__(self, window: MainWindow) -> None:
        self._w = window
        self._main_tracking_drag: bool = False
        self._main_drag_start_rect: QRect = QRect()
        self._main_drag_start_cursor: tuple[int, int] = (0, 0)
        self._main_snap_anchor_rects: dict[str, QRect] = {}
        self._main_snap_x: SnapAxisState = SnapAxisState()
        self._main_snap_y: SnapAxisState = SnapAxisState()
        self._syncing_pos_changing: bool = False

    def panel_location(self, kind: str) -> str:
        w = self._w
        return "bottom" if w._panel_locations.get(kind) == "bottom" else "popup"

    def _popup_window(self, kind: str) -> QueueWindow:
        w = self._w
        return w._queue_window if kind == "queue" else w._log_window

    def _popup_layout(self, kind: str):
        w = self._w
        return w._popup_slot_lay if kind == "queue" else w._log_popup_slot_lay

    def _panel_widget(self, kind: str):
        w = self._w
        return w._stream_list if kind == "queue" else w._log_panel

    def _saved_bounds(self, kind: str) -> QRect:
        w = self._w
        return w._saved_queue_bounds if kind == "queue" else w._saved_log_bounds

    def _set_saved_bounds(self, kind: str, rect: QRect) -> None:
        w = self._w
        if kind == "queue":
            w._saved_queue_bounds = QRect(rect)
        else:
            w._saved_log_bounds = QRect(rect)

    def _dock_edge(self, kind: str) -> DockEdge:
        w = self._w
        return w._queue_dock_edge if kind == "queue" else w._log_dock_edge

    def _set_dock_edge(self, kind: str, edge: DockEdge) -> None:
        w = self._w
        if kind == "queue":
            w._queue_dock_edge = edge
        else:
            w._log_dock_edge = edge

    def _dock_offset(self, kind: str) -> int:
        w = self._w
        return w._queue_dock_offset if kind == "queue" else w._log_dock_offset

    def _set_dock_offset(self, kind: str, offset: int) -> None:
        w = self._w
        if kind == "queue":
            w._queue_dock_offset = int(offset)
        else:
            w._log_dock_offset = int(offset)

    def _dock_offset_phys(self, kind: str) -> int | None:
        w = self._w
        return w._queue_dock_offset_phys if kind == "queue" else w._log_dock_offset_phys

    def _set_dock_offset_phys(self, kind: str, offset_phys: int | None) -> None:
        w = self._w
        if kind == "queue":
            w._queue_dock_offset_phys = offset_phys
        else:
            w._log_dock_offset_phys = offset_phys

    def _set_saved_popup_visible(self, kind: str, visible: bool) -> None:
        w = self._w
        if kind == "queue":
            w._saved_queue_visible = bool(visible)
        else:
            w._saved_log_visible = bool(visible)

    @property
    def popup_panel_kind(self) -> str:
        w = self._w
        return "queue" if w._bottom_panel_kind == "log" else "log"

    @property
    def is_queue_window_visible(self) -> bool:
        w = self._w
        return bool(w._queue_window.isVisible() and not w._queue_window.isMinimized())

    @property
    def is_log_window_visible(self) -> bool:
        w = self._w
        return bool(w._log_window.isVisible() and not w._log_window.isMinimized())

    def is_popup_visible(self, kind: str) -> bool:
        win = self._popup_window(kind)
        return bool(win.isVisible() and not win.isMinimized())

    def is_panel_visible(self, kind: str) -> bool:
        w = self._w
        if self.panel_location(kind) == "bottom":
            return bool(w._bottom_visible and w._bottom_panel_kind == kind)
        return self.is_popup_visible(kind)

    def mount_panels_to_slots(self) -> None:
        """Mount StreamListPanel and LogPanel into bottom slot and/or their dedicated popup windows."""
        w = self._w
        for lay in (w._bottom_slot_lay, w._popup_slot_lay, w._log_popup_slot_lay):
            while lay.count():
                lay.takeAt(0)

        active_bottom: str | None = (
            w._bottom_panel_kind
            if self.panel_location(w._bottom_panel_kind) == "bottom"
            else None
        )
        w._log_panel.set_embedded_mode(active_bottom == "log")
        if active_bottom == "log":
            w._bottom_slot_lay.setContentsMargins(0, 0, 0, 0)
        elif active_bottom == "queue":
            w._bottom_slot_lay.setContentsMargins(5, 4, 5, 5)

        for kind in ("queue", "log"):
            panel_w = self._panel_widget(kind)
            if kind == active_bottom:
                panel_w.setParent(w._bottom_slot)
                w._bottom_slot_lay.addWidget(panel_w, 1)
                panel_w.show()
            else:
                pop = self._popup_window(kind)
                pop_lay = self._popup_layout(kind)
                panel_w.setParent(pop.host_widget)
                pop_lay.addWidget(panel_w, 1)
                if self.panel_location(kind) == "popup":
                    panel_w.show()
                else:
                    # Also configured for bottom, currently superseded by the other bottom panel
                    panel_w.hide()
                    if pop.isVisible():
                        pop.hide()

        w._queue_window.sync_minimum_size()
        w._log_window.sync_minimum_size()
        self.sync_window_minimum_size()

    def sync_panel_buttons(self) -> None:
        w = self._w
        log_ui_on = bool(w._config.get("show_log_panel", False))
        q_vis = self.is_panel_visible("queue")
        l_vis = self.is_panel_visible("log") if log_ui_on else False
        w._log_visible = l_vis

        q_loc = "底部" if self.panel_location("queue") == "bottom" else "独立窗口"
        l_loc = "底部" if self.panel_location("log") == "bottom" else "独立窗口"
        move_hint = "右键：切换显示位置（底部 ↔ 独立窗口）"

        w._btn_queue_toggle.set_glyph("queue_off" if q_vis else "queue_on")
        w._btn_queue_toggle.setToolTip(
            f"左键：{'隐藏' if q_vis else '显示'}播放队列（当前：{q_loc}）\n{move_hint}"
        )

        w._btn_log_toggle.setVisible(log_ui_on)
        w._btn_log_toggle.set_glyph("log_off" if l_vis else "log_on")
        w._btn_log_toggle.setToolTip(
            f"左键：{'收起' if l_vis else '展开'}日志面板（当前：{l_loc}）\n{move_hint}"
        )

    def sync_queue_button_state(self) -> None:
        self.sync_panel_buttons()

    def save_queue_window_state(self) -> None:
        w = self._w
        w._config["bottom_panel"] = w._bottom_panel_kind
        w._config["queue_panel_location"] = self.panel_location("queue")
        w._config["log_panel_location"] = self.panel_location("log")
        w._config["queue_window_visible"] = w._saved_queue_visible
        b = w._saved_queue_bounds
        if not b.isEmpty():
            w._config["queue_window_bounds"] = [b.x(), b.y(), b.width(), b.height()]
        w._config["queue_dock_edge"] = w._queue_dock_edge.value
        w._config["queue_dock_offset"] = int(w._queue_dock_offset)

        w._config["log_window_visible"] = w._saved_log_visible
        lb = w._saved_log_bounds
        if not lb.isEmpty():
            w._config["log_window_bounds"] = [lb.x(), lb.y(), lb.width(), lb.height()]
        w._config["log_dock_edge"] = w._log_dock_edge.value
        w._config["log_dock_offset"] = int(w._log_dock_offset)
        _save_config(w._config)

    def resolve_popup_bounds(self, kind: str) -> QRect:
        w = self._w
        pop = self._popup_window(kind)
        nb = pop.normal_bounds
        saved_b = self._saved_bounds(kind)
        main_rect = QRect(w.frameGeometry())

        if nb.isEmpty() and saved_b.isEmpty():
            resolved = resolve_initial_bounds(None, main_rect)
            edge, offset = detect_dock(resolved, main_rect)
            self._set_dock_edge(kind, edge)
            self._set_dock_offset(kind, offset)
            return resolved

        want_size = nb.size() if not nb.isEmpty() else saved_b.size()
        dock_edge = self._dock_edge(kind)
        dock_offset = self._dock_offset(kind)
        if dock_edge != DockEdge.NONE and w.isVisible() and not w.isMinimized():
            docked = compute_docked_bounds(main_rect, want_size, dock_edge, dock_offset)
            if not docked.isEmpty():
                return docked

        saved = nb if not nb.isEmpty() else saved_b
        return resolve_initial_bounds(saved, main_rect)

    def resolve_queue_popup_bounds(self) -> QRect:
        return self.resolve_popup_bounds("queue")

    def show_popup_window(self, kind: str, *, activate: bool) -> None:
        pop = self._popup_window(kind)
        if not pop.isVisible():
            bounds = self.resolve_popup_bounds(kind)
            pop.setGeometry(bounds)
            pop.show()
            if self._dock_edge(kind) != DockEdge.NONE:
                self.sync_docked_queue_window()
            if not activate:
                self.surface_docked_queue_window()
        if activate:
            pop.raise_()
            pop.activateWindow()
        self.sync_panel_buttons()

    def show_queue_window(self, *, activate: bool) -> None:
        self.show_popup_window("queue", activate=activate)

    def toggle_popup_window(self, kind: str) -> None:
        pop = self._popup_window(kind)
        if pop.isVisible():
            self._set_saved_popup_visible(kind, False)
            pop.hide()
        else:
            self._set_saved_popup_visible(kind, True)
            self.show_popup_window(kind, activate=True)
        self.sync_panel_buttons()
        self.save_queue_window_state()

    def toggle_popup_slot(self) -> None:
        self.toggle_popup_window("queue")

    def toggle_panel_visibility(self, kind: str) -> None:
        w = self._w
        if self.panel_location(kind) == "bottom":
            if w._bottom_visible and w._bottom_panel_kind == kind:
                w._collapse_bottom_slot()
            else:
                w._bottom_panel_kind = kind
                self.mount_panels_to_slots()
                if not w._bottom_visible:
                    w._expand_bottom_slot()
                else:
                    self.sync_splitter_top_floor(enforce_sizes=True)
                    self.sync_panel_buttons()
                self.save_queue_window_state()
        else:
            self.toggle_popup_window(kind)

    def set_panel_visible(self, kind: str, visible: bool) -> None:
        """Idempotently show or hide the requested panel regardless of which slot hosts it."""
        if self.is_panel_visible(kind) != bool(visible):
            self.toggle_panel_visibility(kind)

    def toggle_queue_window(self) -> None:
        self.toggle_panel_visibility("queue")

    def on_panel_button_right_click(self, clicked_kind: str) -> None:
        """Switch *clicked_kind* between bottom slot and its independent popup window (no swap)."""
        w = self._w
        label = "日志" if clicked_kind == "log" else "播放队列"
        cur_loc = self.panel_location(clicked_kind)

        if cur_loc == "bottom":
            if w._bottom_visible and w._bottom_panel_kind == clicked_kind:
                w._collapse_bottom_slot()
            w._panel_locations[clicked_kind] = "popup"
            self.mount_panels_to_slots()
            self._set_saved_popup_visible(clicked_kind, True)
            self.show_popup_window(clicked_kind, activate=True)
            self.sync_panel_buttons()
            self.save_queue_window_state()
            w._toast.show_message(f"已将{label}移至独立窗口")
        else:
            pop = self._popup_window(clicked_kind)
            self._set_saved_popup_visible(clicked_kind, False)
            if pop.isVisible():
                pop.hide()
            w._panel_locations[clicked_kind] = "bottom"
            w._bottom_panel_kind = clicked_kind
            self.mount_panels_to_slots()
            if not w._bottom_visible:
                w._expand_bottom_slot()
            else:
                self.sync_splitter_top_floor(enforce_sizes=True)
                self.sync_panel_buttons()
            self.save_queue_window_state()
            w._toast.show_message(f"已将{label}移至主窗口底部")

    def on_popup_window_user_hidden(self, kind: str) -> None:
        self._set_saved_popup_visible(kind, False)
        self.sync_panel_buttons()
        self.save_queue_window_state()

    def on_queue_window_user_hidden(self) -> None:
        self.on_popup_window_user_hidden("queue")

    def on_popup_window_bounds_committed(self, kind: str, rect: QRect) -> None:
        w = self._w
        pop = self._popup_window(kind)
        self._set_saved_bounds(kind, rect)
        if w.isVisible() and not w.isMinimized():
            m_phys = _win32_get_window_rect(int(w.winId())) if sys.platform == "win32" else None
            q_phys = (
                _win32_get_window_rect(int(pop.winId()))
                if sys.platform == "win32" and pop.isVisible()
                else None
            )
            if m_phys is not None and q_phys is not None:
                dpr = max(1.0, float(w.devicePixelRatioF()))
                tol_phys = max(2, round(2 * dpr))
                edge, offset_phys = detect_dock(q_phys, m_phys, tol=tol_phys)
                self._set_dock_edge(kind, edge)
                if edge != DockEdge.NONE:
                    self._set_dock_offset_phys(kind, offset_phys)
                    self._set_dock_offset(kind, round(offset_phys / dpr))
                    target_phys = compute_docked_bounds(m_phys, q_phys.size(), edge, offset_phys)
                    if not target_phys.isEmpty() and q_phys != target_phys:
                        pop.move_physical_without_activate(target_phys)
                        self._set_saved_bounds(kind, QRect(pop.frameGeometry()))
                else:
                    self._set_dock_offset_phys(kind, None)
                    self._set_dock_offset(kind, 0)
            else:
                edge, offset = detect_dock(rect, QRect(w.frameGeometry()))
                self._set_dock_edge(kind, edge)
                self._set_dock_offset(kind, offset)
                self._set_dock_offset_phys(kind, None)
        else:
            self._set_dock_edge(kind, DockEdge.NONE)
            self._set_dock_offset(kind, 0)
            self._set_dock_offset_phys(kind, None)
        self.save_queue_window_state()

    def on_queue_window_bounds_committed(self, rect: QRect) -> None:
        self.on_popup_window_bounds_committed("queue", rect)

    def sync_docked_queue_window(self) -> None:
        w = self._w
        if not w.isVisible() or w.isMinimized() or w.isMaximized():
            return
        m_phys = _win32_get_window_rect(int(w.winId())) if sys.platform == "win32" else None
        dpr = max(1.0, float(w.devicePixelRatioF()))
        for kind in ("queue", "log"):
            pop = self._popup_window(kind)
            edge = self._dock_edge(kind)
            if not pop.isVisible() or edge == DockEdge.NONE:
                continue
            q_phys = _win32_get_window_rect(int(pop.winId())) if sys.platform == "win32" else None
            if m_phys is not None and q_phys is not None:
                off_phys = self._dock_offset_phys(kind)
                offset_phys = off_phys if off_phys is not None else round(self._dock_offset(kind) * dpr)
                target_phys = compute_docked_bounds(m_phys, q_phys.size(), edge, offset_phys)
                if not target_phys.isEmpty() and q_phys != target_phys:
                    pop.move_physical_without_activate(target_phys)
                continue
            target = compute_docked_bounds(
                QRect(w.frameGeometry()),
                pop.size(),
                edge,
                self._dock_offset(kind),
            )
            if not target.isEmpty() and pop.frameGeometry() != target:
                pop.move_without_activate(target)

    def _sync_docked_queue_on_pos_changing(self, msg_lparam: int) -> None:
        """Synchronously move all docked popup windows before Win32 commits MainWindow geometry."""
        if self._syncing_pos_changing or sys.platform != "win32" or not msg_lparam:
            return
        w = self._w
        if not w.isVisible() or w.isMinimized() or w.isMaximized():
            return
        docked_kinds = [
            kind
            for kind in ("queue", "log")
            if self._popup_window(kind).isVisible() and self._dock_edge(kind) != DockEdge.NONE
        ]
        if not docked_kinds:
            return
        wp = _WINDOWPOS.from_address(int(msg_lparam))
        if wp.flags & _SWP_HIDEWINDOW:
            return
        no_move = bool(wp.flags & _SWP_NOMOVE)
        no_size = bool(wp.flags & _SWP_NOSIZE)
        if no_move and no_size:
            return
        m_cur = _win32_get_window_rect(int(w.winId()))
        if m_cur is None:
            return
        mx = m_cur.x() if no_move else int(wp.x)
        my = m_cur.y() if no_move else int(wp.y)
        mw = m_cur.width() if no_size else int(wp.cx)
        mh = m_cur.height() if no_size else int(wp.cy)
        if mw <= 0 or mh <= 0:
            return
        m_next = QRect(mx, my, mw, mh)
        dpr = max(1.0, float(w.devicePixelRatioF()))
        self._syncing_pos_changing = True
        try:
            flags = _SWP_NOACTIVATE | _SWP_NOZORDER | _SWP_NOSIZE
            for kind in docked_kinds:
                pop = self._popup_window(kind)
                q_hwnd = int(pop.winId())
                q_phys = _win32_get_window_rect(q_hwnd)
                if q_phys is None:
                    continue
                off_phys = self._dock_offset_phys(kind)
                offset_phys = off_phys if off_phys is not None else round(self._dock_offset(kind) * dpr)
                target_phys = compute_docked_bounds(m_next, q_phys.size(), self._dock_edge(kind), offset_phys)
                if target_phys.isEmpty() or target_phys == q_phys:
                    continue
                _win32_set_window_pos(
                    q_hwnd,
                    0,
                    target_phys.x(),
                    target_phys.y(),
                    target_phys.width(),
                    target_phys.height(),
                    flags,
                )
        finally:
            self._syncing_pos_changing = False

    def _handle_main_sizing_snap(self, edge: int, lparam: int) -> bool:
        """Apply magnetic detent when resizing MainWindow near or collinear with visible popup windows."""
        w = self._w
        anchors: list[tuple[str, QRect]] = []
        for kind in ("queue", "log"):
            pop = self._popup_window(kind)
            if not pop.isVisible():
                continue
            rc = self._main_snap_anchor_rects.get(kind) or get_win32_window_rect(pop)
            if not rc.isEmpty():
                anchors.append((kind, rc))
        if not anchors:
            return False

        cur_x, cur_y = _get_cursor_pos_phys()
        dx = cur_x - self._main_drag_start_cursor[0]
        dy = cur_y - self._main_drag_start_cursor[1]
        sl, st, sr, sb = _edges(self._main_drag_start_rect)
        left, top, right, bottom = sl, st, sr, sb

        dpr = max(1.0, float(w.devicePixelRatioF()))
        min_sz = w.minimumSize()
        min_w_px = max(1, int(round(min_sz.width() * dpr)))
        min_h_px = max(1, int(round(min_sz.height() * dpr)))

        if edge in (WMSZ_LEFT, WMSZ_TOPLEFT, WMSZ_BOTTOMLEFT):
            left = min(right - min_w_px, sl + dx)
        elif edge in (WMSZ_RIGHT, WMSZ_TOPRIGHT, WMSZ_BOTTOMRIGHT):
            right = max(left + min_w_px, sr + dx)
        if edge in (WMSZ_TOP, WMSZ_TOPLEFT, WMSZ_TOPRIGHT):
            top = min(bottom - min_h_px, st + dy)
        elif edge in (WMSZ_BOTTOM, WMSZ_BOTTOMLEFT, WMSZ_BOTTOMRIGHT):
            bottom = max(top + min_h_px, sb + dy)

        raw = _from_ltrb(left, top, right, bottom)
        if _is_alt_pressed():
            self._main_snap_x = SnapAxisState()
            self._main_snap_y = SnapAxisState()
            res = raw
        else:
            snap_enter = round(QueueWindow.SNAP_ENTER * dpr)
            snap_break = round(QueueWindow.SNAP_BREAK * dpr)
            cand_x: list[int] = []
            cand_y: list[int] = []
            for kind, anchor in anchors:
                al, at, ar, ab = _edges(anchor)
                dock_edge = self._dock_edge(kind)
                if dock_edge == DockEdge.NONE:
                    cand_x.extend((al, ar))
                    cand_y.extend((at, ab))
                elif dock_edge in (DockEdge.LEFT, DockEdge.RIGHT):
                    cand_y.extend((at, ab))
                else:
                    cand_x.extend((al, ar))

            rl, rt, rr, rb = _edges(raw)
            if cand_x and edge in (WMSZ_LEFT, WMSZ_TOPLEFT, WMSZ_BOTTOMLEFT):
                snapped = apply_axis_detent(rl, cand_x, snap_enter, snap_break, self._main_snap_x)
                if snapped <= rr - min_w_px:
                    rl = snapped
            elif cand_x and edge in (WMSZ_RIGHT, WMSZ_TOPRIGHT, WMSZ_BOTTOMRIGHT):
                snapped = apply_axis_detent(rr, cand_x, snap_enter, snap_break, self._main_snap_x)
                if snapped >= rl + min_w_px:
                    rr = snapped
            else:
                self._main_snap_x = SnapAxisState()

            if cand_y and edge in (WMSZ_TOP, WMSZ_TOPLEFT, WMSZ_TOPRIGHT):
                snapped = apply_axis_detent(rt, cand_y, snap_enter, snap_break, self._main_snap_y)
                if snapped <= rb - min_h_px:
                    rt = snapped
            elif cand_y and edge in (WMSZ_BOTTOM, WMSZ_BOTTOMLEFT, WMSZ_BOTTOMRIGHT):
                snapped = apply_axis_detent(rb, cand_y, snap_enter, snap_break, self._main_snap_y)
                if snapped >= rt + min_h_px:
                    rb = snapped
            else:
                self._main_snap_y = SnapAxisState()
            res = _from_ltrb(rl, rt, rr, rb)

        rl, rt, rr, rb = _edges(res)
        if rr - rl < min_w_px:
            if edge in (WMSZ_LEFT, WMSZ_TOPLEFT, WMSZ_BOTTOMLEFT):
                rl = rr - min_w_px
            else:
                rr = rl + min_w_px
        if rb - rt < min_h_px:
            if edge in (WMSZ_TOP, WMSZ_TOPLEFT, WMSZ_TOPRIGHT):
                rt = rb - min_h_px
            else:
                rb = rt + min_h_px

        rc_ptr = ctypes.cast(lparam, ctypes.POINTER(_WIN32_RECT))
        rc_ptr.contents.left = rl
        rc_ptr.contents.top = rt
        rc_ptr.contents.right = rr
        rc_ptr.contents.bottom = rb
        return True

    def handle_main_native_event(self, message) -> tuple[bool, int]:
        """Handle Win32 move/resize messages on MainWindow for lockstep docking & resize detent."""
        if sys.platform != "win32":
            return False, 0
        try:
            from ctypes import wintypes

            msg = wintypes.MSG.from_address(int(message))
            m = msg.message
            if m == _WM_WINDOWPOSCHANGING and msg.lParam:
                self._sync_docked_queue_on_pos_changing(int(msg.lParam))
                return False, 0
            if m == _WM_ENTERSIZEMOVE:
                w = self._w
                self._main_tracking_drag = True
                self._main_drag_start_rect = get_win32_window_rect(w)
                self._main_drag_start_cursor = _get_cursor_pos_phys()
                self._main_snap_anchor_rects = {
                    kind: get_win32_window_rect(self._popup_window(kind))
                    for kind in ("queue", "log")
                    if self._popup_window(kind).isVisible()
                }
                self._main_snap_x = SnapAxisState()
                self._main_snap_y = SnapAxisState()
                return False, 0
            if m == _WM_SIZING and self._main_tracking_drag and msg.lParam:
                if self._handle_main_sizing_snap(int(msg.wParam), int(msg.lParam)):
                    return True, 1
                return False, 0
            if m == _WM_EXITSIZEMOVE:
                self._main_tracking_drag = False
                self._main_snap_anchor_rects = {}
                self._main_snap_x = SnapAxisState()
                self._main_snap_y = SnapAxisState()
                w = self._w
                if not w.isMinimized() and not w.isMaximized():
                    m_phys = _win32_get_window_rect(int(w.winId()))
                    if m_phys is not None:
                        dpr = max(1.0, float(w.devicePixelRatioF()))
                        tol_phys = max(2, round(2 * dpr))
                        changed = False
                        for kind in ("queue", "log"):
                            pop = self._popup_window(kind)
                            if not pop.isVisible() or self._dock_edge(kind) != DockEdge.NONE:
                                continue
                            q_phys = _win32_get_window_rect(int(pop.winId()))
                            if q_phys is None:
                                continue
                            edge, offset_phys = detect_dock(q_phys, m_phys, tol=tol_phys)
                            if edge != DockEdge.NONE:
                                self._set_dock_edge(kind, edge)
                                self._set_dock_offset_phys(kind, offset_phys)
                                self._set_dock_offset(kind, round(offset_phys / dpr))
                                changed = True
                        if changed:
                            self.save_queue_window_state()
                return False, 0
        except Exception:
            pass
        return False, 0

    def surface_docked_queue_window(self) -> None:
        w = self._w
        if not w.isVisible() or w.isMinimized():
            return
        try:
            w.rounded_shell.sync_z_order(w)
            anchor = w.rounded_shell.bottom_hwnd(w)
            for kind in ("queue", "log"):
                pop = self._popup_window(kind)
                if pop.isVisible() and self._dock_edge(kind) != DockEdge.NONE:
                    pop.place_directly_behind(anchor)
                    anchor = pop.rounded_shell.bottom_hwnd(pop) or anchor
        except Exception:
            pass

    def surface_main_behind_docked_window(self, kind: str = "queue") -> None:
        w = self._w
        if not w.isVisible() or w.isMinimized():
            return
        pop = self._popup_window(kind)
        if not pop.isVisible() or self._dock_edge(kind) == DockEdge.NONE:
            return
        if sys.platform != "win32":
            return
        try:
            pop.rounded_shell.sync_z_order(pop)
            anchor = pop.rounded_shell.bottom_hwnd(pop)
            hwnd = int(w.winId())
            if anchor and hwnd:
                _win32_set_window_pos(hwnd, anchor, 0, 0, 0, 0, 0x0010 | 0x0002 | 0x0001)
                w.rounded_shell.sync_z_order(w)
        except Exception:
            pass

    def surface_main_behind_docked_queue_window(self) -> None:
        self.surface_main_behind_docked_window("queue")

    def top_pane_required_height(self) -> int:
        """Compute exact height needed by top_pane at the live window width so no component is squeezed."""
        w = self._w
        bw = 0 if w.isMaximized() else 2
        pane_w = max(120, w.width() - bw) if w.width() > 20 else max(120, w._top_pane.width())
        inner_w = max(80, pane_w - 36)
        if w._meta_row_widget.isVisible() and w._lbl_stream_info.isVisible() and w._lbl_stream_info.text():
            h_lbl = max(24, w._lbl_stream_info.heightForWidth(inner_w))
            if w._lbl_stream_info.minimumHeight() != h_lbl or w._lbl_stream_info.maximumHeight() != h_lbl:
                w._lbl_stream_info.setFixedHeight(h_lbl)
                w._lbl_stream_info.updateGeometry()
            if w._meta_row_widget.minimumHeight() != h_lbl or w._meta_row_widget.maximumHeight() != h_lbl:
                w._meta_row_widget.setFixedHeight(h_lbl)
                w._meta_row_widget.updateGeometry()
        else:
            if w._lbl_stream_info.minimumHeight() != 0 or w._lbl_stream_info.maximumHeight() < 16777215:
                w._lbl_stream_info.setMinimumHeight(0)
                w._lbl_stream_info.setMaximumHeight(16777215)
                w._lbl_stream_info.updateGeometry()
            if w._meta_row_widget.minimumHeight() != 0 or w._meta_row_widget.maximumHeight() < 16777215:
                w._meta_row_widget.setMinimumHeight(0)
                w._meta_row_widget.setMaximumHeight(16777215)
                w._meta_row_widget.updateGeometry()

        w._players_area.sync_height(avail_w=inner_w, emit_signal=False)
        hero_lay = w._hero_card.layout()
        if hero_lay is not None:
            hero_lay.activate()
        w._hero_card.updateGeometry()
        lay = w._top_pane.layout()
        if lay is None:
            return 0
        lay.activate()
        req = lay.heightForWidth(pane_w) if lay.hasHeightForWidth() else -1
        if req <= 0:
            req = lay.sizeHint().height()
        return max(0, req)

    def dynamic_minimum_size(self) -> QSize:
        """Return exact minimum window size that keeps all visible components uncrushed."""
        w = self._w
        bw = 0 if w.isMaximized() else 2
        title_h = w.title_bar.height() if w.title_bar.height() > 0 else w.title_bar.sizeHint().height()
        top_lay = w._top_pane.layout()
        top_m = top_lay.contentsMargins() if top_lay is not None else None
        top_h_pad = (top_m.left() + top_m.right()) if top_m is not None else 10

        w_title = w.title_bar.minimumSizeHint().width() + bw
        w_recv = w._receiver_card.minimumSizeHint().width() + top_h_pad + bw
        w_hero = w._hero_card.minimumSizeHint().width() + top_h_pad + bw
        min_w = max(240, w_title, w_recv, w_hero)

        top_req = self.top_pane_required_height()
        if w._bottom_visible:
            bm = w._bottom_slot_lay.contentsMargins()
            bottom_child = w._log_panel if w._bottom_panel_kind == "log" else w._stream_list
            b_min = bottom_child.content_minimum_size()
            min_w = max(min_w, b_min.width() + bm.left() + bm.right() + bw)
            min_h = bw + title_h + top_req + w._splitter.handleWidth() + b_min.height() + bm.top() + bm.bottom()
        else:
            min_h = bw + title_h + top_req
        return QSize(min_w, max(160, min_h))

    def sync_window_minimum_size(self) -> QSize:
        w = self._w
        if getattr(w, "_syncing_min_size", False):
            return w.minimumSize()
        setattr(w, "_syncing_min_size", True)
        try:
            ms = w.dynamic_minimum_size()
            if w.minimumSize() != ms:
                w.setMinimumSize(ms)
            return ms
        finally:
            setattr(w, "_syncing_min_size", False)

    def sync_splitter_top_floor(self, *, enforce_sizes: bool = True) -> int:
        """Adaptively clamp the splitter upper bound and window minimum size so no component is squeezed."""
        w = self._w
        req = self.top_pane_required_height()
        if not w._bottom_visible:
            w._top_pane.setMinimumHeight(0)
            self.sync_window_minimum_size()
            return req
        handle_h = w._splitter.handleWidth()
        avail = max(0, w._splitter.height() - handle_h)
        floor = min(req, avail) if avail > 0 else 0
        w._top_pane.setMinimumHeight(floor)
        if enforce_sizes and avail > 0:
            sizes = w._splitter.sizes()
            if len(sizes) == 2 and sizes[0] < floor:
                w._splitter.setSizes([floor, max(0, avail - floor)])
        self.sync_window_minimum_size()
        return req

    def collapse_bottom_slot(self, *, record_height: bool = True) -> None:
        w = self._w
        if not w._bottom_visible:
            return
        sizes = w._splitter.sizes()
        bottom_h = sizes[1] if len(sizes) == 2 else 0
        if record_height and bottom_h >= 40:
            w._saved_bottom_height = bottom_h
            w._saved_log_height = bottom_h
        handle_h = w._splitter.handleWidth()
        cut_h = (bottom_h + handle_h) if bottom_h > 0 else 0
        w._bottom_slot.hide()
        w._bottom_visible = False
        w._top_pane.setMinimumHeight(0)
        ms = self.sync_window_minimum_size()
        if not w.isMaximized() and cut_h > 0:
            w.resize(w.width(), max(ms.height(), w.height() - cut_h))
        self.sync_panel_buttons()

    def expand_bottom_slot(self) -> None:
        w = self._w
        if w._bottom_visible:
            return
        want_h = max(80, w._saved_bottom_height)
        handle_h = w._splitter.handleWidth()
        top_h = w._splitter.height()
        if not w.isMaximized() and w.isVisible():
            target_h = w.height() + want_h + handle_h
            screen = w.screen() or QApplication.primaryScreen()
            if screen is not None:
                avail = screen.availableGeometry()
                max_h = avail.bottom() - w.y() + 1
                if max_h > w.height():
                    target_h = min(target_h, max_h)
            w.resize(w.width(), max(w.height(), target_h))
        w._bottom_slot.show()
        w._bottom_visible = True
        self.sync_window_minimum_size()
        total = max(1, w._splitter.height() - handle_h)
        req_top = self.top_pane_required_height()
        min_top = min(req_top, total)
        if not w.isMaximized() and top_h >= 120 and total > top_h + 40:
            actual_top = max(min_top, top_h)
            actual_bottom = max(0, total - actual_top)
        else:
            actual_bottom = min(want_h, max(0, total - min_top))
            actual_top = max(min_top, total - actual_bottom)
        w._top_pane.setMinimumHeight(min_top)
        w._splitter.setSizes([actual_top, actual_bottom])
        self.sync_panel_buttons()

    def toggle_log_panel(self) -> None:
        self.toggle_panel_visibility("log")

    def on_splitter_moved(self, _pos: int, _index: int) -> None:
        w = self._w
        sizes = w._splitter.sizes()
        if len(sizes) == 2:
            if sizes[1] <= 8 and w._bottom_visible:
                w._collapse_bottom_slot(record_height=False)
                return
            self.sync_splitter_top_floor(enforce_sizes=True)
            sizes = w._splitter.sizes()
            if len(sizes) == 2 and sizes[1] >= 40:
                w._saved_bottom_height = sizes[1]
                w._saved_log_height = sizes[1]
