"""The hard rules in AGENTS.md, checked on the source so a change that breaks one fails before review."""

import re
from importlib import resources
from pathlib import Path

import pytest

from tradingview_capture_mcp import page

SOURCE = Path(__file__).resolve().parents[1] / "src" / "tradingview_capture_mcp"
# The only scripts that may change the chart: symbol and resolution, and loading older bars.
CHANGES_ALLOWED = {"switch": ("setSymbol", "setResolution"), "history": ("requestMoreData",)}
CHART_CHANGES = tuple(name for names in CHANGES_ALLOWED.values() for name in names)
# Chart API calls that would change what the user sees or keeps: studies, drawings, view, panes, properties.
FORBIDDEN_CALLS = (
    "createStudy",
    "createShape",
    "createMultipointShape",
    "removeEntity",
    "removeAllShapes",
    "removeAllStudies",
    "setVisibleRange",
    "setChartType",
    "setTimezone",
    "setAllPanesHeight",
    "setMaximized",
    "setHeight",
    "collapse",
    "executeActionById",
    "applyOverrides",
    "setProperties",
    "setInputValues",
    "setVisible",
    "showWidget",
    "scrollToRealtime",
    "zoomToBarsRange",
)
# Page features the export never needs: UI events, network, storage, cookies and code from strings.
FORBIDDEN_PAGE = (
    ".click(",
    "dispatchEvent",
    "fetch(",
    "XMLHttpRequest",
    "WebSocket",
    "sendBeacon",
    "window.open",
    "eval(",
    "new Function",
    "localStorage",
    "sessionStorage",
    "indexedDB",
    "document.cookie",
)
# The one exception, for the reopen-layout command: this script opens the layout in a new tab.
PAGE_ALLOWED = {"open_layout": ("window.open",)}
# All the scripts use of the page's window; the one that opens a tab also reads which site it is on.
WINDOW_USES = ("TradingViewApi", "devicePixelRatio")
WINDOW_ALLOWED = {"open_layout": ("location", "open")}
# Other names for the window and what else could open a tab, or take one to another page or close it.
OTHER_WAYS = re.compile(
    r"\b(?:this|self|top|parent|frames|opener|globalThis|document|ownerDocument|defaultView)\b"
    r"|\b(?:navigation|history)\b"
    r"|(?<![\w.'\"])location\b(?!\s*:)"
    r"|(?<![\w.'\"])(?:open|close)\b\s*(?:\?\.\s*)?(?:\(|\.?(?:call|apply|bind)\b)"
)


def _script(name: str) -> str:
    folder = resources.files("tradingview_capture_mcp").joinpath("page")
    return folder.joinpath(f"{name}.js").read_text(encoding="utf-8")


def _code(text: str) -> str:
    """The script without its comments, which may name what it must not do."""
    return re.sub(r"(?m)(?:^|(?<=\s))//.*", "", text)  # not the // of an address in a string


def _calls(code: str, names: tuple[str, ...]) -> list[str]:
    """The names the code calls; checking that a method exists (typeof chart.setSymbol) is not a call."""
    return [name for name in names if re.search(rf"\b{re.escape(name)}\s*(?:\?\.\s*)?\(", code)]


def _beyond_the_chart(name: str, code: str) -> list[str]:
    """What the script uses of the page's window beyond what it may, by whatever name."""
    allowed = (*WINDOW_USES, *WINDOW_ALLOWED.get(name, ()))
    members = re.findall(r"\bwindow\b\.?(\w*)", code)
    return [member or "window" for member in members if member not in allowed] + OTHER_WAYS.findall(code)


@pytest.mark.parametrize("name", [*page.SCRIPTS, "common"])
def test_page_scripts_change_nothing_but_symbol_resolution_and_history(name):
    code = _code(_script(name))
    allowed = CHANGES_ALLOWED.get(name, ())
    called = _calls(code, (*CHART_CHANGES, *FORBIDDEN_CALLS))
    assert [call for call in called if call not in allowed] == []
    assert [token for token in FORBIDDEN_PAGE if token in code] == list(PAGE_ALLOWED.get(name, ()))
    assert _beyond_the_chart(name, code) == []


