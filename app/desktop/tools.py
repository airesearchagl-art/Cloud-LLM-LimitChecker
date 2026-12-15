"""The "ツール" menu: opening HybridGauge, and nothing else.

This is the one place where the shell starts another program, so it is kept
deliberately narrow:

- One fixed executable, named by `HYBRID_GAUGE_EXE`. It comes from the
  process environment or `.env` only: no page, API, or menu argument can
  influence what is started. Its arguments are fixed words and, at most, the
  four numbers of this app's own window rectangle (`launch_arguments`).
- HybridGauge needs administrator rights, the shell must not have them. The
  Windows `runas` verb puts the UAC prompt between the two, so elevation
  happens for that program, when the user asks for it, and not before.
- Two running copies would fight over the fans. Anything short of
  "certainly not running" therefore means "do not start".

HybridGauge opens either in a window of its own, or in place of this one: at
this window's position, while this window is hidden until HybridGauge has
exited. Exited, not closed: HybridGauge hands the fans back to automatic
control after its window is gone, which takes up to 15 seconds.

Fan control itself stays in HybridGauge; this module never talks to it.

As in `views`, the menu classes are passed in and every Windows call is
injectable, so the rules are tested without starting anything.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

from app.desktop import paths

MENU_TITLE = "ツール"
HYBRID_GAUGE_LABEL = "ハードウェア監視（HybridGauge）"
HYBRID_GAUGE_ENV_VAR = "HYBRID_GAUGE_EXE"

#: Names HybridGauge is known to run under: the binary its build produces and
#: its product name. Checked in addition to the configured file name, so a
#: renamed copy does not hide one that is already running.
HYBRID_GAUGE_PROCESS_NAMES = ("hybrid-gauge.exe", "HybridGauge.exe")

#: Win32 ERROR_CANCELLED: the user answered "No" to the UAC prompt.
_ERROR_CANCELLED = 1223

#: Asked before the UAC prompt. "はい" keeps the separate window HybridGauge
#: has always had.
SEPARATE_WINDOW_QUESTION = (
    "HybridGaugeを別ウィンドウで開きますか？\n\n"
    "はい：別のウィンドウで開きます。\n"
    "いいえ：このウィンドウの位置で開きます。HybridGaugeを閉じると、このウィンドウに戻ります。"
)

#: HybridGauge ignores a coordinate beyond this (Win32 positions are 16-bit at heart).
_COORD_LIMIT = 32_767

#: While this window is hidden: how often to look for HybridGauge, and how long
#: to wait for it to show up at all. `os.startfile` returns once the process
#: exists, so it is normally there on the first look.
WAIT_POLL_SECONDS = 0.5
WAIT_APPEAR_SECONDS = 10.0


class Notice(NamedTuple):
    """Something to tell the user. `is_problem` is False for plain information."""

    text: str
    is_problem: bool = True


class ToolConfigError(Exception):
    """`HYBRID_GAUGE_EXE` cannot be used. The message is shown to the user."""


class WindowRect(NamedTuple):
    """An outer window rectangle in physical pixels, as Win32 `GetWindowRect` measures it."""

    x: int
    y: int
    width: int
    height: int


def launch_arguments(*, in_place: bool, rect: WindowRect | None = None) -> str:
    """HybridGauge's command line. Built from fixed words and integers only.

    A rectangle HybridGauge would reject is left out rather than sent: it
    then opens the compact view at its default place, which still works.
    """
    if not in_place:
        return "--view=full"
    if rect is None or rect.width < 1 or rect.height < 1 or any(abs(value) > _COORD_LIMIT for value in rect):
        return "--view=compact"
    return "--view=compact --window-rect={},{},{},{}".format(*(int(value) for value in rect))


def outer_window_rect(window) -> WindowRect | None:  # pragma: no cover - real Win32 geometry
    """Where `window` is, in physical pixels; None if Windows cannot say.

    pywebview makes the process "system DPI aware", which scales what
    `GetWindowRect` reports for a window on a monitor with another scaling.
    For this one call the thread is made per-monitor aware, so the numbers
    are the real screen pixels HybridGauge positions itself by.
    """
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    # A private handle: argtypes set on the shared `ctypes.windll.user32`
    # would also apply to pywebview's own calls.
    user32 = ctypes.WinDLL("user32")
    user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]

    per_monitor_aware_v2 = ctypes.c_void_p(-4)
    previous = user32.SetThreadDpiAwarenessContext(per_monitor_aware_v2)
    try:
        rect = wintypes.RECT()
        if not user32.GetWindowRect(window.native.Handle.ToInt64(), ctypes.byref(rect)):
            return None
    finally:
        if previous:
            user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(previous))
    return WindowRect(rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)


def resolve_executable(value: str | None) -> Path:
    """The configured executable, or a `ToolConfigError` saying what is wrong.

    The messages never repeat the configured value: like the rest of the
    shell, dialogs name a variable but do not print its content.
    """
    configured = (value or "").strip()
    if not configured:
        raise ToolConfigError(f"{HYBRID_GAUGE_ENV_VAR} が設定されていません。")
    path = Path(configured)
    if not path.is_absolute():
        # A relative path would depend on the working directory, which is no
        # basis for choosing what gets administrator rights.
        raise ToolConfigError(f"{HYBRID_GAUGE_ENV_VAR} はドライブ名から始まる絶対パスで指定してください。")
    if path.suffix.lower() != ".exe":
        # The shell would happily open a script or shortcut through whatever
        # is associated with it; only a program itself is acceptable here.
        raise ToolConfigError(f"{HYBRID_GAUGE_ENV_VAR} には .exe ファイルを指定してください。")
    if not path.is_file():
        raise ToolConfigError(f"{HYBRID_GAUGE_ENV_VAR} に指定されたファイルが見つかりません。")
    return path


def setup_help(env: Mapping[str, str] | None = None) -> str:
    """How to configure the path. App-data is the `.env` that survives a rebuild."""
    dotenv = paths.app_data_dir(env) / paths.DOTENV_FILE_NAME
    return (
        "次のファイルに1行追加し、アプリを開き直してください。\n"
        f"{dotenv}\n\n"
        f"{HYBRID_GAUGE_ENV_VAR}=C:\\（フォルダ）\\hybrid-gauge.exe"
    )


def running_process_names() -> list[str]:  # pragma: no cover - real Win32 process list
    """File names of every running process, elevated ones included.

    Names only, because a non-elevated process cannot reliably read the full
    path of an elevated one. Raises OSError if the list is unavailable: an
    empty answer would read as "not running".
    """
    if sys.platform != "win32":
        raise OSError("process list is only available on Windows")
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    snapshot_processes = 0x2
    error_no_more_files = 18

    snapshot = kernel32.CreateToolhelp32Snapshot(snapshot_processes, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = ProcessEntry(dwSize=ctypes.sizeof(ProcessEntry))
        names: list[str] = []
        found = kernel32.Process32FirstW(snapshot, entry)
        while found:
            names.append(entry.szExeFile)
            found = kernel32.Process32NextW(snapshot, entry)
        if ctypes.get_last_error() != error_no_more_files:
            # Stopped early: an incomplete list must not pass as a full one.
            raise ctypes.WinError(ctypes.get_last_error())
        return names
    finally:
        kernel32.CloseHandle(snapshot)


def start_elevated(executable: Path, arguments: str) -> None:
    """Start `executable` through the UAC prompt.

    `runas` is explicit so the prompt does not depend on the program's own
    manifest. The call returns once the user has answered and, on "yes", the
    program has started; OSError covers both a refusal and a failure.
    `arguments` comes from `launch_arguments` and nowhere else.
    """
    os.startfile(  # type: ignore[attr-defined]
        str(executable), "runas", arguments=arguments, cwd=str(executable.parent)
    )


class HybridGaugeLauncher:
    """Opens HybridGauge once, or tells the user why it did not.

    Create it, pass `menu()` to `create_window`, then `attach()` the window,
    which is what HybridGauge can take the place of.
    """

    def __init__(
        self,
        *,
        notify: Callable[[Notice], None],
        ask_separate_window: Callable[[], bool],
        env: Mapping[str, str] | None = None,
        running_names: Callable[[], Iterable[str]] = running_process_names,
        start: Callable[[Path, str], None] = start_elevated,
        window_rect: Callable[[object], WindowRect | None] = outer_window_rect,
        clock: Callable[[], float] = time.monotonic,
        poll_seconds: float = WAIT_POLL_SECONDS,
        appear_seconds: float = WAIT_APPEAR_SECONDS,
    ) -> None:
        self._notify = notify
        self._ask_separate_window = ask_separate_window
        self._env = env
        self._running_names = running_names
        self._start = start
        self._window_rect = window_rect
        self._clock = clock
        self._poll_seconds = poll_seconds
        self._appear_seconds = appear_seconds
        self._busy = threading.Lock()
        self._window = None
        self._window_closed = threading.Event()

    def attach(self, window) -> None:
        self._window = window
        # Ends a wait early: a closed window must not keep this thread, and
        # with it the process, alive until HybridGauge happens to exit.
        window.events.closed += self._window_closed.set

    def menu(self, menu_module) -> list:
        """The native menu, built from pywebview's `menu` module."""
        return [menu_module.Menu(MENU_TITLE, [menu_module.MenuAction(HYBRID_GAUGE_LABEL, self.open)])]

    def open(self) -> None:
        # pywebview runs every click on its own thread. A second click while
        # the UAC prompt or a dialog is still up is dropped, not queued: the
        # program is not in the process list yet, so it would start twice.
        # The lock is also held while this window is hidden for HybridGauge.
        if not self._busy.acquire(blocking=False):
            return
        try:
            notice = self._try_open()
            if notice is not None:
                self._notify(notice)
        finally:
            self._busy.release()

    def _try_open(self) -> Notice | None:
        env = os.environ if self._env is None else self._env
        try:
            executable = resolve_executable(env.get(HYBRID_GAUGE_ENV_VAR))
        except ToolConfigError as error:
            return Notice(f"HybridGaugeを開けません。\n{error}\n\n{setup_help(env)}")

        try:
            running = {name.lower() for name in self._running_names()}
        except OSError as error:
            _log_os_error("the process list could not be read", error)
            return Notice(
                "HybridGaugeが起動中かどうかを確認できなかったため、起動しませんでした。\n"
                "2つ同時に動くとファン制御が競合します。"
            )
        gauge_names = {name.lower() for name in (executable.name, *HYBRID_GAUGE_PROCESS_NAMES)}
        if running & gauge_names:
            return Notice(
                "HybridGaugeはすでに起動しています。\n"
                "2つ同時に動くとファン制御が競合するため、新しく起動しませんでした。",
                is_problem=False,
            )

        window = self._window
        in_place = window is not None and not self._ask_separate_window()
        rect = self._read_window_rect(window) if in_place else None

        try:
            self._start(executable, launch_arguments(in_place=in_place, rect=rect))
        except OSError as error:
            _log_os_error("HybridGauge was not started", error)
            if getattr(error, "winerror", None) == _ERROR_CANCELLED:
                return None  # the user just said no; there is nothing to explain
            return Notice("HybridGaugeを起動できませんでした。")

        if in_place:
            # Only now: until HybridGauge has really started, this window stays.
            window.hide()
            try:
                self._wait_until_exited(gauge_names)
            finally:
                if not self._window_closed.is_set():
                    window.show()
        return None

    def _read_window_rect(self, window) -> WindowRect | None:
        try:
            return self._window_rect(window)
        except OSError as error:
            _log_os_error("the window position could not be read", error)
            return None

    def _wait_until_exited(self, gauge_names: set[str]) -> None:
        """Return once HybridGauge has come and gone, or when that cannot be told.

        Anything uncertain ends the wait: showing this window too early is
        harmless, leaving it hidden with nothing on screen is not.
        """
        appear_deadline = self._clock() + self._appear_seconds
        seen = False
        while not self._window_closed.is_set():
            try:
                present = bool({name.lower() for name in self._running_names()} & gauge_names)
            except OSError as error:
                _log_os_error("the process list could not be read while waiting", error)
                return
            if present:
                seen = True
            elif seen or self._clock() >= appear_deadline:
                return
            self._window_closed.wait(self._poll_seconds)


def _log_os_error(what: str, error: OSError) -> None:
    """Codes only: the OS message can contain the configured path."""
    print(f"{what} (winerror {getattr(error, 'winerror', None)}, errno {error.errno})", file=sys.stderr)
