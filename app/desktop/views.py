"""Switching the one native window between the dashboard and the compact view.

The entry point is a native window menu rather than a button in the page:

- The same `static/` files are served to the browser, where this switch has
  no meaning. Keeping it in the shell leaves the browser version untouched.
- A page button would need a JS API bridge, which the shell deliberately
  does not have.
- The menu stays on screen whatever page is loaded, so the way back from the
  compact view is the same control that led there.

Both URLs are derived from the already verified loopback dashboard URL, and
nothing read from the page ever becomes a navigation target.

Nothing here imports pywebview: the menu classes and the window are passed
in, so the switching rules run in CI with no GUI installed.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from enum import Enum
from functools import partial
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit

MENU_TITLE = "表示"

#: One column of cards, tall enough for the usual set without scrolling far.
COMPACT_WIDTH = 480
COMPACT_HEIGHT = 820


class DesktopView(Enum):
    DASHBOARD = "dashboard"
    COMPACT = "compact"


VIEW_LABELS = {
    DesktopView.DASHBOARD: "管理画面",
    DesktopView.COMPACT: "コンパクト表示",
}
VIEW_PATHS = {
    DesktopView.DASHBOARD: "/",
    DesktopView.COMPACT: "/compact",
}


class Placement(NamedTuple):
    """How a view's window was left. Sizes are logical pixels, as pywebview uses."""

    width: int
    height: int
    maximized: bool = False


class Rect(NamedTuple):
    left: int
    top: int
    right: int
    bottom: int


def fit_rect(window: Rect, work_area: Rect) -> Rect:
    """Move, and only if necessary shrink, `window` so it lies inside `work_area`."""
    width = min(window.right - window.left, work_area.right - work_area.left)
    height = min(window.bottom - window.top, work_area.bottom - work_area.top)
    left = min(max(window.left, work_area.left), work_area.right - width)
    top = min(max(window.top, work_area.top), work_area.bottom - height)
    return Rect(left, top, left + width, top + height)


def resize_on_monitor(window, width: int, height: int) -> None:  # pragma: no cover - real Win32 geometry
    """Resize to a logical size without letting the window leave its monitor.

    The compact view invites being parked at a screen edge; growing back to
    the dashboard from there with `window.resize` would push most of the
    window off screen, or onto the neighbouring monitor. So the monitor is
    the one the window is on *before* it grows, and size and position are
    applied in a single step: a resize followed by a correction would pass
    through the neighbour and pick up its scaling on the way.
    """
    if sys.platform != "win32":
        window.resize(width, height)
        return
    import ctypes
    from ctypes import wintypes

    class MonitorInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    # A private handle: argtypes set on the shared `ctypes.windll.user32`
    # would also apply to pywebview's own calls.
    user32 = ctypes.WinDLL("user32")
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MonitorInfo)]
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetDpiForWindow.argtypes = [wintypes.HWND]
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, *([ctypes.c_int] * 4), wintypes.UINT]

    monitor_default_to_nearest = 2
    swp_nozorder_noactivate = 0x0004 | 0x0010

    hwnd = window.native.Handle.ToInt64()
    current = wintypes.RECT()
    info = MonitorInfo(cbSize=ctypes.sizeof(MonitorInfo))
    monitor = user32.MonitorFromWindow(hwnd, monitor_default_to_nearest)
    if not user32.GetWindowRect(hwnd, current) or not user32.GetMonitorInfoW(monitor, info):
        window.resize(width, height)
        return
    scale = user32.GetDpiForWindow(hwnd) / 96
    wanted = Rect(
        current.left, current.top, current.left + int(width * scale), current.top + int(height * scale)
    )
    target = fit_rect(wanted, Rect(info.rcWork.left, info.rcWork.top, info.rcWork.right, info.rcWork.bottom))
    user32.SetWindowPos(
        hwnd,
        None,
        target.left,
        target.top,
        target.right - target.left,
        target.bottom - target.top,
        swp_nozorder_noactivate,
    )


class ViewSwitcher:
    """Owns which view the window shows and how large it is for each.

    Create it, pass `menu()` to `create_window`, then `attach()` the window:
    the menu has to exist before the window its actions operate on.
    """

    def __init__(
        self, dashboard_url: str, *, resize: Callable[[object, int, int], None] = resize_on_monitor
    ) -> None:
        self._urls = {view: urljoin(dashboard_url, path) for view, path in VIEW_PATHS.items()}
        self._resize = resize
        self._window = None
        self._current = DesktopView.DASHBOARD
        self._maximized = False
        # The dashboard needs no default: it is the first view, so its real
        # size is always recorded before it can be returned to.
        self._placements = {DesktopView.COMPACT: Placement(COMPACT_WIDTH, COMPACT_HEIGHT)}
        # pywebview runs every menu click on its own thread.
        self._lock = threading.Lock()

    def menu(self, menu_module) -> list:
        """The native menu, built from pywebview's `menu` module."""
        actions = [
            menu_module.MenuAction(label, partial(self.show, view)) for view, label in VIEW_LABELS.items()
        ]
        return [menu_module.Menu(MENU_TITLE, actions)]

    def attach(self, window) -> None:
        self._window = window
        window.events.maximized += self._on_maximized
        window.events.restored += self._on_restored

    def show(self, view: DesktopView) -> None:
        with self._lock:
            if self._window is None:
                return
            if view is self._current and self._is_loaded(view):
                # Reloading would throw away whatever is typed into a form.
                return
            self._window.load_url(self._urls[view])
            leaving, self._current = self._current, view
            if view is not leaving:
                self._placements[leaving] = self._leave_placement()
                self._apply_placement(self._placements[view])

    def _is_loaded(self, view: DesktopView) -> bool:
        """False once the page itself navigated away, e.g. to the raw JSON export.

        In that case choosing the current view again is the way back. Only
        the path is compared: the dashboard keeps its open tab in the hash.
        """
        current = str(self._window.get_current_url() or "")
        return urlsplit(current).path == VIEW_PATHS[view]

    def _leave_placement(self) -> Placement:
        maximized = self._maximized
        if maximized:
            # Resizing a maximized window leaves it in a half state, and its
            # reported size is the screen's rather than the one to return to.
            self._window.restore()
        return Placement(self._window.width, self._window.height, maximized)

    def _apply_placement(self, placement: Placement) -> None:
        self._resize(self._window, placement.width, placement.height)
        if placement.maximized:
            self._window.maximize()

    def _on_maximized(self) -> None:
        self._maximized = True

    def _on_restored(self) -> None:
        self._maximized = False
