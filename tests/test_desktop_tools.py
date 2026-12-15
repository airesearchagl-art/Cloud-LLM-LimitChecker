"""The "ツール" menu: when HybridGauge is started, and when it must not be.

Nothing is ever started here. The process list, the launch call, the window,
the clock, and the dialogs are injected, so the rules that protect against an
unwanted elevated start, or a window left hidden, run in CI without Windows,
a GUI, or the real executable.
"""

import ast
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values

from app.desktop import __main__ as desktop_main
from app.desktop import lifecycle, paths, tools
from app.desktop.tools import (
    HYBRID_GAUGE_ENV_VAR,
    SEPARATE_WINDOW_QUESTION,
    HybridGaugeLauncher,
    Notice,
    WindowRect,
    launch_arguments,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

#: Where the fake window is: left of the primary monitor, as on a real second screen.
WINDOW_AT = WindowRect(-1920, 100, 1600, 1125)
IN_PLACE = "--view=compact --window-rect=-1920,100,1600,1125"
SEPARATE = "--view=full"


class FakeEvent:
    def __init__(self) -> None:
        self.handlers: list = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def fire(self) -> None:
        for handler in self.handlers:
            handler()


class FakeWindow:
    def __init__(self, log: list) -> None:
        self.log = log
        self.events = SimpleNamespace(closed=FakeEvent())

    def hide(self) -> None:
        self.log.append("hide")

    def show(self) -> None:
        self.log.append("show")


class Harness:
    """A launcher with every Windows call replaced and recorded.

    `log` keeps the order of what happened: "ask", "start", "hide", "poll",
    "show". After the start, each look at the process list takes the next of
    `after_start` (then `running` again) and moves the clock on one second.
    """

    def __init__(
        self,
        tmp_path,
        *,
        configured=None,
        running=("explorer.exe",),
        start=None,
        separate=True,
        rect=WINDOW_AT,
        after_start=(("hybrid-gauge.exe",), ("hybrid-gauge.exe",)),
        attach=True,
    ) -> None:
        self.env = {"LOCALAPPDATA": str(tmp_path / "appdata")}
        if configured is not None:
            self.env[HYBRID_GAUGE_ENV_VAR] = str(configured)
        self.running = list(running)
        self.after_start = [list(names) for names in after_start]
        self.separate = separate
        self.rect = rect
        self.now = 0.0
        self.log: list[str] = []
        self.notices: list[Notice] = []
        self.started: list[tuple[Path, str]] = []
        self.on_poll = None
        self.window = FakeWindow(self.log)
        self.launcher = HybridGaugeLauncher(
            notify=self.notices.append,
            ask_separate_window=self.ask,
            env=self.env,
            running_names=self.running_names,
            start=start or self.start,
            window_rect=self.window_rect,
            clock=lambda: self.now,
            poll_seconds=0,
        )
        if attach:
            self.launcher.attach(self.window)

    def ask(self) -> bool:
        self.log.append("ask")
        return self.separate

    def window_rect(self, window):
        assert window is self.window
        if isinstance(self.rect, Exception):
            raise self.rect
        return self.rect

    def start(self, path: Path, arguments: str) -> None:
        self.log.append("start")
        self.started.append((path, arguments))

    def running_names(self):
        if not self.started:
            return self.running
        self.log.append("poll")
        self.now += 1.0
        if self.on_poll is not None:
            self.on_poll()
        return self.after_start.pop(0) if self.after_start else self.running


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
    assert harness.log == []  # not asked, not hidden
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


def test_separate_window_is_asked_first_then_started_once(tmp_path, gauge_exe):
    harness = Harness(tmp_path, configured=gauge_exe, separate=True)

    harness.launcher.open()

    assert harness.started == [(gauge_exe, SEPARATE)]
    # Asked before the UAC prompt; this window stays where it is.
    assert harness.log == ["ask", "start"]
    assert harness.notices == []


@pytest.mark.parametrize("running", ["hybrid-gauge.exe", "HYBRID-GAUGE.EXE", "HybridGauge.exe"])
def test_running_copy_is_reported_and_not_started_again(tmp_path, gauge_exe, running):
    harness = Harness(tmp_path, configured=gauge_exe, running=["explorer.exe", running], separate=False)

    harness.launcher.open()

    assert harness.started == []
    assert harness.log == []  # not asked, not hidden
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
    harness = Harness(tmp_path, configured=gauge_exe, separate=False)

    def unavailable():
        raise OSError("access denied")

    harness.launcher._running_names = unavailable
    harness.launcher.open()

    assert harness.started == []
    assert harness.log == []
    [notice] = harness.notices
    assert notice.is_problem
    assert "確認できなかった" in notice.text


def test_second_click_while_the_uac_prompt_is_open_is_dropped(tmp_path, gauge_exe):
    started: list[tuple[Path, str]] = []

    def start_while_clicked_again(path, arguments):
        started.append((path, arguments))
        if len(started) > 1:
            return  # the guard is broken: fail on the assertion below, not by recursing
        # pywebview runs each click on its own thread.
        second = threading.Thread(target=harness.launcher.open)
        second.start()
        second.join(5)
        assert not second.is_alive()

    harness = Harness(tmp_path, configured=gauge_exe, start=start_while_clicked_again)
    harness.launcher.open()

    assert started == [(gauge_exe, SEPARATE)]
    assert harness.log == ["ask"]  # the second click did not even ask
    assert harness.notices == []


@pytest.mark.parametrize("separate", [True, False])
def test_declining_the_uac_prompt_is_silent_and_can_be_retried(tmp_path, gauge_exe, capsys, separate):
    attempts: list[Path] = []

    def decline(path, arguments):
        attempts.append(path)
        raise os_error(1223, f"cancelled: {path}")

    harness = Harness(tmp_path, configured=gauge_exe, start=decline, separate=separate)
    harness.launcher.open()
    harness.launcher.open()

    assert attempts == [gauge_exe, gauge_exe]
    assert harness.notices == []
    assert harness.log == ["ask", "ask"]  # never hidden
    assert str(gauge_exe.parent) not in capsys.readouterr().err


@pytest.mark.parametrize("separate", [True, False])
def test_failed_start_is_reported_without_leaking_the_path(tmp_path, gauge_exe, capsys, separate):
    def fail(path, arguments):
        raise os_error(5, f"access denied: {path}")

    harness = Harness(tmp_path, configured=gauge_exe, start=fail, separate=separate)
    harness.launcher.open()

    [notice] = harness.notices
    assert notice.is_problem
    assert "起動できませんでした" in notice.text
    assert harness.log == ["ask"]  # never hidden
    logged = capsys.readouterr().err
    assert "winerror 5" in logged
    assert str(gauge_exe.parent) not in notice.text + logged


def test_start_goes_through_the_uac_verb_with_only_the_given_arguments(gauge_exe, monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(
        tools.os, "startfile", lambda *args, **kwargs: calls.append((args, kwargs)), raising=False
    )

    tools.start_elevated(gauge_exe, IN_PLACE)

    assert calls == [((str(gauge_exe), "runas"), {"arguments": IN_PLACE, "cwd": str(gauge_exe.parent)})]


# ---------------------------------------------------------------------------
# In place of this window: hidden while HybridGauge runs, shown when it exits
# ---------------------------------------------------------------------------


def test_in_place_hides_this_window_until_hybridgauge_has_exited(tmp_path, gauge_exe):
    harness = Harness(tmp_path, configured=gauge_exe, separate=False)

    harness.launcher.open()

    assert harness.started == [(gauge_exe, IN_PLACE)]
    # Hidden only after the start succeeded; shown once the process is gone.
    assert harness.log == ["ask", "start", "hide", "poll", "poll", "poll", "show"]
    assert harness.notices == []


def test_in_place_waits_for_the_process_not_the_window(tmp_path, gauge_exe):
    # HybridGauge's window may be gone while it returns the fans to automatic
    # (up to 15 s): as long as the process is listed, this window stays hidden.
    still_running = [("hybrid-gauge.exe",)] * 20
    harness = Harness(tmp_path, configured=gauge_exe, separate=False, after_start=still_running)

    harness.launcher.open()

    assert harness.log.count("poll") == 21
    assert harness.log[-1] == "show"


def test_window_is_shown_again_if_hybridgauge_never_appears(tmp_path, gauge_exe):
    harness = Harness(tmp_path, configured=gauge_exe, separate=False, after_start=())

    harness.launcher.open()

    assert harness.log[:3] == ["ask", "start", "hide"]
    assert harness.log[-1] == "show"
    assert harness.now == pytest.approx(tools.WAIT_APPEAR_SECONDS)


def test_unreadable_process_list_while_hidden_shows_the_window_at_once(tmp_path, gauge_exe, capsys):
    harness = Harness(tmp_path, configured=gauge_exe, separate=False)

    def fail_after_start():
        if harness.started:
            raise os_error(5, "access denied")
        return harness.running

    harness.launcher._running_names = fail_after_start
    harness.launcher.open()

    assert harness.log == ["ask", "start", "hide", "show"]
    assert "winerror 5" in capsys.readouterr().err


def test_closing_the_app_ends_the_wait_without_showing_a_closed_window(tmp_path, gauge_exe):
    forever = [("hybrid-gauge.exe",)] * 1000
    harness = Harness(tmp_path, configured=gauge_exe, separate=False, after_start=forever)

    def close_on_third_poll():
        if harness.log.count("poll") == 3:
            harness.window.events.closed.fire()

    harness.on_poll = close_on_third_poll
    harness.launcher.open()

    assert harness.log == ["ask", "start", "hide", "poll", "poll", "poll"]


def test_click_while_hidden_is_dropped(tmp_path, gauge_exe):
    harness = Harness(tmp_path, configured=gauge_exe, separate=False)

    def click_again_once():
        if harness.log.count("poll") == 1:
            second = threading.Thread(target=harness.launcher.open)
            second.start()
            second.join(5)
            assert not second.is_alive()

    harness.on_poll = click_again_once
    harness.launcher.open()

    assert harness.started == [(gauge_exe, IN_PLACE)]
    assert harness.log.count("ask") == 1
    assert harness.log[-1] == "show"


@pytest.mark.parametrize(
    "rect",
    [
        pytest.param(None, id="unknown"),
        pytest.param(OSError("no window"), id="error"),
        pytest.param(WindowRect(0, 0, 0, 600), id="no-width"),
        pytest.param(WindowRect(0, 0, 800, 0), id="no-height"),
        pytest.param(WindowRect(40_000, 0, 800, 600), id="far-away"),
    ],
)
def test_unusable_position_still_opens_in_place_at_the_default_spot(tmp_path, gauge_exe, rect):
    harness = Harness(tmp_path, configured=gauge_exe, separate=False, rect=rect)

    harness.launcher.open()

    assert harness.started == [(gauge_exe, "--view=compact")]
    assert harness.log[-1] == "show"


def test_without_an_attached_window_nothing_is_asked_or_hidden(tmp_path, gauge_exe):
    harness = Harness(tmp_path, configured=gauge_exe, separate=False, attach=False)

    harness.launcher.open()

    assert harness.started == [(gauge_exe, SEPARATE)]
    assert harness.log == ["start"]


@pytest.mark.parametrize(
    ("in_place", "rect", "expected"),
    [
        (False, WINDOW_AT, "--view=full"),
        (True, None, "--view=compact"),
        (True, WindowRect(-1920, 100, 1600, 1125), "--view=compact --window-rect=-1920,100,1600,1125"),
        (True, WindowRect(-32767, 32767, 360, 320), "--view=compact --window-rect=-32767,32767,360,320"),
        (True, WindowRect(-32768, 0, 800, 600), "--view=compact"),
        (True, WindowRect(0, 0, 800, 32768), "--view=compact"),
        (True, WindowRect(0, 0, -1, 600), "--view=compact"),
    ],
)
def test_launch_arguments_are_fixed_words_and_four_integers(in_place, rect, expected):
    assert launch_arguments(in_place=in_place, rect=rect) == expected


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
    assert harness.started == [(gauge_exe, SEPARATE)]


@pytest.mark.parametrize(("is_problem", "icon"), [(True, 0x30), (False, 0x40)])
def test_notice_is_shown_under_the_app_name_with_a_matching_icon(is_problem, icon):
    shown: list[tuple] = []

    desktop_main.show_tool_notice(Notice("text", is_problem), message_box=lambda *args: shown.append(args))

    assert shown == [(None, "text", "UtilityDeck", icon | 0x10000)]


@pytest.mark.parametrize(("answer", "separate"), [(6, True), (7, False), (0, True)])
def test_separate_window_question_only_hides_on_an_explicit_no(answer, separate):
    shown: list[tuple] = []

    def message_box(*args):
        shown.append(args)
        return answer

    assert desktop_main.ask_separate_window(message_box=message_box) is separate
    # Yes/No, question icon, in front, under the app name.
    assert shown == [(None, SEPARATE_WINDOW_QUESTION, "UtilityDeck", 0x4 | 0x20 | 0x10000)]
    assert "別ウィンドウで開きますか" in SEPARATE_WINDOW_QUESTION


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
