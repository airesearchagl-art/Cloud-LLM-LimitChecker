"""Writing AppUserModel properties through the Windows shell's property store.

The running window and the shortcut written at build time need the same few
properties, set through the same COM interface. `ctypes` reaches it without
adding a dependency. Importing this module is safe on every platform; calling
into it is Windows only.
"""

from __future__ import annotations

import ctypes
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

IID_PROPERTY_STORE = "886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"

#: Property ids within the System.AppUserModel set.
RELAUNCH_COMMAND = 2
RELAUNCH_ICON = 3
RELAUNCH_NAME = 4
APP_ID = 5

_APP_USER_MODEL_FORMAT_ID = "9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"
_VT_EMPTY = 0
_VT_LPWSTR = 31
_RPC_E_CHANGED_MODE = -2147417850  # COM is already running in another mode


class GUID(ctypes.Structure):
    _fields_ = [("data", ctypes.c_ubyte * 16)]

    def __init__(self, text: str) -> None:
        super().__init__((ctypes.c_ubyte * 16)(*uuid.UUID(text).bytes_le))


class _PropertyKey(ctypes.Structure):
    _fields_ = [("format_id", GUID), ("property_id", ctypes.c_ulong)]


class _PropVariant(ctypes.Structure):
    # The union is two pointers wide; only the string member is used here.
    _fields_ = [
        ("type", ctypes.c_ushort),
        ("reserved", ctypes.c_ushort * 3),
        ("string", ctypes.c_wchar_p),
        ("padding", ctypes.c_void_p),
    ]


def com_method(index: int, name: str, *argument_types):
    """A COM method by vtable slot; a failing HRESULT raises OSError."""
    return ctypes.WINFUNCTYPE(ctypes.HRESULT, *argument_types)(index, name)


def release(pointer: ctypes.c_void_p) -> None:
    ctypes.WINFUNCTYPE(ctypes.c_ulong)(2, "Release")(pointer)


@contextmanager
def com_initialized() -> Iterator[None]:
    """COM for this thread, leaving an already initialized thread as it was."""
    try:
        ctypes.OleDLL("ole32").CoInitialize(None)
    except OSError as error:
        if error.winerror != _RPC_E_CHANGED_MODE:
            raise
        yield
        return
    try:
        yield
    finally:
        ctypes.windll.ole32.CoUninitialize()


def set_app_user_model(store: ctypes.c_void_p, values: Mapping[int, str | None]) -> None:
    """Set properties on an IPropertyStore; None removes one."""
    set_value = com_method(6, "SetValue", ctypes.POINTER(_PropertyKey), ctypes.POINTER(_PropVariant))
    for property_id, text in values.items():
        key = _PropertyKey(GUID(_APP_USER_MODEL_FORMAT_ID), property_id)
        value = _PropVariant(type=_VT_EMPTY) if text is None else _PropVariant(type=_VT_LPWSTR, string=text)
        set_value(store, ctypes.byref(key), ctypes.byref(value))


def set_window_app_user_model(hwnd: int, values: Mapping[int, str | None]) -> None:
    """Set properties on a window. They take effect at once, without a commit."""
    open_store = ctypes.OleDLL("shell32").SHGetPropertyStoreForWindow
    open_store.argtypes = [ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
    with com_initialized():
        store = ctypes.c_void_p()
        open_store(hwnd, ctypes.byref(GUID(IID_PROPERTY_STORE)), ctypes.byref(store))
        try:
            set_app_user_model(store, values)
        finally:
            release(store)
