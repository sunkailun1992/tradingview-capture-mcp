"""reopen-layout, run against a made-up TradingView Desktop window (fake_devtools.py)."""

import json

import pytest
from fake_devtools import CUT_OFF, SITE, FakeWindow, chart_url, error_url
from fakes import FakeClock
from helpers import write_config

from tradingview_capture_mcp import cdp, desktop, reopen, store
from tradingview_capture_mcp.cli import main
from tradingview_capture_mcp.config import Config
from tradingview_capture_mcp.errors import CaptureError
from tradingview_capture_mcp.store import BatchLock, lock_is_held

LAYOUT, OTHER = "AbCd1234", "Other999"
PID = 4242  # the TradingView Desktop process the fake window stands for
CRASHED = error_url(type="crash", crashReason="crashed")
NOTHING_READ = {"opened": False, "tabs": None, "chartPages": None, "waitedSec": 0.0}


class Timeline(FakeClock):
    """Time moves only when the code under test sleeps; `at` says what happens in the window meanwhile."""

    def __init__(self):
        super().__init__()
        self.events = []

    def at(self, seconds, action):
        self.events.append((seconds, action))

    def sleep(self, seconds):
        super().sleep(seconds)
        due = [action for when, action in self.events if when <= self.now]
        self.events = [event for event in self.events if event[0] > self.now]
        for action in due:
            action()


class Scene:
    """A TradingView Desktop that runs with this tool's port, and the command run against it."""

    def __init__(self, window, root):
        self.window, self.root, self.clock = window, root, Timeline()
        self.config = Config(app_path=root / "TradingView.app", debug_port=window.port, output_root=root)

    def reopen(self, layout=LAYOUT):
        """("ok", result) or (error code, error detail), once it is clear that it names nothing private."""
        try:
            report = reopen.reopen_layout(self.config, layout, sleep=self.clock.sleep, clock=self.clock)
            outcome, printed = ("ok", report), report
        except CaptureError as exc:
            outcome, printed, self.said = (exc.code, exc.detail), exc.to_dict(), exc.message
        text = json.dumps(printed, ensure_ascii=False)
        private = [LAYOUT, OTHER, "/chart/", "http", "ws:", "file:", "Made-up", str(self.root), str(PID)]
        private += [target.id for target in self.window.targets] + ([layout] if layout else [])
        assert [value for value in private if value in text] == []
        return outcome


@pytest.fixture
def scene(tmp_path, monkeypatch):
    def no_process(*args, **kwargs):
        raise AssertionError("reopen-layout neither starts nor stops a process")

    monkeypatch.setattr(desktop, "running_pids", lambda process_name="TradingView": [PID])
    monkeypatch.setattr(desktop, "listeners", lambda port: [(PID, "127.0.0.1")])
    monkeypatch.setattr(desktop.subprocess, "run", no_process)
    monkeypatch.setattr(desktop.subprocess, "Popen", no_process)
    monkeypatch.setattr(desktop.os, "kill", no_process)
    root = tmp_path / "root"
    root.mkdir()
    with FakeWindow() as window:
        yield Scene(window, root)


@pytest.fixture
def short_wait(monkeypatch):
    """A page that never answers is given up on after two seconds of real time."""
    monkeypatch.setattr(reopen, "ASK_TIMEOUT", 1.9)
    monkeypatch.setattr(cdp, "REPLY_GRACE", 0.1)


def test_a_layout_shown_in_one_tab_is_left_as_it_is(scene):
    scene.window.add(chart_url(LAYOUT))
    scene.window.add(chart_url(OTHER))
    report = {"state": "alreadyOpen", "opened": False, "tabs": 1, "chartPages": 2, "waitedSec": 0.0}
    assert scene.reopen() == ("ok", report)
    assert scene.window.scripts == []


def test_a_layout_shown_in_two_tabs_is_refused_and_both_stay(scene):
    scene.window.add(chart_url(LAYOUT))
    scene.window.add(chart_url(LAYOUT))
    before = scene.window.tabs()
    detail = {"opened": False, "tabs": 2, "chartPages": 2, "waitedSec": 0.0}
    assert scene.reopen() == ("LAYOUT_NOT_UNIQUE", detail)
    assert (scene.window.scripts, scene.window.tabs()) == ([], before)


