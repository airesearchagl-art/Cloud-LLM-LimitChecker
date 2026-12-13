"""The app's identity on the Windows taskbar.

Windows groups a running window with a pinned shortcut only when both carry
the same AppUserModelID. The app sets it on its own process here; the build
writes the same value into `UtilityDeck.lnk` (see `scripts/windows_shortcut.py`
and the PyInstaller spec). Both read the one constant below, so they cannot
drift apart.
"""

from __future__ import annotations

import sys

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
