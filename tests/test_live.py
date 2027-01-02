"""End-to-end check against a logged-in TradingView Desktop.

Local only; the private inputs come from the environment."""

import os
from pathlib import Path

import pytest

from tradingview_capture_mcp import desktop, store
from tradingview_capture_mcp.capture import CaptureRequest, run_capture
from tradingview_capture_mcp.config import load_config
from tradingview_capture_mcp.driver import RealDesktop
from tradingview_capture_mcp.errors import CaptureError
from tradingview_capture_mcp.store import read_json, safe_name
from tradingview_capture_mcp.validation import same_symbol

pytestmark = pytest.mark.live


def _env(name):
    value = os.environ.get(name)
    if not value:
        pytest.skip(f"{name} is not set")
    return value


def _capture_live(name, **changes):
    if os.environ.get("TRADINGVIEW_CAPTURE_LIVE") != "1":
        pytest.skip("set TRADINGVIEW_CAPTURE_LIVE=1 to run against TradingView Desktop")
    config = load_config()
    layout = _env("TRADINGVIEW_CAPTURE_LIVE_LAYOUT")
    symbol = _env("TRADINGVIEW_CAPTURE_LIVE_SYMBOL")
    studies = tuple(s for s in os.environ.get("TRADINGVIEW_CAPTURE_LIVE_STUDIES", "").split(",") if s)
    out = Path(_env("TRADINGVIEW_CAPTURE_LIVE_PARENT")) / f"{name}-{os.getpid()}"
    request = CaptureRequest(
        layout=layout,
        symbols=(symbol,),
        timeframe="1D",
        output_dir=str(out),
        required_studies=studies,
        **changes,
    )
    summary = run_capture(
        request, config, job_id="f" * 32, desktop=RealDesktop(config, layout), pid=os.getpid()
    )
    assert summary["state"] == "finished", summary
    assert summary["totals"]["succeeded"] == 1, summary
    folder = out / "raw" / safe_name(symbol)
    data = read_json(folder / "data.json")
    assert same_symbol(data["identity"]["symbol"], symbol)  # the chart may show a delayed-feed name
    assert any(study["tables"] for study in data["studies"])
    assert (folder / "chart.csv").read_text(encoding="utf-8").startswith("time,open,high,low,close")
    return folder, data


def test_a_live_test_takes_the_real_desktop_lock(desktop_locks):
    """Needs no TradingView Desktop: the lock a live capture takes must be the one every other capture on this
    machine takes, not a test's temporary one."""
    assert desktop_locks == store.user_home() / ".config" / "tradingview-capture-mcp" / "locks"
    assert store.DESKTOP_LOCKS == desktop_locks


def test_capture_one_symbol_end_to_end():
    folder, _ = _capture_live("live")
    assert "history" not in read_json(folder / "capture.json")


def test_capture_one_symbol_with_history():
    """Daily bars back to TRADINGVIEW_CAPTURE_LIVE_HISTORY_FROM (YYYY-MM-DD), or as far as there are any."""
    history_from = _env("TRADINGVIEW_CAPTURE_LIVE_HISTORY_FROM")
    folder, data = _capture_live("live-history", history_from=history_from)
    history = read_json(folder / "capture.json")["history"]
    assert history["reached"] or history["endOfData"], history
    assert history["barsCount"] == data["identity"]["barsCount"] > history["barsBefore"], history
    rows = (folder / "chart.csv").read_text(encoding="utf-8").splitlines()[1:]
    assert len(rows) == history["barsCount"]
    assert int(rows[0].split(",")[0]) == history["firstBarTime"]


def test_capture_uses_an_open_tradingview_and_leaves_it_running():
    """TradingView Desktop runs with the port (tradingview-capture open): the batch uses it as it is."""
    if os.environ.get("TRADINGVIEW_CAPTURE_LIVE") != "1":
        pytest.skip("set TRADINGVIEW_CAPTURE_LIVE=1 to run against TradingView Desktop")
    try:
        pid = desktop.attachable(load_config())
    except CaptureError as exc:
        pytest.skip(f"TradingView Desktop cannot be used as it is: {exc.code}")
    if pid is None:
        pytest.skip("open TradingView Desktop with `tradingview-capture open` first")
    folder, _ = _capture_live("live-attached")
    manifest = read_json(folder.parent.parent / "capture-manifest.json")
    assert (manifest["desktop"]["launched"], manifest["desktop"]["leftOpen"]) == (False, True)
    assert desktop.attachable(load_config()) == pid  # the same TradingView Desktop still runs
