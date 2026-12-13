"""The "ツール" menu: when HybridGauge is started, and when it must not be.

Nothing is ever started here. The process list, the launch call, and the
dialog are injected, so the rules that protect against an unwanted elevated
start run in CI without Windows, a GUI, or the real executable.
"""

import ast
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values

from app.desktop import __main__ as desktop_main
from app.desktop import lifecycle, paths, tools
from app.desktop.tools import HYBRID_GAUGE_ENV_VAR, HybridGaugeLauncher, Notice

REPO_ROOT = Path(__file__).resolve().parent.parent


class Harness:
    """A launcher with every Windows call replaced and recorded."""

    def __init__(self, tmp_path, *, configured=None, running=("explorer.exe",), start=None) -> None:
        self.env = {"LOCALAPPDATA": str(tmp_path / "appdata")}
        if configured is not None:
            self.env[HYBRID_GAUGE_ENV_VAR] = str(configured)
        self.running = list(running)
        self.notices: list[Notice] = []
        self.started: list[Path] = []
        self.launcher = HybridGaugeLauncher(
            notify=self.notices.append,
            env=self.env,
            running_names=lambda: self.running,
            start=start or self.started.append,
        )


@pytest.fixture
def gauge_exe(tmp_path) -> Path:
    path = tmp_path / "Hybrid Gauge" / "hybrid-gauge.exe"
    path.parent.mkdir()
    path.write_bytes(b"")
    return path


def os_error(winerror: int, message: str) -> OSError:
    error = OSError(message)
    error.winerror = winerror
    return error


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("configured", "reason"),
    [
        pytest.param(None, "設定されていません", id="unset"),
        pytest.param("   ", "設定されていません", id="blank"),
        pytest.param("tools/hybrid-gauge.exe", "絶対パス", id="relative"),
        pytest.param("{dir}/hybrid-gauge.bat", ".exe ファイル", id="script"),
        pytest.param("{dir}/hybrid-gauge.lnk", ".exe ファイル", id="shortcut"),
        pytest.param("{dir}/secret-folder/hybrid-gauge.exe", "見つかりません", id="missing"),
        pytest.param("{dir}/folder.exe", "見つかりません", id="directory"),
    ],
)
def test_unusable_setting_explains_itself_and_starts_nothing(tmp_path, configured, reason):
    (tmp_path / "folder.exe").mkdir()
    for name in ("hybrid-gauge.bat", "hybrid-gauge.lnk"):
        (tmp_path / name).write_bytes(b"")
    harness = Harness(tmp_path, configured=configured and configured.replace("{dir}", str(tmp_path)))

    harness.launcher.open()

    assert harness.started == []
    [notice] = harness.notices
    assert notice.is_problem
    assert reason in notice.text
    # How to fix it: which file, which line, and that a restart is needed.
    assert str(paths.app_data_dir(harness.env) / ".env") in notice.text
    assert f"{HYBRID_GAUGE_ENV_VAR}=" in notice.text
    assert "開き直して" in notice.text
    # Dialogs name the variable, never its value.
    assert "secret-folder" not in notice.text


def test_the_documented_env_line_survives_dotenv_parsing(tmp_path):
    # Unquoted, as the dialog and docs show it: double quotes would turn
    # `\n` and `\t` in a Windows path into control characters.
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"{HYBRID_GAUGE_ENV_VAR}=C:\\new tools\\temp\\hybrid-gauge.exe\n", encoding="utf-8")

    assert dotenv_values(dotenv)[HYBRID_GAUGE_ENV_VAR] == "C:\\new tools\\temp\\hybrid-gauge.exe"


# ---------------------------------------------------------------------------
# Starting, and refusing to start twice
# ---------------------------------------------------------------------------


def test_configured_executable_is_started_once_without_a_dialog(tmp_path, gauge_exe):
    harness = Harness(tmp_path, configured=gauge_exe)

    harness.launcher.open()

    assert harness.started == [gauge_exe]
    assert harness.notices == []


@pytest.mark.parametrize("running", ["hybrid-gauge.exe", "HYBRID-GAUGE.EXE", "HybridGauge.exe"])
def test_running_copy_is_reported_and_not_started_again(tmp_path, gauge_exe, running):
    harness = Harness(tmp_path, configured=gauge_exe, running=["explorer.exe", running])

    harness.launcher.open()

    assert harness.started == []
    [notice] = harness.notices
    assert "すでに起動しています" in notice.text
    assert not notice.is_problem


@pytest.mark.parametrize("running", ["gauge-copy.exe", "hybrid-gauge.exe"])
def test_renamed_executable_does_not_hide_a_running_copy(tmp_path, running):
    renamed = tmp_path / "gauge-copy.exe"
    renamed.write_bytes(b"")
    harness = Harness(tmp_path, configured=renamed, running=[running])

    harness.launcher.open()

    assert harness.started == []
    assert "すでに起動しています" in harness.notices[0].text


