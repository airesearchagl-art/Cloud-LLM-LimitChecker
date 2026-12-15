"""Icon, taskbar identity, and the pinnable shortcut.

Nothing here opens a window or touches the real taskbar. The one test that
calls Windows' own shortcut API writes into a temporary folder and is skipped
elsewhere.
"""

from __future__ import annotations

import ast
import ctypes
import struct
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.desktop import __main__ as desktop_main
from app.desktop import paths, shell_properties, taskbar
from scripts import windows_shortcut

REPO_ROOT = Path(__file__).resolve().parent.parent
SPEC = REPO_ROOT / "CloudLLMLimitChecker.spec"


def spec_calls(name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(ast.parse(SPEC.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name
    ]


def test_icon_holds_every_size_windows_asks_for():
    data = paths.window_icon_path().read_bytes()
    reserved, kind, count = struct.unpack_from("<HHH", data)
    assert (reserved, kind) == (0, 1)

    sizes = []
    for index in range(count):
        width, height, _, _, _, depth, length, offset = struct.unpack_from("<BBBBHHII", data, 6 + 16 * index)
        assert width == height and depth == 32
        assert offset + length <= len(data)
        sizes.append(width or 256)
    # 20 and 40 are what a 125% display uses for the title bar and Alt+Tab.
    assert sizes == [16, 20, 24, 32, 40, 48, 64, 128, 256]


def test_icon_is_not_part_of_the_browser_version():
    icon = paths.window_icon_path()

    assert REPO_ROOT / "static" not in icon.parents
    assert not list((REPO_ROOT / "static").rglob("*.ico"))


def test_exe_and_window_use_the_same_icon():
    relative = paths.window_icon_path().relative_to(paths.resource_dir())

    (exe,) = spec_calls("EXE")
    icon = next(keyword.value for keyword in exe.keywords if keyword.arg == "icon")
    assert ast.literal_eval(icon) == relative.as_posix()
    # Bundled where `window_icon_path()` looks for it in a packaged run.
    assert f'("{relative.as_posix()}", "{relative.parent.as_posix()}")' in SPEC.read_text(encoding="utf-8")


def test_app_id_is_a_form_windows_accepts():
    assert len(taskbar.APP_USER_MODEL_ID) <= 128
    assert " " not in taskbar.APP_USER_MODEL_ID
    # Renaming it silently detaches the user's existing pin.
    assert taskbar.APP_USER_MODEL_ID == "CloudLLMLimitChecker.UtilityDeck"


def test_process_is_tagged_with_the_app_id():
    used: list[str] = []

    assert taskbar.set_app_user_model_id(setter=used.append) is True
    assert used == [taskbar.APP_USER_MODEL_ID]


def test_a_refused_app_id_does_not_stop_the_app(capsys):
    def refuse(app_id):
        raise OSError("refused")

    assert taskbar.set_app_user_model_id(setter=refuse) is False
    assert "taskbar identity" in capsys.readouterr().err


def test_process_is_tagged_before_anything_can_show_a_window(monkeypatch):
    order: list[str] = []
    monkeypatch.setattr(desktop_main.taskbar, "set_app_user_model_id", lambda: order.append("tag"))
    monkeypatch.setattr(desktop_main.paths, "configure_environment", lambda: order.append("environment"))
    monkeypatch.setattr(desktop_main, "resolve_port", lambda env: 8001)
    monkeypatch.setattr(desktop_main, "prepare_backend", lambda port: (None, None))
    monkeypatch.setattr(desktop_main, "ensure_dashboard_reachable", lambda port: None)
    monkeypatch.setattr(desktop_main, "open_window", lambda url, handle: order.append("window"))

    assert desktop_main.main([]) == 0
    assert order == ["tag", "environment", "window"]


def test_every_build_rewrites_the_shortcut_after_the_output_folder_is_emptied():
    (collect,), (shortcut,) = spec_calls("COLLECT"), spec_calls("create_shortcut")

    assert shortcut.lineno > collect.lineno
    link, target, app_id, icon = (ast.unparse(argument) for argument in shortcut.args)
    assert link == "output / 'UtilityDeck.lnk'"
    assert target == "output / 'CloudLLMLimitChecker.exe'"
    assert app_id == "APP_USER_MODEL_ID"  # the app's own constant, not a copy
    # The .ico, not the exe: Explorer can keep an exe's old icon for its path.
    assert icon == "output / coll.contents_directory / 'assets' / 'utilitydeck.ico'"


@pytest.mark.parametrize("present", ["app.exe", "app.ico"])
def test_shortcut_is_not_written_when_the_exe_or_icon_is_missing(tmp_path, present):
    (tmp_path / present).write_bytes(b"")

    with pytest.raises(FileNotFoundError):
        windows_shortcut.create_shortcut(
            tmp_path / "UtilityDeck.lnk", tmp_path / "app.exe", "Any.Id", tmp_path / "app.ico"
        )

    assert [path.name for path in tmp_path.iterdir()] == [present]


@pytest.mark.skipif(sys.platform != "win32", reason="uses the Windows shell API")
def test_shortcut_names_the_exe_the_icon_file_and_the_app_id(tmp_path):
    target = tmp_path / "CloudLLMLimitChecker.exe"
    target.write_bytes(b"")
    link = tmp_path / "UtilityDeck.lnk"
    link.write_bytes(b"left over from an earlier build")

    icon = tmp_path / "utilitydeck.ico"
    icon.write_bytes(paths.window_icon_path().read_bytes())

    windows_shortcut.create_shortcut(link, target, taskbar.APP_USER_MODEL_ID, icon)

    data = link.read_bytes()
    assert data[:4] == b"\x4c\x00\x00\x00"  # shell link header
    assert taskbar.APP_USER_MODEL_ID.encode("utf-16-le") in data
    assert target.name.encode("utf-16-le") in data
    assert struct.unpack_from("<I", data, 20)[0] & 0x40  # has its own icon location
    assert icon.name.encode("utf-16-le") in data


class FakeEvent:
    def __init__(self) -> None:
        self.handlers: list = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def fire(self) -> list:
        return [handler() for handler in self.handlers]


def fake_window(hwnd: int = 42):
    return SimpleNamespace(
        native=SimpleNamespace(Handle=SimpleNamespace(ToInt64=lambda: hwnd)),
        events=SimpleNamespace(before_show=FakeEvent(), closing=FakeEvent()),
    )


def test_a_pin_taken_from_the_window_gets_the_same_name_icon_and_app():
    window, written = fake_window(), []
    taskbar.attach(window, "UtilityDeck", frozen=True, write=lambda hwnd, values: written.append((hwnd, dict(values))))
    assert written == []  # nothing to write to until the native window exists

    window.events.before_show.fire()

    assert written == [
        (
            42,
            {
                shell_properties.APP_ID: taskbar.APP_USER_MODEL_ID,
                shell_properties.RELAUNCH_COMMAND: f'"{sys.executable}"',
                shell_properties.RELAUNCH_NAME: "UtilityDeck",
                shell_properties.RELAUNCH_ICON: f"{paths.window_icon_path()},0",
            },
        )
    ]


def test_window_details_are_removed_before_it_closes():
    window, written = fake_window(), []
    taskbar.attach(window, "UtilityDeck", frozen=True, write=lambda hwnd, values: written.append(dict(values)))
    window.events.before_show.fire()

    # pywebview cancels the close when a handler returns False.
    assert window.events.closing.fire() == [None]
    assert written[1] == dict.fromkeys(written[0])


def test_a_source_run_does_not_offer_a_bare_python_for_pinning():
    window = fake_window()

    taskbar.attach(window, "UtilityDeck", frozen=False)

    assert window.events.before_show.handlers == window.events.closing.handlers == []


def test_refused_window_details_do_not_stop_the_app(capsys):
    def refuse(hwnd, values):
        raise OSError("refused")

    window = fake_window()
    taskbar.attach(window, "UtilityDeck", frozen=True, write=refuse)
    window.events.before_show.fire()

    assert "taskbar details" in capsys.readouterr().err


def test_the_real_window_is_attached_under_the_app_name(monkeypatch):
    attached: list[tuple] = []
    monkeypatch.setattr(desktop_main.taskbar, "attach", lambda window, name: attached.append((window, name)))
    events = SimpleNamespace(maximized=FakeEvent(), restored=FakeEvent(), closed=FakeEvent())
    window = SimpleNamespace(events=events)
    webview = SimpleNamespace(
        menu=SimpleNamespace(Menu=lambda *args: args, MenuAction=lambda *args: args),
        create_window=lambda *args, **kwargs: window,
        start=lambda **kwargs: None,
    )

    desktop_main.open_window("http://127.0.0.1:8001/", handle=None, webview_module=webview)

    assert attached == [(window, "UtilityDeck")]


@pytest.mark.skipif(sys.platform != "win32", reason="uses the Windows shell API")
def test_properties_can_be_set_on_and_removed_from_a_native_window():
    user32 = ctypes.WinDLL("user32")
    user32.CreateWindowExW.restype = ctypes.c_void_p
    user32.DestroyWindow.argtypes = [ctypes.c_void_p]
    hwnd = user32.CreateWindowExW(0, "STATIC", "never shown", 0, 0, 0, 0, 0, None, None, None, None)
    assert hwnd
    try:
        values = {shell_properties.APP_ID: "Any.Id", shell_properties.RELAUNCH_NAME: "Any name"}
        shell_properties.set_window_app_user_model(hwnd, values)
        shell_properties.set_window_app_user_model(hwnd, dict.fromkeys(values))
    finally:
        user32.DestroyWindow(hwnd)
