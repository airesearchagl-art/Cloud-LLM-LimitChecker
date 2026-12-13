"""The app's identity on the Windows taskbar.

Windows groups a running window with a pinned shortcut only when both carry
the same AppUserModelID. The app sets it on its own process here; the build
writes the same value into `UtilityDeck.lnk` (see `scripts/windows_shortcut.py`
and the PyInstaller spec). Both read the one constant below, so they cannot
drift apart.

A pin can also be taken from the running window instead of that shortcut. For
that case the window describes itself: name, command, and icon file.
"""

from __future__ import annotations

import sys

from app.desktop import paths, shell_properties

#: Changing this value detaches every existing taskbar pin from the window.
APP_USER_MODEL_ID = "CloudLLMLimitChecker.UtilityDeck"


def _set_process_app_id(app_id: str) -> None:  # pragma: no cover - real Win32 call
    if sys.platform != "win32":
        return
    import ctypes

    ctypes.OleDLL("shell32").SetCurrentProcessExplicitAppUserModelID(ctypes.c_wchar_p(app_id))


def set_app_user_model_id(*, setter=_set_process_app_id) -> bool:
    """Tag this process; must run before the first window is created.

    Cosmetic only: if Windows refuses, the app still works and merely shows a
    second taskbar button, so a failure is reported but never raised.
    """
    try:
        setter(APP_USER_MODEL_ID)
    except OSError as error:
        print(f"taskbar identity could not be set (winerror {getattr(error, 'winerror', None)})", file=sys.stderr)
        return False
    return True


def attach(
    window,
    name: str,
    *,
    frozen: bool | None = None,
    write=shell_properties.set_window_app_user_model,
) -> None:
    """Describe the window to the taskbar, for pins taken from the window itself.

    Without this Windows points such a pin at the exe's own icon, which
    Explorer remembers by path and may keep showing in its old form after a
    rebuild. Naming the .ico file avoids that, as it does for the shortcut.

    Packaged runs only: in a source run the command would be a bare
    `python.exe`, and a pin made from it could not start the app.
    """
    if not (paths.is_frozen() if frozen is None else frozen):
        return
    # The relaunch values are ignored unless the window carries the ID itself.
    values = {
        shell_properties.APP_ID: APP_USER_MODEL_ID,
        shell_properties.RELAUNCH_COMMAND: f'"{sys.executable}"',
        shell_properties.RELAUNCH_NAME: name,
        shell_properties.RELAUNCH_ICON: f"{paths.window_icon_path()},0",
    }

    def apply(properties) -> None:
        try:
            write(window.native.Handle.ToInt64(), properties)
        except OSError as error:
            print(f"taskbar details could not be set (winerror {getattr(error, 'winerror', None)})", file=sys.stderr)

    def on_before_show() -> None:
        apply(values)

    def on_closing() -> None:
        # Windows does not reclaim these unless they are removed first.
        apply(dict.fromkeys(values))

    window.events.before_show += on_before_show
    window.events.closing += on_closing
