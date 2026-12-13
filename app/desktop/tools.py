"""The "ツール" menu: opening HybridGauge, and nothing else.

This is the one place where the shell starts another program, so it is kept
deliberately narrow:

- One fixed executable, named by `HYBRID_GAUGE_EXE`. It comes from the
  process environment or `.env` only: no page, API, or menu argument can
  influence what is started, and it is started without arguments.
- HybridGauge needs administrator rights, the shell must not have them. The
  Windows `runas` verb puts the UAC prompt between the two, so elevation
  happens for that program, when the user asks for it, and not before.
- Two running copies would fight over the fans, and HybridGauge has no
  single-instance guard of its own. Anything short of "certainly not
  running" therefore means "do not start".

Fan control itself stays in HybridGauge; this module never talks to it.

As in `views`, the menu classes are passed in and every Windows call is
injectable, so the rules are tested without starting anything.
"""

from __future__ import annotations

import os
import sys
import threading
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


class Notice(NamedTuple):
    """Something to tell the user. `is_problem` is False for plain information."""

    text: str
    is_problem: bool = True


class ToolConfigError(Exception):
    """`HYBRID_GAUGE_EXE` cannot be used. The message is shown to the user."""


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


def start_elevated(executable: Path) -> None:
    """Start `executable` through the UAC prompt, without arguments.

    `runas` is explicit so the prompt does not depend on the program's own
    manifest. The call returns once the user has answered and, on "yes", the
    program has started; OSError covers both a refusal and a failure.
    """
    os.startfile(str(executable), "runas", cwd=str(executable.parent))  # type: ignore[attr-defined]


class HybridGaugeLauncher:
    """Opens HybridGauge once, or tells the user why it did not."""

    def __init__(
        self,
        *,
        notify: Callable[[Notice], None],
        env: Mapping[str, str] | None = None,
        running_names: Callable[[], Iterable[str]] = running_process_names,
        start: Callable[[Path], None] = start_elevated,
    ) -> None:
        self._notify = notify
        self._env = env
        self._running_names = running_names
        self._start = start
        self._busy = threading.Lock()

    def menu(self, menu_module) -> list:
        """The native menu, built from pywebview's `menu` module."""
        return [menu_module.Menu(MENU_TITLE, [menu_module.MenuAction(HYBRID_GAUGE_LABEL, self.open)])]

    def open(self) -> None:
        # pywebview runs every click on its own thread. A second click while
        # the UAC prompt or a dialog is still up is dropped, not queued: the
        # program is not in the process list yet, so it would start twice.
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
        if running & {name.lower() for name in (executable.name, *HYBRID_GAUGE_PROCESS_NAMES)}:
            return Notice(
                "HybridGaugeはすでに起動しています。\n"
                "2つ同時に動くとファン制御が競合するため、新しく起動しませんでした。",
                is_problem=False,
            )

        try:
            self._start(executable)
        except OSError as error:
            _log_os_error("HybridGauge was not started", error)
            if getattr(error, "winerror", None) == _ERROR_CANCELLED:
                return None  # the user just said no; there is nothing to explain
            return Notice("HybridGaugeを起動できませんでした。")
        return None


def _log_os_error(what: str, error: OSError) -> None:
    """Codes only: the OS message can contain the configured path."""
    print(f"{what} (winerror {getattr(error, 'winerror', None)}, errno {error.errno})", file=sys.stderr)