@pytest.mark.parametrize("page", ["chart", "loading"])
def test_a_missing_layout_opens_in_a_new_tab_from_a_chart_tab_that_stays_as_it_is(scene, page):
    borrowed = scene.window.add(chart_url(OTHER), page=page)
    before = scene.window.tabs()
    report = {"state": "opened", "opened": True, "tabs": 1, "chartPages": 2, "waitedSec": 2.0}
    assert scene.reopen() == ("ok", report)
    assert scene.window.opened == [f"{SITE}/chart/{LAYOUT}/"]
    assert scene.window.ran(borrowed) == ["alive", "open"]
    assert scene.window.tabs()[1:] == before


def test_only_the_open_request_counts_as_the_users_own_action(scene):
    scene.window.add(chart_url(OTHER))
    scene.reopen()
    assert [(name, params.get("userGesture")) for _, name, params in scene.window.scripts] == [
        ("alive", None),
        ("open", True),
        ("alive", None),
    ]


def test_it_waits_until_the_new_tab_shows_a_loaded_chart(scene):
    scene.window.add(chart_url(OTHER))

    def slowly(url):
        # The tab is listed with its address before the page behind it, and then its chart, have loaded.
        scene.clock.at(3, lambda: scene.window.add(url, page="without"))
        scene.clock.at(6, lambda: scene.window.targets[0].show(url, page="loading"))
        scene.clock.at(9, lambda: scene.window.targets[0].show(url, page="chart"))

    scene.window.when_opened = slowly
    report = {"state": "opened", "opened": True, "tabs": 1, "chartPages": 2, "waitedSec": 10.0}
    assert scene.reopen() == ("ok", report)


# A slow network, or a page the server put there instead of the chart: only a 404 becomes an error page.
@pytest.mark.parametrize("page", ["without", "loading"])
def test_a_new_tab_without_a_loaded_chart_at_the_time_limit_is_there_and_says_so(scene, page):
    scene.window.add(chart_url(OTHER))
    scene.window.when_opened = lambda url: scene.window.add(url, page=page)
    report = {"state": "openedNotLoaded", "opened": True, "tabs": 1, "chartPages": 2, "waitedSec": 60.0}
    assert scene.reopen() == ("ok", report)


def test_a_layout_that_never_shows_up_is_not_found_and_says_a_tab_was_opened(scene):
    scene.window.add(chart_url(OTHER))
    scene.window.when_opened = lambda url: None
    detail = {"opened": True, "tabs": 0, "chartPages": 1, "waitedSec": 60.0}
    assert scene.reopen() == ("LAYOUT_NOT_FOUND", detail)
    assert "no tab shows it" in scene.said
    assert len(scene.window.opened) == 1


@pytest.mark.parametrize("why", ["page-not-found", "load-failed"])
def test_a_new_tab_that_ends_on_an_error_page_does_not_count(scene, why):
    # A wrong layout ID, or no network: the address is listed until TradingView puts its error page there.
    scene.window.add(chart_url(OTHER))

    def fail(url):
        tab = scene.window.add(url, page="without")
        scene.clock.at(2, lambda: tab.show(error_url(type=why)))

    scene.window.when_opened = fail
    detail = {"opened": True, "tabs": 0, "chartPages": 1, "waitedSec": 60.0}
    assert scene.reopen() == ("LAYOUT_NOT_FOUND", detail)


@pytest.mark.parametrize("moment", ["at once", "later", "while the new tab answers"])
def test_a_second_tab_the_user_opens_meanwhile_is_reported_and_neither_is_closed(scene, moment):
    scene.window.add(chart_url(OTHER))

    def both(url):
        if moment == "while the new tab answers":
            scene.window.add(url)
            scene.window.when_asked = lambda target: scene.window.add(url)
        else:
            scene.window.add(url, page="without")
            scene.clock.at(4 if moment == "later" else 0, lambda: scene.window.add(url))

    scene.window.when_opened = both
    code, detail = scene.reopen()
    assert (code, detail["opened"], detail["tabs"]) == ("LAYOUT_NOT_UNIQUE", True, 2)
    assert [url for _, url in scene.window.tabs()].count(chart_url(LAYOUT)) == 2


def test_a_layout_the_user_opens_while_the_tabs_are_asked_is_not_opened_again(scene):
    scene.window.add(chart_url(OTHER))
    scene.window.when_asked = lambda target: scene.window.add(chart_url(LAYOUT))
    report = {"state": "alreadyOpen", "opened": False, "tabs": 1, "chartPages": 2, "waitedSec": 0.0}
    assert scene.reopen() == ("ok", report)
    assert scene.window.opened == []


