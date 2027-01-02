"""Open the caller's layout in a new tab when no TradingView Desktop tab shows it.

A tab that shows a chart is asked to open the layout as a link on it would. No tab is navigated, reloaded or
closed, and TradingView Desktop is neither started nor quit."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from http.client import HTTPException
from typing import Any
from urllib.parse import urlsplit

from . import cdp, desktop, page
from .config import Config
from .errors import (
    CDP_ERROR,
    CHART_TAB_NOT_FOUND,
    LAYOUT_NOT_FOUND,
    LAYOUT_NOT_UNIQUE,
    TV_INTERNALS_CHANGED,
    TV_NOT_RUNNING,
    CaptureError,
)
from .store import BatchLock, DesktopLock
from .validation import check_layout

ASK_TIMEOUT = 10.0  # for one tab to answer; a frozen one stays in the target list and never does
OPEN_TIMEOUT = 60.0  # for the new tab to show the layout, as long as a capture waits for its tab
POLL_INTERVAL = 1.0


def reopen_layout(
    config: Config,
    layout: str,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Make sure one tab shows the layout: leave it alone when one does, otherwise open it once in a new tab.

    The result and every error carry the same counts, and none names the layout, a tab or a process."""
    run = _Reopen(config, layout, sleep, clock)
    try:
        check_layout(layout)
        # No capture runs, or starts, while a tab is being opened: not under this output root, and not from
        # another config file on the same desktop.
        with DesktopLock(config.debug_port), BatchLock(config.output_root):
            state = run.run()
    except CaptureError as exc:
        raise CaptureError(exc.code, exc.message, run.counts()) from None
    return {"state": state, **run.counts()}


class _Reopen:
    def __init__(
        self, config: Config, layout: str, sleep: Callable[[float], None], clock: Callable[[], float]
    ) -> None:
        self._config, self._layout, self._sleep, self._clock = config, layout, sleep, clock
        self._started = clock()
        self._opened = False
        # Tabs with the layout and tabs with any chart at the last read; None when it could not be read.
        self._tabs: int | None = None
        self._chart_pages: int | None = None

    def counts(self) -> dict[str, Any]:
        return {
            "opened": self._opened,
            "tabs": self._tabs,
            "chartPages": self._chart_pages,
            "waitedSec": round(self._clock() - self._started, 1),
        }

    def run(self) -> str:
        if desktop.attachable(self._config) is None:
            raise CaptureError(
                TV_NOT_RUNNING,
                "TradingView Desktop is not running and this command does not start it; open it with "
                "`tradingview-capture open`, give its tabs a minute to come back, and use this command "
                "only if none of them shows the layout then",
            )
        shown, charts = self._read()
        if shown:
            return "alreadyOpen"
        for tab in charts:
            if not self._shows_chart(tab):
                continue
            if self._read()[0]:  # the user opened the layout meanwhile
                return "alreadyOpen"
            if self._open_from(tab):
                return self._wait(tab)
        raise CaptureError(
            CHART_TAB_NOT_FOUND,
            "no tab shows this layout, and no chart tab answers to open it from; ask the user to open any "
            "chart in TradingView Desktop, then try again",
        )

    def _read(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The tab that shows the layout, if any, and all chart tabs, as listed now."""
        self._tabs = self._chart_pages = None
        try:
            targets = cdp.http_json(self._config.debug_port, "/json/list")
        except (OSError, ValueError, HTTPException):
            targets = None
        if not isinstance(targets, list):
            raise CaptureError(CDP_ERROR, "TradingView Desktop did not give its list of tabs; try again")
        shown = cdp.layout_pages(targets, self._layout)
        charts = [target for target in targets if _is_chart(target)]
        self._tabs, self._chart_pages = len(shown), len(charts)
        if len(shown) > 1:
            raise CaptureError(
                LAYOUT_NOT_UNIQUE, "more than one tab shows this layout; ask the user to close all but one"
            )
        return shown, charts

    def _shows_chart(self, tab: dict[str, Any], *, loaded: bool = False) -> bool:
        """Whether the tab's page answers and has TradingView's chart API; `loaded`: with a symbol on it."""
        try:
            with cdp.CdpSession(tab["webSocketDebuggerUrl"], open_timeout=ASK_TIMEOUT) as session:
                state = session.evaluate(page.build("alive"), timeout=ASK_TIMEOUT)
        except CaptureError:
            return False
        if not isinstance(state, dict) or state.get("api") != "object":
            return False
        return bool(state.get("symbol")) or not loaded

    def _open_from(self, tab: dict[str, Any]) -> bool:
        """Have the tab's page open the layout in a new tab; False only when it certainly did not."""
        try:
            session = cdp.CdpSession(tab["webSocketDebuggerUrl"], open_timeout=ASK_TIMEOUT)
        except CaptureError:
            return False  # the tab is gone; nothing was sent to it
        answer = None
        with session, contextlib.suppress(CaptureError):
            script = page.build("open_layout", {"layout": self._layout})
            answer = session.evaluate(script, timeout=ASK_TIMEOUT, user_gesture=True)
        # A lost answer counts as opened: the tab list will tell, and asking again could open a second tab.
        self._opened = answer != {"requested": False}
        return self._opened

    def _wait(self, asked: dict[str, Any]) -> str:
        """Until exactly one tab shows the layout, with its chart loaded unless the time runs out."""
        give_up = self._clock() + OPEN_TIMEOUT
        loaded = False
        while True:
            self._sleep(POLL_INTERVAL)
            late = self._clock() >= give_up
            shown: list[dict[str, Any]] = []
            try:
                shown, _ = self._read()
            except CaptureError as exc:
                if exc.code != CDP_ERROR:
                    raise
            if shown and shown[0].get("id") == asked.get("id"):
                raise CaptureError(
                    TV_INTERNALS_CHANGED,
                    "the layout is now in the tab it was asked from, not in a new one; unless someone just "
                    "switched that tab to it, do not use this command with this TradingView Desktop version",
                )
            if shown and (loaded or late):
                return "opened" if loaded else "openedNotLoaded"
            if late:
                found = "the list of tabs cannot be read" if self._tabs is None else "no tab shows it"
                raise CaptureError(
                    LAYOUT_NOT_FOUND,
                    f"a chart tab was asked to open the layout in a new tab, but {OPEN_TIMEOUT:g}s later "
                    f"{found}; check that TradingView Desktop is still open and online, and that the layout "
                    "ID is right and belongs to this account",
                )
            # The address is listed before the page behind it has loaded, and gives way to an error page when
            # that fails, so the chart has to answer too. The tabs are then counted once more.
            loaded = bool(shown) and self._shows_chart(shown[0], loaded=True)


def _is_chart(target: dict[str, Any]) -> bool:
    address = urlsplit(str(target.get("url", "")))
    on_site = address.scheme == "https" and f".{address.hostname}".endswith(".tradingview.com")
    return target.get("type") == "page" and on_site and f"{address.path}/".startswith("/chart/")
