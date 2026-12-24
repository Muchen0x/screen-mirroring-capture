"""Reusable tkinter widgets, layout helpers, tooltips, and lightweight popups."""

from __future__ import annotations

import logging
import sys
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import ttk

from .storage import LOG_DIR, _PROTOCOL_HELP

log = logging.getLogger(__name__)
_RESIZE_SETTLE_MS = 180

# ttk draws a dotted focus ring as soon as a button-like widget holds keyboard
# focus, and a plain mouse click is enough to hand it that focus.  These helpers
# keep the ring off mouse interaction without touching Tab navigation.
_BUTTON_CLASSES = frozenset({
    "TButton", "TCheckbutton", "TRadiobutton", "TMenubutton",
})


def _drop_focus(widget: tk.Misc) -> None:
    """Hand keyboard focus from *widget* back to its window."""
    try:
        if widget.focus_get() is widget:
            widget.winfo_toplevel().focus_set()
    except (tk.TclError, KeyError, AttributeError):
        pass


def _combo_popdown_open(combo: tk.Misc) -> bool:
    """Is *combo*'s dropdown list currently posted?

    Taking the keyboard focus away while it is would make the popdown's
    ``<FocusOut>`` handler cancel it (ttk/combobox.tcl), so callers must ask
    first.  The path is spelled out by hand on purpose: the ttk helper
    ``ttk::combobox::PopdownWindow`` creates the window as a side effect.
    """
    try:
        popdown = f"{combo}.popdown"
        if not int(combo.tk.call("winfo", "exists", popdown)):
            return False
        return bool(int(combo.tk.call("winfo", "ismapped", popdown)))
    except (tk.TclError, ValueError):
        return False


def _scroll_canvas_of(widget: tk.Misc) -> tk.Canvas | None:
    """Closest scrollable canvas above *widget*, if it lives in one.

    Dialogs use :class:`ScrollableFrame`; the main window passes its own
    canvas explicitly because it does not.
    """
    w = getattr(widget, "master", None)
    while w is not None:
        if isinstance(w, ScrollableFrame):
            return w._canvas
        w = getattr(w, "master", None)
    return None


def _bind_wheel_scroll(widget: tk.Misc, canvas: tk.Canvas) -> None:
    """Swallow the wheel on *widget* and scroll *canvas* instead."""

    def _wheel(event: tk.Event) -> str:
        try:
            up = getattr(event, "num", None) == 4 or getattr(event, "delta", 0) > 0
            canvas.yview_scroll(-1 if up else 1, "units")
        except tk.TclError:
            pass
        return "break"

    for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
        widget.bind(seq, _wheel, add="+")


def _tame_combobox(combo: ttk.Combobox, canvas: tk.Canvas | None = None) -> None:
    """Make *combo* mouse-proof: wheel scrolls the page, clicks leave no ring.

    ttk binds the wheel on the ``TCombobox`` class to ``SelectEntry``, which
    silently swaps the value; a widget-level binding that returns ``"break"``
    runs first and stops that.  The dotted focus ring comes from the theme
    painting the focus element after the popdown hands the keyboard focus back
    (``focus $cb``), which only ``<<ComboboxSelected>>`` cannot cover: opening
    and closing the list without picking anything fires no event at all.
    """

    target = canvas or _scroll_canvas_of(combo)
    if target is not None:
        _bind_wheel_scroll(combo, target)
    else:
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            combo.bind(seq, lambda _e: "break", add="+")

    def _release(_event: tk.Event | None = None) -> None:
        if not _combo_popdown_open(combo):
            _drop_focus(combo)

    combo.bind("<FocusIn>", _release, add="+")          # main path: list just closed
    combo.bind("<ButtonRelease-1>", _release, add="+")  # safety net after a click


def _bind_enter_commit(entry: tk.Misc, commit=None) -> None:
    """Make Enter commit the value of *entry* and release its keyboard focus."""

    def handler(event: tk.Event | None = None) -> str:
        try:
            if commit is not None:
                commit()
        except Exception:
            log.exception("回车提交失败: %r", entry)
        finally:
            _drop_focus(entry)
        return "break"

    entry.bind("<Return>", handler)
    entry.bind("<KP_Enter>", handler)


# ── Logging handler ──────────────────────────────────────────