def test_dead_tabs_are_passed_over_for_one_that_answers(scene, short_wait):
    live = scene.window.add(chart_url("Live0001"))
    crashed = scene.window.add(CRASHED)
    no_chart = scene.window.add(chart_url("Blank001"), page="without")
    hung = scene.window.add(chart_url("Hung0001"), page="hung")
    before = scene.window.tabs()
    assert scene.reopen()[0] == "ok"
    ran = [scene.window.ran(target) for target in (hung, no_chart, crashed, live)]
    assert ran == [["alive"], ["alive"], [], ["alive", "open"]]
    assert scene.window.tabs()[1:] == before


@pytest.mark.parametrize(
    "tabs, chart_pages",
    [
        ([], 0),
        ([(CRASHED, "without")], 0),
        ([(chart_url(OTHER), "hung")], 1),
        ([(chart_url(OTHER), "without")], 1),
        ([(f"{SITE}/news/", "chart")], 0),
        ([("https://tradingview.com.example/chart/Other999/", "chart")], 0),
    ],
    ids=["none", "crashed", "hung", "no chart on it", "another page of the site", "another site"],
)
def test_without_a_chart_tab_that_answers_nothing_is_opened(scene, short_wait, tabs, chart_pages):
    for url, page in tabs:
        scene.window.add(url, page=page)
    detail = {"opened": False, "tabs": 0, "chartPages": chart_pages, "waitedSec": 0.0}
    assert scene.reopen() == ("CHART_TAB_NOT_FOUND", detail)
    assert [name for _, name, _ in scene.window.scripts] == ["alive"] * chart_pages


def test_a_layout_that_replaces_the_chart_it_was_asked_from_is_no_success(scene):
    # Not what TradingView Desktop does; should a later version do it, no more charts are to be lost.
    borrowed = scene.window.add(chart_url(OTHER))
    scene.window.when_opened = lambda url: borrowed.show(url, page="chart")
    detail = {"opened": True, "tabs": 1, "chartPages": 1, "waitedSec": 1.0}
    assert scene.reopen() == ("TV_INTERNALS_CHANGED", detail)


@pytest.mark.parametrize("lost", ["crashed", "closed"])
def test_a_tab_lost_just_before_the_request_is_passed_over(scene, lost):
    spare = scene.window.add(chart_url("Spare001"))
    first = scene.window.add(chart_url(OTHER))

    def lose(target):
        if target is first and lost == "crashed":
            first.show(CRASHED)
        elif target is first:
            scene.window.targets.remove(first)

    scene.window.when_asked = lose
    code, report = scene.reopen()
    assert (code, report["waitedSec"]) == ("ok", 2.0)
    assert scene.window.ran(spare) == ["alive", "open"]
    assert len(scene.window.opened) == 1


def test_a_request_every_page_declined_opened_nothing(scene):
    scene.window.add(chart_url(OTHER))
    scene.window.when_asked = lambda target: target.show(CRASHED)
    detail = {"opened": False, "tabs": 0, "chartPages": 0, "waitedSec": 0.0}
    assert scene.reopen() == ("CHART_TAB_NOT_FOUND", detail)


NO_ANSWER = {
    "connection lost": CUT_OFF,
    "script error": {"result": {"result": {}, "exceptionDetails": {"text": "Uncaught Error: made up"}}},
    "page gone": {"error": {"code": -32000, "message": "Inspected target navigated or closed"}},
}


@pytest.mark.parametrize("appears", [True, False])
@pytest.mark.parametrize("reply", NO_ANSWER.values(), ids=NO_ANSWER)
def test_a_request_without_an_answer_is_settled_by_the_tab_list_and_never_repeated(scene, reply, appears):
    scene.window.add(chart_url("Spare001"))
    scene.window.add(chart_url(OTHER))
    scene.window.open_reply = reply
    if not appears:
        scene.window.when_opened = lambda url: None
    code, report = scene.reopen()
    assert (code, report["opened"]) == ("ok" if appears else "LAYOUT_NOT_FOUND", True)
    assert len(scene.window.opened) == 1


def test_a_live_tab_is_found_however_long_the_ones_before_it_take(scene):
    live = scene.window.add(chart_url(OTHER))
    for number in range(4):
        scene.window.add(chart_url(f"Slow000{number}"), page="without")

    def slow(target):
        scene.clock.now += 15 if target.page == "without" else 0

    scene.window.when_asked = slow
    assert scene.reopen()[0] == "ok"
    assert scene.window.ran(live) == ["alive", "open"]