def test_unknown_process_state_means_do_not_start(tmp_path, gauge_exe):
    harness = Harness(tmp_path, configured=gauge_exe)

    def unavailable():
        raise OSError("access denied")

    launcher = HybridGaugeLauncher(
        notify=harness.notices.append, env=harness.env, running_names=unavailable, start=harness.started.append
    )
    launcher.open()

    assert harness.started == []
    [notice] = harness.notices
    assert notice.is_problem
    assert "確認できなかった" in notice.text


def test_second_click_while_the_uac_prompt_is_open_is_dropped(tmp_path, gauge_exe):
    started: list[Path] = []

    def start_while_clicked_again(path):
        started.append(path)
        if len(started) > 1:
            return  # the guard is broken: fail on the assertion below, not by recursing
        # pywebview runs each click on its own thread.
        second = threading.Thread(target=harness.launcher.open)
        second.start()
        second.join(5)
        assert not second.is_alive()

    harness = Harness(tmp_path, configured=gauge_exe, start=start_while_clicked_again)
    harness.launcher.open()

    assert started == [gauge_exe]
    assert harness.notices == []


def test_declining_the_uac_prompt_is_silent_and_can_be_retried(tmp_path, gauge_exe, capsys):
    attempts: list[Path] = []

    def decline(path):
        attempts.append(path)
        raise os_error(1223, f"cancelled: {path}")

    harness = Harness(tmp_path, configured=gauge_exe, start=decline)
    harness.launcher.open()
    harness.launcher.open()

    assert attempts == [gauge_exe, gauge_exe]
    assert harness.notices == []
    assert str(gauge_exe.parent) not in capsys.readouterr().err


def test_failed_start_is_reported_without_leaking_the_path(tmp_path, gauge_exe, capsys):
    def fail(path):
        raise os_error(5, f"access denied: {path}")

    harness = Harness(tmp_path, configured=gauge_exe, start=fail)
    harness.launcher.open()

    [notice] = harness.notices
    assert notice.is_problem
    assert "起動できませんでした" in notice.text
    logged = capsys.readouterr().err
    assert "winerror 5" in logged
    assert str(gauge_exe.parent) not in notice.text + logged


def test_start_goes_through_the_uac_verb_without_arguments(gauge_exe, monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(
        tools.os, "startfile", lambda *args, **kwargs: calls.append((args, kwargs)), raising=False
    )

    tools.start_elevated(gauge_exe)

    assert calls == [((str(gauge_exe), "runas"), {"cwd": str(gauge_exe.parent)})]


# ---------------------------------------------------------------------------
# Menu, dialog, and the boundaries the docs promise
# ---------------------------------------------------------------------------


def test_menu_has_exactly_one_tool(tmp_path, gauge_exe):
    harness = Harness(tmp_path, configured=gauge_exe)
    menu_module = SimpleNamespace(
        Menu=lambda title, items: SimpleNamespace(title=title, items=items),
        MenuAction=lambda title, function: SimpleNamespace(title=title, function=function),
    )

    [menu] = harness.launcher.menu(menu_module)
    [action] = menu.items

    assert (menu.title, action.title) == ("ツール", "ハードウェア監視（HybridGauge）")
    assert harness.started == []  # building the menu starts nothing
    action.function()
    assert harness.started == [gauge_exe]


@pytest.mark.parametrize(("is_problem", "icon"), [(True, 0x30), (False, 0x40)])
def test_notice_is_shown_under_the_app_name_with_a_matching_icon(is_problem, icon):
    shown: list[tuple] = []

    desktop_main.show_tool_notice(Notice("text", is_problem), message_box=lambda *args: shown.append(args))

    assert shown == [(None, "text", "UtilityDeck", icon | 0x10000)]


def test_only_the_tools_module_can_start_a_program():
    starters: list[str] = []
    for source in sorted((REPO_ROOT / "app" / "desktop").glob("*.py")):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                assert "subprocess" not in [alias.name for alias in node.names], source.name
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "subprocess", source.name
            elif isinstance(node, ast.keyword):
                assert node.arg != "shell", source.name
            elif isinstance(node, ast.Attribute):
                assert node.attr not in {"system", "popen", "ShellExecuteW", "CreateProcessW"}, source.name
                if node.attr == "startfile":
                    starters.append(source.name)
    assert starters == ["tools.py"]


def test_the_app_itself_never_asks_for_administrator_rights():
    spec = (REPO_ROOT / "CloudLLMLimitChecker.spec").read_text(encoding="utf-8")

    assert "uac_admin" not in spec
    assert "manifest" not in spec


def test_only_the_display_name_changed():
    assert desktop_main.WINDOW_TITLE == "UtilityDeck"
    # These identify a running backend, the user's data, and the shortcut target.
    assert lifecycle.EXPECTED_APP_NAME == "Cloud-LLM-LimitChecker"
    assert paths.APP_DIR_NAME == "Cloud-LLM-LimitChecker"
    assert 'name="CloudLLMLimitChecker"' in (REPO_ROOT / "CloudLLMLimitChecker.spec").read_text(encoding="utf-8")