def _modules_with(text: str) -> set[str]:
    return {path.name for path in SOURCE.rglob("*.py") if text in path.read_text(encoding="utf-8")}


def test_one_script_opens_a_tab_in_one_place_and_takes_only_the_layout():
    scripts = {path.stem: _code(path.read_text(encoding="utf-8")) for path in (SOURCE / "page").glob("*.js")}
    assert [name for name, code in scripts.items() if _calls(code, ("open",))] == ["open_layout"]
    code = scripts["open_layout"]
    # Named once and called there, so not twice, nor under another name; the address is read, never set.
    assert re.findall(r"\bopen\b", code) == ["open"]
    reads = ["location.protocol", "location.hostname", "location.origin"]
    assert re.findall(r"\blocation\b[.\w]*", code) == reads
    assert re.findall(r"\bARGS\b[.\w]*", code) == ["ARGS.layout"]


def test_only_the_reopen_layout_command_runs_the_script_that_opens_a_tab():
    assert _modules_with('"open_layout"') == {"page.py", "reopen.py"}
    assert _modules_with("user_gesture=True") == {"reopen.py"}
    assert _modules_with("reopen_layout") == {"reopen.py", "cli.py"}


def test_the_scope_check_sees_a_forbidden_call():
    assert _calls(_code("chart.showWidget('backtesting');"), FORBIDDEN_CALLS) == ["showWidget"]
    assert _calls(_code("pane.collapse();"), FORBIDDEN_CALLS) == ["collapse"]
    assert _calls(_code("typeof chart.setSymbol === 'function'"), CHART_CHANGES) == []
    assert _calls(_code("// never createStudy() here"), FORBIDDEN_CALLS) == []
    assert _calls(_code("get('https://x'); chart.createStudy(); // why"), FORBIDDEN_CALLS) == ["createStudy"]
    assert _calls(_code("chart.createStudy?.()"), FORBIDDEN_CALLS) == ["createStudy"]


@pytest.mark.parametrize(
    "code",
    [
        "window.location = url",
        "window['location'] = url",
        "const page = window; page.location = url",
        "location.href = url",
        "location['href'] = url",
        "location.reload()",
        "this.location = url",
        "frames.location = url",
        "document.location = url",
        "document.forms[0].submit()",
        "canvas.ownerDocument.location = url",
        "canvas.ownerDocument.defaultView.location = url",
        "navigation.navigate(url)",
        "history.back()",
        "window.close()",
        "self.close()",
        "close()",
        "close?.()",
        "window.open(url)",
        "window['open'](url)",
        "this['open'](url)",
        "const { open } = window",
        "open(url)",
        "open?.(url)",
        "open.call(null, url)",
        "open.apply(null, [url])",
        "open.bind(null)(url)",
    ],
)
def test_the_scope_check_sees_a_way_to_leave_close_or_open_a_tab(code):
    assert _beyond_the_chart("alive", _code(code)) != []


def test_the_scope_check_leaves_the_chart_api_and_prices_alone():
    code = """
      const chart = window.TradingViewApi.activeChart();
      const mark = { location: live.location === undefined ? null : live.location };
      const columns = ['open', 'close', 'location'];
      if (open && open[2] === color) open[1] = num(bar.close);
      const range = close.at(-1) - open?.at(0);
    """
    assert _beyond_the_chart("extract", _code(code)) == []


def test_no_process_is_stopped_by_name():
    for path in SOURCE.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\b(pkill|killall)\b", text), path


def test_the_devtools_client_only_evaluates_the_fixed_page_scripts():
    methods = set()
    for path in SOURCE.rglob("*.py"):
        methods |= set(re.findall(r"\.call\(\s*\"([^\"]+)\"", path.read_text(encoding="utf-8")))
    assert methods == {"Runtime.evaluate"}


def test_the_debugging_port_is_never_offered_beyond_loopback():
    # Chromium binds DevTools to 127.0.0.1 unless told otherwise; nothing here may tell it otherwise.
    for path in SOURCE.rglob("*.py"):
        assert "--remote-debugging-address" not in path.read_text(encoding="utf-8"), path