class PersistentTextHandler(logging.Handler):
    """Logging handler that writes to both Text widget and log file."""

    def __init__(self, widget: tk.Text, root: tk.Tk):
        super().__init__()
        self._widget = widget
        self._root = root
        self._log_counter = 0
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.log_file = LOG_DIR / f"session_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.log"

    def emit(self, record: logging.LogRecord) -> None:
        msg = self.format(record)
        if "Using proactor:" in msg:
            return
        self._root._call_ui(self._append_ui, msg)
        self._append_file(msg)

    def _append_ui(self, msg: str) -> None:
        if len(msg) > 8192:
            msg = msg[:8192] + "\n...(日志过长已截断)"
        tag = "log_even" if self._log_counter % 2 == 0 else "log_odd"
        self._log_counter += 1
        self._widget.insert("end", msg + "\n\n", tag)
        self._widget.see("end")

    def reset_counter(self) -> None:
        self._log_counter = 0

    def rotate(self) -> Path:
        """Switch to a fresh session log file and return its path.

        Called after the current log is cleared: the handler re-opens the file
        on every write, so without rotating the next record would immediately
        re-create the file that was just deleted.
        """
        self._log_counter = 0
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        current = self.log_file
        candidate = LOG_DIR / f"session_{stamp}.log"
        index = 1
        # Must differ from the file just deleted even when cleared within the
        # same second.
        while candidate.exists() or candidate == current:
            candidate = LOG_DIR / f"session_{stamp}_{index}.log"
            index += 1
        self.log_file = candidate
        return candidate

    def _append_file(self, msg: str) -> None:
        try:
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(msg + "\n")
        except Exception:
            pass


# ── Wheel selector widget ────────────────────────────────────


