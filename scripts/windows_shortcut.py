"""Create a Windows shortcut that carries an AppUserModelID (build time only).

`WScript.Shell` can write a `.lnk` but not its AppUserModelID, and without
that a pinned shortcut and the running window show up as two taskbar buttons.
The shell's own COM interfaces can do both, so they are called through ctypes
rather than adding a dependency for one file.

Called by `CloudLLMLimitChecker.spec`; never bundled into the app.
"""

from __future__ import annotations

import ctypes
from pathlib import Path

from app.desktop.shell_properties import (
    APP_ID,
    GUID,
    IID_PROPERTY_STORE,
    com_initialized,
    com_method,
    release,
    set_app_user_model,
)

_CLSCTX_INPROC_SERVER = 1
_CLSID_SHELL_LINK = "00021401-0000-0000-C000-000000000046"
_IID_SHELL_LINK = "000214F9-0000-0000-C000-000000000046"
_IID_PERSIST_FILE = "0000010B-0000-0000-C000-000000000046"


def create_shortcut(shortcut: Path, target: Path, app_id: str, icon: Path) -> Path:
    """Write `shortcut` -> `target`, tagged with `app_id`. Replaces an existing one.

    `icon` is an .ico file, named explicitly on purpose. Explorer remembers
    the icon of an exe by its path and can keep showing the old one after a
    rebuild, for new shortcuts and taskbar pins as well; neither pointing at
    the exe nor sending change notifications gets past that.
    """
    shortcut, target, icon = (Path(path).absolute() for path in (shortcut, target, icon))
    for required in (target, icon):
        if not required.is_file():
            raise FileNotFoundError(f"shortcut needs a file that does not exist: {required}")

    query_interface = com_method(0, "QueryInterface", ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
    set_working_directory = com_method(9, "SetWorkingDirectory", ctypes.c_wchar_p)
    set_icon_location = com_method(17, "SetIconLocation", ctypes.c_wchar_p, ctypes.c_int)
    set_path = com_method(20, "SetPath", ctypes.c_wchar_p)
    commit = com_method(7, "Commit")
    save = com_method(6, "Save", ctypes.c_wchar_p, ctypes.c_int)

    opened: list[ctypes.c_void_p] = []

    def interface(iid: str) -> ctypes.c_void_p:
        pointer = ctypes.c_void_p()
        query_interface(link, ctypes.byref(GUID(iid)), ctypes.byref(pointer))
        opened.append(pointer)
        return pointer

    with com_initialized():
        try:
            link = ctypes.c_void_p()
            ctypes.OleDLL("ole32").CoCreateInstance(
                ctypes.byref(GUID(_CLSID_SHELL_LINK)),
                None,
                _CLSCTX_INPROC_SERVER,
                ctypes.byref(GUID(_IID_SHELL_LINK)),
                ctypes.byref(link),
            )
            opened.append(link)
            set_path(link, str(target))
            set_working_directory(link, str(target.parent))
            set_icon_location(link, str(icon), 0)

            store = interface(IID_PROPERTY_STORE)
            set_app_user_model(store, {APP_ID: app_id})
            commit(store)

            save(interface(_IID_PERSIST_FILE), str(shortcut), True)
        finally:
            for pointer in reversed(opened):
                release(pointer)
    return shortcut