@pytest.mark.parametrize(
    "pids, holders, code",
    [
        ([], [], "TV_NOT_RUNNING"),
        ([], [(99, "127.0.0.1")], "PORT_IN_USE"),
        ([PID], [], "TV_ALREADY_RUNNING"),
        ([PID], [(PID, "*")], "CDP_NOT_LOCAL"),
    ],
    ids=["not running", "port held by another program", "opened without the port", "port beyond loopback"],
)
def test_a_tradingview_it_cannot_reach_is_reported_and_never_started(scene, monkeypatch, pids, holders, code):
    monkeypatch.setattr(desktop, "running_pids", lambda process_name="TradingView": pids)
    monkeypatch.setattr(desktop, "listeners", lambda port: holders)
    assert scene.reopen() == (code, NOTHING_READ)
    assert scene.window.requests == []


def test_a_running_batch_is_left_alone(scene):
    with BatchLock(scene.root):
        assert scene.reopen() == ("BATCH_LOCKED", NOTHING_READ)
    assert scene.window.requests == []


def test_no_batch_can_start_while_the_tab_opens(scene):
    held = []
    scene.window.add(chart_url(OTHER))
    scene.window.when_opened = lambda url: held.append(lock_is_held(scene.root)) or scene.window.add(url)
    assert scene.reopen()[0] == "ok"
    assert (held, lock_is_held(scene.root)) == ([True], False)


def test_a_capture_under_another_output_root_is_left_alone(scene):
    with store.DesktopLock(scene.config.debug_port):
        assert scene.reopen() == ("BATCH_LOCKED", NOTHING_READ)
    assert scene.window.requests == []


def test_no_capture_under_another_output_root_can_start_while_the_tab_opens(scene):
    port, held = scene.config.debug_port, []
    scene.window.add(chart_url(OTHER))
    scene.window.when_opened = lambda url: held.append(store.desktop_is_busy(port)) or scene.window.add(url)
    assert scene.reopen()[0] == "ok"
    assert (held, store.desktop_is_busy(port)) == ([True], False)


@pytest.mark.parametrize("layout", ["", "abc", "x" * 33, "../AbCd", "AbCd1234/", "AbCd 123", "AbCd1234\n"])
def test_a_malformed_layout_is_refused_before_anything_is_touched(scene, layout):
    assert scene.reopen(layout) == ("INVALID_ARGUMENT", NOTHING_READ)
    assert (scene.window.requests, list(scene.root.iterdir())) == ([], [])


UNREADABLE = [(500, "busy"), (200, "not JSON"), (200, '{"error": "changed"}'), (200, CUT_OFF)]


@pytest.mark.parametrize("answer", UNREADABLE, ids=["an error", "not JSON", "not a list", "cut off"])
@pytest.mark.parametrize("reads_before", [0, 1])
def test_without_a_readable_tab_list_nothing_is_opened(scene, answer, reads_before):
    scene.window.add(chart_url(OTHER))
    scene.window.list_answers = [None] * reads_before + [answer]
    assert scene.reopen() == ("CDP_ERROR", NOTHING_READ)
    assert scene.window.opened == []


def test_a_tab_list_that_fails_after_the_request_is_read_again(scene):
    scene.window.add(chart_url(OTHER))

    def busy(url):
        scene.window.add(url)
        scene.window.list_answers = list(UNREADABLE)

    scene.window.when_opened = busy
    report = {"state": "opened", "opened": True, "tabs": 1, "chartPages": 2, "waitedSec": 6.0}
    assert scene.reopen() == ("ok", report)


def test_a_tradingview_quit_after_the_request_is_not_found_and_says_a_tab_was_opened(scene):
    scene.window.add(chart_url(OTHER))
    scene.window.when_opened = lambda url: scene.clock.at(1, scene.window.quit)
    detail = {"opened": True, "tabs": None, "chartPages": None, "waitedSec": 60.0}
    assert scene.reopen() == ("LAYOUT_NOT_FOUND", detail)
    assert "the list of tabs cannot be read" in scene.said


def test_the_command_prints_the_report_with_exit_code_0_and_errors_with_2(
    scene, tmp_path, monkeypatch, capsys
):
    config = write_config(tmp_path, scene.root, debug_port=scene.window.port)
    monkeypatch.setenv("TRADINGVIEW_CAPTURE_CONFIG", str(config))
    scene.window.add(chart_url(LAYOUT))
    assert main(["reopen-layout", "--layout", LAYOUT]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report.pop("waitedSec") >= 0
    assert report == {"state": "alreadyOpen", "opened": False, "tabs": 1, "chartPages": 1}
    scene.window.add(chart_url(LAYOUT))
    assert main(["reopen-layout", "--layout", LAYOUT]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert (error["code"], error["detail"]["tabs"]) == ("LAYOUT_NOT_UNIQUE", 2)