class WheelSelector(tk.Canvas):
    """Canvas-based wheel/roller selector for numeric values."""

    ITEM_HEIGHT = 32
    VISIBLE_COUNT = 5
    WIDTH = 70
    FONT_SIZE = 14
    COLORS = {
        "bg": "#f0f0f0", "selected": "#4a90d9", "selected_fg": "#ffffff",
        "normal_fg": "#333333", "dim_fg": "#aaaaaa", "line": "#cccccc",
    }

    def __init__(self, parent: tk.Widget, min_val: int = 0, max_val: int = 59, **kwargs):
        height = self.ITEM_HEIGHT * self.VISIBLE_COUNT
        super().__init__(parent, width=self.WIDTH, height=height,
                         highlightthickness=0, bg=self.COLORS["bg"], **kwargs)
        self._min, self._max = min_val, max_val
        self._count = max_val - min_val + 1
        self._value, self._offset = min_val, 0.0
        self._editing, self._edit_entry = False, None
        self._drag_start_y, self._drag_start_offset = 0, 0
        self.bind("<MouseWheel>", self._on_mousewheel)
        self.bind("<Button-4>", self._on_mousewheel)
        self.bind("<Button-5>", self._on_mousewheel)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Double-Button-1>", self._on_double_click)
        self._draw()

    def get(self) -> int:
        return self._value

    def set(self, value: int) -> None:
        self._value = max(self._min, min(self._max, value))
        self._offset = 0.0
        self._draw()

    def _on_mousewheel(self, event: tk.Event) -> None:
        if self._editing:
            return
        if event.num == 4 or (hasattr(event, "delta") and event.delta > 0):
            self._change(-1)
        elif event.num == 5 or (hasattr(event, "delta") and event.delta < 0):
            self._change(1)
        return "break"

    def _on_press(self, event: tk.Event) -> None:
        if self._editing:
            self._on_edit_confirm()
            return
        self._drag_start_y = event.y
        self._drag_start_offset = self._offset

    def _on_drag(self, event: tk.Event) -> None:
        if self._editing:
            return
        self._offset = self._drag_start_offset + (event.y - self._drag_start_y) / self.ITEM_HEIGHT
        self._draw()

    def _on_release(self, event: tk.Event) -> None:
        if self._editing:
            return
        new_value = self._min + ((self._value - round(self._offset) - self._min) % self._count)
        self._value, self._offset = new_value, 0.0
        self._draw()
        self.event_generate("<<WheelChanged>>")

    def _change(self, delta: int) -> None:
        if self._editing:
            return
        self._value = self._min + ((self._value + delta - self._min) % self._count)
        self._offset = 0.0
        self._draw()
        self.event_generate("<<WheelChanged>>")

    def _on_double_click(self, event: tk.Event) -> None:
        if self._editing:
            self._on_edit_confirm()
            return
        mid = self.winfo_height() // 2
        if mid - self.ITEM_HEIGHT // 2 <= event.y <= mid + self.ITEM_HEIGHT // 2:
            self._show_edit_entry()

    def _show_edit_entry(self) -> None:
        self._editing = True
        mid = self.winfo_height() // 2
        self._edit_entry = tk.Entry(self, font=("Microsoft YaHei", self.FONT_SIZE, "bold"),
                                    justify="center", width=3, bg="white", relief="solid", bd=1)
        self._edit_entry.insert(0, f"{self._value:02d}")
        self._edit_entry.select_range(0, tk.END)
        self._edit_entry.place(x=self.WIDTH // 2, y=mid, anchor="center")
        self._edit_entry.focus_set()
        self._edit_entry.bind("<Return>", self._on_edit_confirm)
        self._edit_entry.bind("<Escape>", self._on_edit_cancel)
        self._edit_entry.bind("<FocusOut>", self._on_edit_confirm)

    def _on_edit_confirm(self, event=None) -> None:
        if not self._editing or not self._edit_entry:
            return
        self._editing = False
        try:
            text = self._edit_entry.get().strip()
            if text:
                self._value = max(self._min, min(self._max, int(text)))
        except (ValueError, tk.TclError):
            pass
        self._hide_edit_entry()
        self.event_generate("<<WheelChanged>>")

    def _on_edit_cancel(self, event=None) -> None:
        if not self._editing:
            return
        self._editing = False
        self._hide_edit_entry()

    def _hide_edit_entry(self) -> None:
        if self._edit_entry:
            try:
                self._edit_entry.destroy()
            except tk.TclError:
                pass
            self._edit_entry = None
        self._editing = False
        self._offset = 0.0
        self._draw()

    def _draw(self) -> None:
        self.delete("all")
        w, h, mid = self.WIDTH, self.ITEM_HEIGHT * self.VISIBLE_COUNT, self.ITEM_HEIGHT * self.VISIBLE_COUNT // 2
        sel_y1, sel_y2 = mid - self.ITEM_HEIGHT // 2, mid + self.ITEM_HEIGHT // 2
        self.create_rectangle(0, sel_y1, w, sel_y2, fill=self.COLORS["selected"], outline="")
        self.create_line(0, sel_y1, w, sel_y1, fill=self.COLORS["line"])
        self.create_line(0, sel_y2, w, sel_y2, fill=self.COLORS["line"])
        half_visible = self.VISIBLE_COUNT // 2
        buffer = max(self.VISIBLE_COUNT, abs(int(self._offset)) + 2)
        for i in range(-half_visible - buffer, half_visible + buffer + 1):
            item_value = self._min + ((self._value + i - self._min) % self._count)
            y = mid + (i + self._offset) * self.ITEM_HEIGHT
            if y < -self.ITEM_HEIGHT * 2 or y > h + self.ITEM_HEIGHT * 2:
                continue
            if sel_y1 < y < sel_y2:
                color, font = self.COLORS["selected_fg"], ("Microsoft YaHei", self.FONT_SIZE, "bold")
            else:
                dist = abs(y - mid) / (half_visible * self.ITEM_HEIGHT)
                color = self.COLORS["normal_fg"] if dist < 0.5 else self.COLORS["dim_fg"]
                font = ("Microsoft YaHei", self.FONT_SIZE)
            self.create_text(w // 2, y, text=f"{item_value:02d}", fill=color, font=font, anchor="center")


# ── Scrollable frame widget ─────────────────────────────────


class ScrollableFrame(ttk.Frame):
    """Scrollable frame container with mouse wheel support."""

    def __init__(self, parent: tk.Widget, **kwargs):
        super().__init__(parent, **kwargs)
        self._canvas = tk.Canvas(self, highlightthickness=0, bg="#f0f0f0")
        self._scrollbar = ttk.Scrollbar(self, orient="vertical", command=self._canvas.yview)
        self._inner = ttk.Frame(self._canvas)
        self._inner.bind("<Configure>", lambda e: self._canvas.configure(scrollregion=self._canvas.bbox("all")))
        self._canvas_window = self._canvas.create_window((0, 0), window=self._inner, anchor="nw")
        # Same debounce as the main window: re-flowing the inner frame for every
        # <Configure> of a dialog drag is more work than one frame allows.
        self._width = 0
        self._width_sync = _DebouncedCall(self, _RESIZE_SETTLE_MS, self._apply_width)
        self._canvas.bind("<Configure>", self._on_canvas_configure)
        self._canvas.configure(yscrollcommand=self._scrollbar.set)
        self._scrollbar.pack(side="right", fill="y")
        self._canvas.pack(side="left", fill="both", expand=True)
        # Bind wheel events on the owning toplevel rather than bind_all: the
        # toplevel-level binding dies together with the window, while bind_all
        # left three global bindings behind for every dialog ever opened.
        self._toplevel = self.winfo_toplevel()
        self._wheel_bindings: list[tuple[str, str]] = []
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            funcid = self._toplevel.bind(seq, self._on_mousewheel, add="+")
            if funcid:
                self._wheel_bindings.append((seq, funcid))
        self.bind("<Destroy>", self._on_destroy, add="+")

    def _on_destroy(self, event: tk.Event) -> None:
        if event.widget is not self:
            return
        self._width_sync.cancel()
        for seq, funcid in self._wheel_bindings:
            try:
                self._toplevel.unbind(seq, funcid)
            except tk.TclError:
                pass
        self._wheel_bindings.clear()

    def _on_canvas_configure(self, event: tk.Event) -> None:
        if self._width <= 0:
            self._apply_width(event.width)   # first paint: no delay
        else:
            self._width_sync(event.width)

    def _apply_width(self, width: int) -> None:
        """Match the inner frame to the canvas width (debounced)."""
        if width <= 1 or width == self._width:
            return
        self._width = width
        try:
            self._canvas.itemconfig(self._canvas_window, width=width)
        except tk.TclError:
            pass

    def _on_mousewheel(self, event: tk.Event) -> None:
        try:
            if not self._canvas.winfo_exists():
                return
            x, y = self._canvas.winfo_pointerxy()
            cx, cy = self._canvas.winfo_rootx(), self._canvas.winfo_rooty()
            cw, ch = self._canvas.winfo_width(), self._canvas.winfo_height()
        except tk.TclError:
            return
        if not (cx <= x < cx + cw and cy <= y < cy + ch):
            return
        if event.num == 4 or (hasattr(event, "delta") and event.delta > 0):
            self._canvas.yview_scroll(-1, "units")
        elif event.num == 5 or (hasattr(event, "delta") and event.delta < 0):
            self._canvas.yview_scroll(1, "units")
        return "break"

    @property
    def inner(self) -> ttk.Frame:
        return self._inner


class _DebouncedCall:
    """Run *fn* once, *delay* ms after the calls stop, with the latest args.

    A window edge drag delivers ~60 ``<Configure>`` events per second, and
    re-flowing the whole panel for each of them costs 100-200 ms here, far
    more than the gap between two events: the queue never catches up and the
    window lags behind the cursor.  While the drag continues the timer is
    pushed back, so the content keeps its previous width (cheap paint only)
    and is re-flowed exactly once, when the drag settles.
    """

    def __init__(self, widget: tk.Misc, delay: int, fn) -> None:
        self._widget = widget
        self._delay = delay
        self._fn = fn
        self._job: str | None = None
        self._args: tuple = ()

    def __call__(self, *args) -> None:
        self._args = args
        if self._job is not None:
            try:
                self._widget.after_cancel(self._job)
            except tk.TclError:
                pass
        self._job = self._widget.after(self._delay, self._run)

    def _run(self) -> None:
        self._job = None
        try:
            self._fn(*self._args)
        except tk.TclError:
            pass

    def cancel(self) -> None:
        if self._job is not None:
            try:
                self._widget.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None


class FlowFrame(ttk.Frame):
    """Left-to-right container that wraps its children onto extra rows.

    Children are created once by the caller and handed to :meth:`add`; the
    frame repositions them with ``place`` when the available width crosses a
    row boundary.  Nothing is destroyed or recreated, which matters because
    the previous implementation rebuilt every player button on each
    ``<Configure>`` and made dragging the window edge stutter.

    ``place`` is used instead of ``grid`` on purpose: grid column widths are
    shared across rows, so a wrapped row would be pushed right by the wider
    cells of the row above and overflow the frame.
    """

    def __init__(self, parent: tk.Widget, **kwargs) -> None:
        super().__init__(parent, **kwargs)
        # Children are placed, not packed, so the frame's height is set by
        # relayout() and never propagated from its slaves.
        self._items: list[tuple[tk.Widget, int, int]] = []
        self._signature: tuple[tuple[int, ...], ...] | None = None
        self.bind("<Configure>", lambda e: self.relayout(), add="+")

    def add(self, widget: tk.Widget, padx: tuple[int, int] = (0, 0)) -> tk.Widget:
        """Register *widget* (created with this frame as master) for flow."""
        self._items.append((widget, padx[0], padx[1]))
        self._signature = None
        return widget

    def clear(self) -> None:
        """Destroy every registered child so the flow can be rebuilt."""
        for widget, _, _ in self._items:
            try:
                if widget.winfo_exists():
                    widget.destroy()
            except tk.TclError:
                pass
        self._items.clear()
        self._signature = None

    def relayout(self, force: bool = False) -> None:
        if force:
            self._signature = None
        if not self._items:
            return
        available = self.winfo_width()
        if available <= 1:
            return

        rows: list[list[int]] = []
        current: list[int] = []
        used = 0
        for idx, (widget, left, right) in enumerate(self._items):
            try:
                width = widget.winfo_reqwidth() + left + right
            except tk.TclError:
                continue
            if current and used + width > available:
                rows.append(current)
                current = []
                used = 0
            current.append(idx)
            used += width
        if current:
            rows.append(current)

        signature = tuple(tuple(r) for r in rows)
        if signature == self._signature and not force:
            return

        y = 0
        for row in rows:
            row_height = 1
            for idx in row:
                try:
                    row_height = max(row_height, self._items[idx][0].winfo_reqheight())
                except tk.TclError:
                    pass
            x = 0
            for idx in row:
                widget, left, right = self._items[idx]
                try:
                    widget.place(x=x + left, y=y)
                    x += widget.winfo_reqwidth() + left + right
                except tk.TclError:
                    pass
            y += row_height
        try:
            self.configure(height=max(y, 1))
        except tk.TclError:
            pass
        self._signature = signature


def _app_icon_path() -> Path | None:
    """``assets/icon.ico``, or ``None`` when it is missing."""
    try:
        if getattr(sys, "frozen", False):
            base = Path(sys._MEIPASS) / "assets"
        else:
            base = Path(__file__).resolve().parent.parent / "assets"
        icon = base / "icon.ico"
        return icon if icon.exists() else None
    except Exception:
        return None


def _apply_window_icon(window: tk.Tk | tk.Toplevel) -> None:
    """Put the app icon on *window*.

    Tk does not inherit ``iconbitmap`` between windows -- ``-default`` is a
    no-op on Windows -- so every Toplevel has to set it itself, otherwise it
    keeps the stock feather icon in its title bar and taskbar entry.

    On Windows, Tk's own ``iconbitmap`` only loads the 16 px small icon, which
    Windows then stretches up to taskbar size (24-48 px) and looks blurry.
    :func:`_set_win_icons` additionally feeds the 32/64 px entries through
    ``WM_SETICON`` so both the title bar and the taskbar stay sharp.
    """
    icon = _app_icon_path()
    if icon is None:
        return
    try:
        window.iconbitmap(str(icon))
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            _set_win_icons(window, icon)
        except Exception:
            pass


#: ``WM_SETICON`` wParam values.
_ICON_SMALL, _ICON_BIG = 0, 1
_IMAGE_ICON, _LR_LOADFROMFILE = 1, 0x10


def _load_icon_handle(path: Path, size: int) -> int:
    """``LoadImageW`` -- pick the *size* px entry out of the .ico file."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    # Without an explicit restype ctypes returns a 32-bit int and silently
    # truncates the 64-bit HICON / HWND handles.
    user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR,
                                  wintypes.UINT, ctypes.c_int, ctypes.c_int,
                                  wintypes.UINT]
    user32.LoadImageW.restype = wintypes.HANDLE
    return int(user32.LoadImageW(None, str(path), _IMAGE_ICON, size, size,
                                 _LR_LOADFROMFILE) or 0)


def _set_win_icons(window: tk.Tk | tk.Toplevel, icon: Path) -> None:
    """Send the 32 px (title bar) and 64 px (taskbar) icons to the window.

    The window's real top-level HWND is the parent of the Tk widget HWND, so
    ``WM_SETICON`` must go to ``GetParent``. LoadImageW picks the closest
    entry from the multi-size .ico, and the 32/64 px entries are downscaled
    by Windows instead of a 16 px icon being upscaled, which keeps them crisp
    under 125%/150% display scaling.

    The HICON is intentionally not destroyed: the window keeps using it, and
    these windows live as long as the process.
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetParent.restype = wintypes.HWND
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                    wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = wintypes.LPARAM

    hwnd_child = int(window.winfo_id())
    hwnd = int(user32.GetParent(hwnd_child) or hwnd_child)
    for wparam, size in ((_ICON_SMALL, 32), (_ICON_BIG, 64)):
        hicon = _load_icon_handle(icon, size)
        if hicon:
            user32.SendMessageW(hwnd, 0x0080, wparam, hicon)  # WM_SETICON


def _new_toplevel(master: tk.Misc, **kwargs) -> tk.Toplevel:
    """``tk.Toplevel`` that already carries the app icon."""
    window = tk.Toplevel(master, **kwargs)
    _apply_window_icon(window)
    return window


def _new_popup(master: tk.Misc) -> tk.Toplevel:
    """Borderless, *hidden* Toplevel for tooltips and toasts.

    Order matters on Windows: ``iconbitmap``/``winfo_id`` force the HWND to
    exist, and Tk then maps the window at its default 200x200 size -- a blank
    box that flashes on screen until the content is laid out.  So the window is
    withdrawn first and gets no icon at all (a borderless window has no title
    bar to draw one in).  Callers must size it and call ``deiconify``.
    """
    window = tk.Toplevel(master)
    window.withdraw()
    window.wm_overrideredirect(True)
    # A popup must not shadow the main window title: the single-instance guard
    # locates the running window by title when the activation event is missing.
    window.title("")
    return window


class _DialogToplevel(tk.Toplevel):
    """Base class for the app's dialogs, so none of them keeps the feather icon.

    A subclass never goes through :func:`_new_toplevel`, which is why the icon
    has to be applied here as well.
    """

    def __init__(self, master: tk.Misc | None = None, **kwargs):
        super().__init__(master, **kwargs)
        _apply_window_icon(self)


def _show_toast(parent: tk.Widget, message: str, duration: int = 2000) -> None:
    toast = _new_popup(parent)
    toast.transient(parent)
    lbl = ttk.Label(toast, text=message, padding=(16, 8), background="#333333",
                    foreground="white", font=("Microsoft YaHei", 9))
    lbl.pack()
    toast.update_idletasks()
    pw = parent.winfo_width()
    ph = parent.winfo_height()
    px = parent.winfo_rootx()
    py = parent.winfo_rooty()
    tw = toast.winfo_reqwidth()
    th = toast.winfo_reqheight()
    # Size and position in one shot: a position-only geometry would let Windows
    # paint the default 200x200 blank window before the label is laid out.
    toast.wm_geometry(f"{tw}x{th}+{max(0, px + pw - tw - 20)}+{max(0, py + ph - th - 40)}")
    toast.deiconify()
    toast.after(duration, toast.destroy)


def _show_warning(parent: tk.Widget, title: str, message: str) -> None:
    """Show warning dialog centered on parent."""
    dialog = _new_toplevel(parent)
    dialog.title(title)
    dialog.resizable(True, True)
    dialog.minsize(200, 100)
    dialog.grab_set()

    msg_frame = ttk.Frame(dialog, padding=20)
    msg_frame.pack(fill="both", expand=True)
    text = tk.Text(msg_frame, font=("Microsoft YaHei", 10), wrap="char",
                   width=50, height=4, relief="flat", bd=0, highlightthickness=0)
    text.insert("1.0", message)
    text.configure(state="disabled")
    text.pack(fill="y", expand=True)

    btn_frame = ttk.Frame(dialog, padding=(0, 10, 0, 15))
    btn_frame.pack(fill="x")
    ttk.Button(btn_frame, text="确定", command=dialog.destroy, width=8).pack(side="right", padx=20)

    dialog.update_idletasks()
    dialog_w = max(200, min(dialog.winfo_reqwidth(), 500))
    dialog_h = dialog.winfo_reqheight()
    x = parent.winfo_rootx() + (parent.winfo_width() - dialog_w) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - dialog_h) // 2
    dialog.geometry(f"{dialog_w}x{dialog_h}+{x}+{y}")

    dialog.wait_window()


def _show_error(parent: tk.Widget, title: str, message: str) -> None:
    _show_warning(parent, title, message)


def _ask_yes_no(parent: tk.Widget, title: str, message: str) -> bool:
    """Show yes/no confirmation dialog centered on parent. Returns True if Yes."""
    dialog = _new_toplevel(parent)
    dialog.title(title)
    dialog.resizable(True, True)
    dialog.minsize(200, 100)
    dialog.grab_set()

    msg_frame = ttk.Frame(dialog, padding=20)
    msg_frame.pack(fill="both", expand=True)
    text = tk.Text(msg_frame, font=("Microsoft YaHei", 10), wrap="char",
                   width=50, height=4, relief="flat", bd=0, highlightthickness=0)
    text.insert("1.0", message)
    text.configure(state="disabled")
    text.pack(fill="y", expand=True)

    btn_frame = ttk.Frame(dialog, padding=(0, 10, 0, 15))
    btn_frame.pack(fill="x")

    result = [False]

    def on_yes():
        result[0] = True
        dialog.destroy()

    def on_no():
        dialog.destroy()

    ttk.Button(btn_frame, text="是", command=on_yes, width=8).pack(side="right", padx=(0, 20))
    ttk.Button(btn_frame, text="否", command=on_no, width=8).pack(side="right", padx=(0, 10))

    dialog.update_idletasks()
    dialog_w = dialog.winfo_width()
    dialog_h = dialog.winfo_height()
    x = parent.winfo_rootx() + (parent.winfo_width() - dialog_w) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - dialog_h) // 2
    dialog.geometry(f"+{x}+{y}")

    dialog.wait_window()
    return result[0]


