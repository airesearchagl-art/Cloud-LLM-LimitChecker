"""Create a Windows shortcut that carries an AppUserModelID (build time only).

`WScript.Shell` can write a `.lnk` but not its AppUserModelID, and without
that a pinned shortcut and the running window show up as two taskbar buttons.
The shell's own COM interfaces can do both, so they are called through ctypes
rather than adding a dependency for one file.

Called by `CloudLLMLimitChecker.spec`; never bundled into the app.
"""

from __future__ import annotations

import ctypes
import uuid
from pathlib import Path

_CLSCTX_INPROC_SERVER = 1
_VT_LPWSTR = 31
_RPC_E_CHANGED_MODE = -2147417850  # COM is already running in another mode


class _GUID(ctypes.Structure):
    _fields_ = [("data", ctypes.c_ubyte * 16)]

    def __init__(self, text: str) -> None:
        super().__init__((ctypes.c_ubyte * 16)(*uuid.UUID(text).bytes_le))


class _PropertyKey(ctypes.Structure):
    _fields_ = [("format_id", _GUID), ("property_id", ctypes.c_ulong)]


class _PropVariant(ctypes.Structure):
    # The union is two pointers wide; only the string member is used here.
    _fields_ = [
        ("type", ctypes.c_ushort),
        ("reserved", ctypes.c_ushort * 3),
        ("string", ctypes.c_wchar_p),
        ("padding", ctypes.c_void_p),
    ]


_CLSID_SHELL_LINK = "00021401-0000-0000-C000-000000000046"
_IID_SHELL_LINK = "000214F9-0000-0000-C000-000000000046"
_IID_PERSIST_FILE = "0000010B-0000-0000-C000-000000000046"
_IID_PROPERTY_STORE = "886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"
_APP_USER_MODEL_FORMAT_ID = "9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"
_APP_USER_MODEL_ID_PROPERTY = 5


def _method(index: int, name: str, *argument_types):
    """A COM method by vtable slot; a failing HRESULT raises OSError."""
    return ctypes.WINFUNCTYPE(ctypes.HRESULT, *argument_types)(index, name)


def create_shortcut(shortcut: Path, target: Path, app_id: str) -> Path:
    """Write `shortcut` -> `target`, tagged with `app_id`. Replaces an existing one."""
    shortcut, target = Path(shortcut).absolute(), Path(target).absolute()
    if not target.is_file():
        raise FileNotFoundError(f"shortcut target does not exist: {target}")

    query_interface = _method(0, "QueryInterface", ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))
    release = ctypes.WINFUNCTYPE(ctypes.c_ulong)(2, "Release")
    set_working_directory = _method(9, "SetWorkingDirectory", ctypes.c_wchar_p)
    set_path = _method(20, "SetPath", ctypes.c_wchar_p)
    set_value = _method(6, "SetValue", ctypes.POINTER(_PropertyKey), ctypes.POINTER(_PropVariant))
    commit = _method(7, "Commit")
    save = _method(6, "Save", ctypes.c_wchar_p, ctypes.c_int)

    ole32 = ctypes.OleDLL("ole32")
    try:
        ole32.CoInitialize(None)
        initialized = True
    except OSError as error:
        if error.winerror != _RPC_E_CHANGED_MODE:
            raise
        initialized = False

    opened: list[ctypes.c_void_p] = []

    def interface(iid: str) -> ctypes.c_void_p:
        pointer = ctypes.c_void_p()
        query_interface(link, ctypes.byref(_GUID(iid)), ctypes.byref(pointer))
        opened.append(pointer)
        return pointer

    try:
        link = ctypes.c_void_p()
        ole32.CoCreateInstance(
            ctypes.byref(_GUID(_CLSID_SHELL_LINK)),
            None,
            _CLSCTX_INPROC_SERVER,
            ctypes.byref(_GUID(_IID_SHELL_LINK)),
            ctypes.byref(link),
        )
        opened.append(link)
        # No icon location on purpose: the shortcut then shows the exe's own
        # icon, so there is only one icon to keep up to date.
        set_path(link, str(target))
        set_working_directory(link, str(target.parent))

        store = interface(_IID_PROPERTY_STORE)
        key = _PropertyKey(_GUID(_APP_USER_MODEL_FORMAT_ID), _APP_USER_MODEL_ID_PROPERTY)
        set_value(store, ctypes.byref(key), ctypes.byref(_PropVariant(type=_VT_LPWSTR, string=app_id)))
        commit(store)

        save(interface(_IID_PERSIST_FILE), str(shortcut), True)
    finally:
        for pointer in reversed(opened):
            release(pointer)
        if initialized:
            ctypes.windll.ole32.CoUninitialize()
    return shortcut
