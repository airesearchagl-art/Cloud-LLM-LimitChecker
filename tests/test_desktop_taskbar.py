"""Icon, taskbar identity, and the pinnable shortcut.

Nothing here opens a window or touches the real taskbar. The one test that
calls Windows' own shortcut API writes into a temporary folder and is skipped
elsewhere.
"""

from __future__ import annotations

import ast
import struct
import sys
from pathlib import Path

import pytest

from app.desktop import __main__ as desktop_main
from app.desktop import paths, taskbar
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
    monkeypatch.setattr(desktop_main, "set_app_user_model_id", lambda: order.append("tag"))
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
    link, target, app_id = (ast.unparse(argument) for argument in shortcut.args)
    assert link == "output / 'UtilityDeck.lnk'"
    assert target == "output / 'CloudLLMLimitChecker.exe'"
    assert app_id == "APP_USER_MODEL_ID"  # the app's own constant, not a copy


def test_shortcut_is_not_written_for_a_missing_exe(tmp_path):
    with pytest.raises(FileNotFoundError):
        windows_shortcut.create_shortcut(tmp_path / "UtilityDeck.lnk", tmp_path / "missing.exe", "Any.Id")

    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="uses the Windows shell API")
def test_shortcut_points_at_the_exe_and_carries_the_app_id(tmp_path):
    target = tmp_path / "CloudLLMLimitChecker.exe"
    target.write_bytes(b"")
    link = tmp_path / "UtilityDeck.lnk"
    link.write_bytes(b"left over from an earlier build")

    windows_shortcut.create_shortcut(link, target, taskbar.APP_USER_MODEL_ID)

    data = link.read_bytes()
    assert data[:4] == b"\x4c\x00\x00\x00"  # shell link header
    assert taskbar.APP_USER_MODEL_ID.encode("utf-16-le") in data
    assert target.name.encode("utf-16-le") in data