def _show_protocol_help(parent: tk.Widget) -> None:
    dialog = _new_toplevel(parent)
    dialog.title("协议说明")
    dialog.configure(bg="#e0e0e0")
    dialog.resizable(True, True)

    text = tk.Text(dialog, wrap="char", bg="#e0e0e0", fg="#000000",
                   font=("Microsoft YaHei", 10), relief="flat",
                   borderwidth=0, padx=4, pady=4)
    text.insert("1.0", _PROTOCOL_HELP)
    text.configure(state="disabled")
    text.pack(fill="both", expand=True)

    dialog.bind("<Escape>", lambda e: dialog.destroy())

    dialog.update_idletasks()
    w = max(280, min(dialog.winfo_reqwidth(), 380))
    h = max(110, min(dialog.winfo_reqheight(), 200))
    x = parent.winfo_rootx() + (parent.winfo_width() - w) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - h) // 2
    dialog.geometry(f"{w}x{h}+{x}+{y}")

    dialog.transient(parent)
    dialog.grab_set()
    dialog.focus_set()
    dialog.wait_window()


class ToolTip:
    """Hover tooltip for a widget, showing text returned by text_getter.

    The popup is created on first use (hidden) and then only shown/hidden, and
    it is laid out and sized *before* being shown -- creating a fresh Toplevel
    per hover made Windows paint a blank 200x200 box for a frame at the default
    position before the text appeared.
    """

    def __init__(self, widget: tk.Widget, text_getter: Callable[[], str]) -> None:
        self._master = widget
        self._text_getter = text_getter
        self._tw: tk.Toplevel | None = None
        self._lbl: tk.Message | None = None
        self._text = ""
        self._size = (0, 0)
        widget.bind("<Enter>", self._on_enter, add="+")
        widget.bind("<Leave>", self._on_leave, add="+")
        widget.bind("<Motion>", self._on_motion, add="+")

    def _ensure_window(self) -> bool:
        if self._tw is not None:
            try:
                if self._tw.winfo_exists():
                    return True
            except tk.TclError:
                pass
            self._tw = self._lbl = None
        try:
            self._tw = _new_popup(self._master)
            self._lbl = tk.Message(
                self._tw, text="", bg="#ffffff", fg="#333",
                font=("Microsoft YaHei", 9), padx=6, pady=2,
                relief="solid", borderwidth=1, width=400,
                aspect=800,
            )
            self._lbl.pack()
            self._text = ""
            self._size = (0, 0)
            return True
        except tk.TclError:
            self._tw = self._lbl = None
            return False

    def _place(self, event: tk.Event) -> None:
        width, height = self._size
        x = event.x_root + 12
        y = event.y_root + 8
        try:
            max_x = self._tw.winfo_screenwidth() - width - 4
            max_y = self._tw.winfo_screenheight() - height - 4
        except (tk.TclError, AttributeError):
            return
        x = max(0, min(x, max_x))
        y = max(0, min(y, max_y))
        self._tw.wm_geometry(f"{width}x{height}+{x}+{y}")

    def _on_enter(self, event: tk.Event) -> None:
        text = self._text_getter()
        if not text:
            self.hide()
            return
        if not self._ensure_window():
            return
        if text != self._text:
            self._lbl.configure(text=text)
            self._text = text
            self._tw.update_idletasks()
            self._size = (max(self._lbl.winfo_reqwidth(), 1),
                          max(self._lbl.winfo_reqheight(), 1))
        self._place(event)
        self._tw.deiconify()

    def _on_leave(self, event: tk.Event) -> None:
        self.hide()

    def _on_motion(self, event: tk.Event) -> None:
        if self._tw is None or not self._size[0]:
            return
        try:
            if not self._tw.winfo_viewable():
                return
        except tk.TclError:
            self._tw = self._lbl = None
            return
        self._place(event)

    def hide(self) -> None:
        if self._tw is None:
            return
        try:
            self._tw.withdraw()
        except tk.TclError:
            self._tw = self._lbl = None


