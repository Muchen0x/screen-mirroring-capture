"""DockManager: magnetic QueueWindow popup, swappable bottom slot, and layout constraints."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer
from PySide6.QtWidgets import QApplication, QSizePolicy

from ...storage import _save_config
from ..queue_window import (
    DockEdge,
    QueueWindow,
    _win32_get_window_rect,
    _win32_set_window_pos,
    compute_docked_bounds,
    detect_dock,
    get_win32_window_rect,
    resolve_initial_bounds,
)
from ..theme import BG_SURFACE

if TYPE_CHECKING:
    from ..main_window import MainWindow


class DockManager:
    """Coordinates the magnetic popup window, swappable bottom slot, and splitter constraints."""

    def __init__(self, window: MainWindow) -> None:
        self._w = window

    @property
    def popup_panel_kind(self) -> str:
        w = self._w
        return "queue" if w._bottom_panel_kind == "log" else "log"

    @property
    def is_queue_window_visible(self) -> bool:
        w = self._w
        return bool(w._queue_window.isVisible() and not w._queue_window.isMinimized())

    def is_panel_visible(self, kind: str) -> bool:
        w = self._w
        if kind == w._bottom_panel_kind:
            return w._bottom_visible
        return w.is_queue_window_visible

    def mount_panels_to_slots(self) -> None:
        """Mount LogPanel and StreamListPanel into bottom slot & independent popup slot."""
        w = self._w
        for lay in (w._bottom_slot_lay, w._popup_slot_lay):
            while lay.count():
                lay.takeAt(0)

        bottom_w = w._log_panel if w._bottom_panel_kind == "log" else w._stream_list
        popup_w = w._stream_list if w._bottom_panel_kind == "log" else w._log_panel

        w._log_panel.set_embedded_mode(w._bottom_panel_kind == "log")
        if w._bottom_panel_kind == "log":
            w._bottom_slot_lay.setContentsMargins(0, 0, 0, 0)
            w._queue_window.set_title("播放队列")
        else:
            w._bottom_slot_lay.setContentsMargins(5, 4, 5, 5)
            w._queue_window.set_title("日志")

        bottom_w.setParent(w._bottom_slot)
        w._bottom_slot_lay.addWidget(bottom_w, 1)
        bottom_w.show()

        popup_w.setParent(w._queue_window.host_widget)
        w._popup_slot_lay.addWidget(popup_w, 1)
        popup_w.show()

        w._queue_window.sync_minimum_size()
        self.sync_window_minimum_size()

    def sync_panel_buttons(self) -> None:
        w = self._w
        q_vis = self.is_panel_visible("queue")
        l_vis = self.is_panel_visible("log")
        w._log_visible = l_vis

        q_loc = "底部" if w._bottom_panel_kind == "queue" else "独立窗口"
        l_loc = "底部" if w._bottom_panel_kind == "log" else "独立窗口"
        swap_hint = "右键：交换队列与日志位置" if (q_vis and l_vis) else "右键：切换显示位置（底部 ↔ 独立窗口）"

        w._btn_queue_toggle.set_glyph("queue_off" if q_vis else "queue_on")
        w._btn_queue_toggle.setToolTip(
            f"左键：{'隐藏' if q_vis else '显示'}播放队列（当前：{q_loc}）\n{swap_hint}"
        )

        w._btn_log_toggle.set_glyph("log_off" if l_vis else "log_on")
        w._btn_log_toggle.setToolTip(
            f"左键：{'收起' if l_vis else '展开'}日志面板（当前：{l_loc}）\n{swap_hint}"
        )

    def sync_queue_button_state(self) -> None:
        w = self._w
        self.sync_panel_buttons()

    def save_queue_window_state(self) -> None:
        w = self._w
        w._config["bottom_panel"] = w._bottom_panel_kind
        w._config["queue_window_visible"] = w._saved_queue_visible
        b = w._saved_queue_bounds
        if not b.isEmpty():
            w._config["queue_window_bounds"] = [b.x(), b.y(), b.width(), b.height()]
        w._config["queue_dock_edge"] = w._queue_dock_edge.value
        w._config["queue_dock_offset"] = int(w._queue_dock_offset)
        _save_config(w._config)

    def resolve_queue_popup_bounds(self) -> QRect:
        w = self._w
        nb = w._queue_window.normal_bounds
        if not nb.isEmpty():
            want_size = nb.size()
        elif not w._saved_queue_bounds.isEmpty():
            want_size = w._saved_queue_bounds.size()
        else:
            want_size = QSize(QueueWindow.DEFAULT_WIDTH, QueueWindow.DEFAULT_HEIGHT)

        main_rect = QRect(w.frameGeometry())
        if w._queue_dock_edge != DockEdge.NONE and w.isVisible() and not w.isMinimized():
            docked = compute_docked_bounds(main_rect, want_size, w._queue_dock_edge, w._queue_dock_offset)
            if not docked.isEmpty():
                return docked

        saved = nb if not nb.isEmpty() else w._saved_queue_bounds
        resolved = resolve_initial_bounds(saved if not saved.isEmpty() else None, main_rect)
        if saved.isEmpty():
            edge, offset = detect_dock(resolved, main_rect)
            w._queue_dock_edge = edge
            w._queue_dock_offset = offset
        return resolved

    def show_queue_window(self, *, activate: bool) -> None:
        w = self._w
        if not w._queue_window.isVisible():
            bounds = self.resolve_queue_popup_bounds()
            w._queue_window.setGeometry(bounds)
            w._queue_window.show()
            if w._queue_dock_edge != DockEdge.NONE:
                w._sync_docked_queue_window()
            if not activate:
                self.surface_docked_queue_window()
        if activate:
            w._queue_window.raise_()
            w._queue_window.activateWindow()
        self.sync_queue_button_state()

    def toggle_popup_slot(self) -> None:
        w = self._w
        if w._queue_window.isVisible():
            w._saved_queue_visible = False
            w._queue_window.hide()
        else:
            w._saved_queue_visible = True
            self.show_queue_window(activate=True)
        self.sync_panel_buttons()
        self.save_queue_window_state()

    def toggle_panel_visibility(self, kind: str) -> None:
        w = self._w
        if kind == w._bottom_panel_kind:
            if w._bottom_visible:
                w._collapse_bottom_slot()
            else:
                w._expand_bottom_slot()
        else:
            self.toggle_popup_slot()

    def toggle_queue_window(self) -> None:
        w = self._w
        self.toggle_panel_visibility("queue")

    def on_panel_button_right_click(self, _clicked_kind: str) -> None:
        w = self._w
        log_vis = self.is_panel_visible("log")
        queue_vis = self.is_panel_visible("queue")

        if log_vis and queue_vis:
            w._bottom_panel_kind = w._popup_panel_kind
            self.mount_panels_to_slots()
            self.sync_panel_buttons()
            self.save_queue_window_state()
            w._toast.show_message("已交换队列与日志的显示位置")
            return

        if not log_vis and not queue_vis:
            w._bottom_panel_kind = w._popup_panel_kind
            self.mount_panels_to_slots()
            self.sync_panel_buttons()
            self.save_queue_window_state()
            w._toast.show_message("已交换队列与日志的默认显示位置")
            return

        # Exactly one panel is visible -> move that visible panel to the other slot
        active_kind = "log" if log_vis else "queue"
        label = "日志" if active_kind == "log" else "播放队列"
        if active_kind == w._bottom_panel_kind:
            w._collapse_bottom_slot()
            w._bottom_panel_kind = w._popup_panel_kind
            self.mount_panels_to_slots()
            w._saved_queue_visible = True
            self.show_queue_window(activate=True)
            self.sync_panel_buttons()
            self.save_queue_window_state()
            w._toast.show_message(f"已将{label}移至独立窗口")
        else:
            w._saved_queue_visible = False
            w._queue_window.hide()
            w._bottom_panel_kind = active_kind
            self.mount_panels_to_slots()
            w._expand_bottom_slot()
            self.sync_panel_buttons()
            self.save_queue_window_state()
            w._toast.show_message(f"已将{label}移至主窗口底部")

    def on_queue_window_user_hidden(self) -> None:
        w = self._w
        w._saved_queue_visible = False
        self.sync_queue_button_state()
        self.save_queue_window_state()

    def on_queue_window_bounds_committed(self, rect: QRect) -> None:
        w = self._w
        w._saved_queue_bounds = QRect(rect)
        if w.isVisible() and not w.isMinimized():
            m_phys = _win32_get_window_rect(int(w.winId())) if sys.platform == "win32" else None
            q_phys = (
                _win32_get_window_rect(int(w._queue_window.winId()))
                if sys.platform == "win32" and w._queue_window.isVisible()
                else None
            )
            if m_phys is not None and q_phys is not None:
                dpr = max(1.0, float(w.devicePixelRatioF()))
                tol_phys = max(2, round(2 * dpr))
                edge, offset_phys = detect_dock(q_phys, m_phys, tol=tol_phys)
                w._queue_dock_edge = edge
                if edge != DockEdge.NONE:
                    w._queue_dock_offset_phys = offset_phys
                    w._queue_dock_offset = round(offset_phys / dpr)
                    target_phys = compute_docked_bounds(m_phys, q_phys.size(), edge, offset_phys)
                    if not target_phys.isEmpty() and q_phys != target_phys:
                        w._queue_window.move_physical_without_activate(target_phys)
                        w._saved_queue_bounds = QRect(w._queue_window.frameGeometry())
                else:
                    w._queue_dock_offset_phys = None
                    w._queue_dock_offset = 0
            else:
                edge, offset = detect_dock(rect, QRect(w.frameGeometry()))
                w._queue_dock_edge = edge
                w._queue_dock_offset = offset
                w._queue_dock_offset_phys = None
        else:
            w._queue_dock_edge = DockEdge.NONE
            w._queue_dock_offset = 0
            w._queue_dock_offset_phys = None
        self.save_queue_window_state()

    def sync_docked_queue_window(self) -> None:
        w = self._w
        if not w._queue_window.isVisible():
            return
        if w._queue_dock_edge == DockEdge.NONE:
            return
        if not w.isVisible() or w.isMinimized() or w.isMaximized():
            return
        m_phys = _win32_get_window_rect(int(w.winId())) if sys.platform == "win32" else None
        q_phys = _win32_get_window_rect(int(w._queue_window.winId())) if sys.platform == "win32" else None
        if m_phys is not None and q_phys is not None:
            dpr = max(1.0, float(w.devicePixelRatioF()))
            offset_phys = (
                w._queue_dock_offset_phys
                if w._queue_dock_offset_phys is not None
                else round(w._queue_dock_offset * dpr)
            )
            target_phys = compute_docked_bounds(m_phys, q_phys.size(), w._queue_dock_edge, offset_phys)
            if not target_phys.isEmpty() and q_phys != target_phys:
                w._queue_window.move_physical_without_activate(target_phys)
            return
        target = compute_docked_bounds(
            QRect(w.frameGeometry()),
            w._queue_window.size(),
            w._queue_dock_edge,
            w._queue_dock_offset,
        )
        if not target.isEmpty() and w._queue_window.frameGeometry() != target:
            w._queue_window.move_without_activate(target)

    def surface_docked_queue_window(self) -> None:
        w = self._w
        if not w._queue_window.isVisible() or w._queue_dock_edge == DockEdge.NONE:
            return
        if not w.isVisible() or w.isMinimized():
            return
        try:
            w.rounded_shell.sync_z_order(w)
            w._queue_window.place_directly_behind(w.rounded_shell.bottom_hwnd(w))
        except Exception:
            pass

    def surface_main_behind_docked_queue_window(self) -> None:
        w = self._w
        if not w.isVisible() or w.isMinimized():
            return
        if not w._queue_window.isVisible() or w._queue_dock_edge == DockEdge.NONE:
            return
        if sys.platform != "win32":
            return
        try:
            w._queue_window.rounded_shell.sync_z_order(w._queue_window)
            anchor = w._queue_window.rounded_shell.bottom_hwnd(w._queue_window)
            hwnd = int(w.winId())
            if anchor and hwnd:
                _win32_set_window_pos(hwnd, anchor, 0, 0, 0, 0, 0x0010 | 0x0002 | 0x0001)
                w.rounded_shell.sync_z_order(w)
        except Exception:
            pass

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
        w._hero_card.layout().activate()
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
        top_m = w._top_pane.layout().contentsMargins() if w._top_pane.layout() is not None else None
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
        w._syncing_min_size = True
        try:
            ms = w.dynamic_minimum_size()
            if w.minimumSize() != ms:
                w.setMinimumSize(ms)
            return ms
        finally:
            w._syncing_min_size = False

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
        w = self._w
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