class TreeviewToolTip:
    """Hover tooltip showing the full text of the treeview cell under cursor.

    The popup window is created once and then only shown/hidden, because
    destroying and re-creating a Toplevel on every <Motion> event made the
    table drop frames while the pointer moved across it.
    """

    def __init__(self, treeview: ttk.Treeview) -> None:
        self._tv = treeview
        self._tw: tk.Toplevel | None = None
        self._lbl: tk.Message | None = None
        self._text = ""
        self._size = (0, 0)
        treeview.bind("<Motion>", self._on_motion, add="+")
        treeview.bind("<Leave>", self._on_leave, add="+")

    def _on_motion(self, event: tk.Event) -> None:
        row = self._tv.identify_row(event.y)
        col = self._tv.identify_column(event.x)
        region = self._tv.identify_region(event.x, event.y)
        if region != "cell" or not row or not col:
            self.hide()
            return
        values = self._tv.item(row, "values")
        try:
            col_idx = int(col[1:]) - 1
        except ValueError:
            self.hide()
            return
        if 0 <= col_idx < len(values) and values[col_idx]:
            self._show(event, str(values[col_idx]))
        else:
            self.hide()

    def _on_leave(self, event: tk.Event) -> None:
        self.hide()

    def _ensure_window(self) -> bool:
        """Create the popup lazily; returns True if it is usable."""
        if self._tw is not None:
            try:
                if self._tw.winfo_exists():
                    return True
            except tk.TclError:
                pass
            self._tw = None
            self._lbl = None
        try:
            self._tw = _new_popup(self._tv)
            self._lbl = tk.Message(
                self._tw, text="", bg="#ffffff", fg="#333",
                font=("Microsoft YaHei", 9), padx=6, pady=2,
                relief="solid", borderwidth=1, width=400,
                aspect=800,
            )
            self._lbl.pack()
            self._text = ""
            self._size = (0, 0)
            return True
        except tk.TclError:
            self._tw = None
            self._lbl = None
            return False

    def _show(self, event: tk.Event, text: str) -> None:
        if not self._ensure_window():
            return
        if text != self._text:
            self._lbl.configure(text=text)
            self._text = text
            # Lay out before showing, otherwise the popup is mapped at the
            # previous (or default) size and visibly resizes on screen.
            self._tw.update_idletasks()
            self._size = (max(self._lbl.winfo_reqwidth(), 1),
                          max(self._lbl.winfo_reqheight(), 1))
        width, height = self._size
        x = event.x_root + 12
        y = event.y_root + 8
        max_x = self._tw.winfo_screenwidth() - width - 4
        max_y = self._tw.winfo_screenheight() - height - 4
        self._tw.wm_geometry(f"{width}x{height}+{max(0, min(x, max_x))}+{max(0, min(y, max_y))}")
        self._tw.deiconify()

    def hide(self) -> None:
        if self._tw is None:
            return
        try:
            self._tw.withdraw()
        except tk.TclError:
            self._tw = None
            self._lbl = None

