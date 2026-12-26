"""A made-up TradingView Desktop window behind a DevTools port.

It has the shape of the real one (TradingView Desktop 3.5.1, an Electron app): one loopback port answers the
target list over HTTP and every page over a WebSocket of its own; the list mixes the app's own pages, blank
pages that never answer, workers and error pages with the chart tabs, the most recently used first; a link to
the site opens in a new tab of the same window. All names, IDs and layouts are invented."""

import itertools
import json
import re
import threading
from http import HTTPStatus
from urllib.parse import urlencode, urlsplit

from websockets.sync.server import serve

SITE = "https://www.tradingview.com"
# TradingView Desktop's own pages come from inside the app; they are page targets too.
APP = "file:///Applications/TradingView.app/Contents/Resources/app.asar/app"
CUT_OFF = object()  # an answer whose connection ends before all of it came, as when the app quits
_IDS = itertools.count(0xA1)


def chart_url(layout):
    return f"{SITE}/chart/{layout}/"


def error_url(**why):
    """The page TradingView Desktop puts in a tab that crashed or whose address did not load. Its own address
    says why, never what the tab was showing."""
    return f"{APP}/error-view/index.html?{urlencode({'rendererInitialData': json.dumps(why)})}"


class Target:
    """One entry of the target list. `page` is how its JavaScript answers: as a "chart", as a chart still
    "loading" its symbol, as a page "without" the chart API (an error page, or one that has only begun to
    load), or never ("hung")."""

    def __init__(self, url, *, page="chart", kind="page", title="AAAUSDT 1.5 Made-up layout"):
        self.id = f"{next(_IDS):032X}"
        self.url, self.page, self.kind, self.title = url, page, kind, title

    def show(self, url, page="without"):
        self.url, self.page = url, page

    def listed(self, port):
        address = f"127.0.0.1:{port}/devtools/page/{self.id}"
        return {
            "description": "",
            "devtoolsFrontendUrl": f"devtools://devtools/bundled/inspector.html?ws={address}",
            "id": self.id,
            "title": self.title,
            "type": self.kind,
            "url": self.url,
            "webSocketDebuggerUrl": f"ws://{address}",
        }


class FakeWindow:
    def __init__(self):
        self.targets = [
            Target(f"{APP}/window/index.html", page="without", title="TradingView"),
            Target("about:blank", page="hung", title=""),
            Target(f"{SITE}/service-worker.js", kind="service_worker", title="Service Worker"),
        ]
        self.requests = []  # every path asked for on the port, page connections included
        self.scripts = []  # (target, "alive" or "open", the Runtime.evaluate parameters)
        self.opened = []  # every address a page asked to open in a new tab
        self.list_answers = []  # (status, body) for the next reads of the list; None gives the real one
        self.when_asked = lambda target: None  # runs before a page answers whether it shows a chart
        self.when_opened = self.add  # what the app does with an address a page opens
        self.open_reply = None  # what an open request gets instead of its answer; CUT_OFF for nothing
        self._server = serve(self._page, "127.0.0.1", 0, process_request=self._http)
        self.port = self._server.socket.getsockname()[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.quit()

    def quit(self):
        """The app quits: nothing listens on the port any more."""
        self._server.shutdown()
        self._thread.join(timeout=5)

    def add(self, url, page="chart"):
        """A new tab; like the real list, the one used last comes first."""
        self.targets.insert(0, Target(url, page=page))
        return self.targets[0]

    def tabs(self):
        return [(target.id, target.url) for target in self.targets]

    def ran(self, target):
        """The scripts a target's page was sent, in order."""
        return [name for asked, name, _ in self.scripts if asked is target]

    def _http(self, connection, request):
        self.requests.append(request.path)
        if request.path.startswith("/devtools/page/"):
            if self._target(request.path) is not None:
                return None  # go on with the WebSocket handshake
            return connection.respond(HTTPStatus.INTERNAL_SERVER_ERROR, "No such target id")
        if request.path != "/json/list":
            return connection.respond(HTTPStatus.NOT_FOUND, "Unknown command")
        listed = json.dumps([target.listed(self.port) for target in self.targets])
        answer = self.list_answers.pop(0) if self.list_answers else None
        status, body = answer or (HTTPStatus.OK, listed)
        length = len(listed if body is CUT_OFF else body)
        response = connection.respond(status, listed[:100] if body is CUT_OFF else body)
        headers = {"Content-Type": "application/json; charset=UTF-8", "Content-Length": str(length)}
        for name, value in headers.items():
            del response.headers[name]
            response.headers[name] = value
        return response

    def _target(self, path):
        return next((t for t in self.targets if t.id == path.rsplit("/", 1)[1]), None)

    def _page(self, connection):
        target = self._target(connection.request.path)
        for raw in connection:
            message = json.loads(raw)
            if message["method"] != "Runtime.evaluate":
                error = {"code": -32601, "message": f"'{message['method']}' wasn't found"}
                connection.send(json.dumps({"id": message["id"], "error": error}))
                continue
            opens = "window.open(" in message["params"]["expression"]
            self.scripts.append((target, "open" if opens else "alive", message["params"]))
            if target.page == "hung":
                continue
            value = self._open(target, message["params"]) if opens else self._alive(target)
            reply = {"result": {"result": {"type": "object", "value": value}}}
            if opens and self.open_reply is not None:
                reply = self.open_reply
            if reply is CUT_OFF:
                return
            connection.send(json.dumps({"id": message["id"], **reply}))

    # What the two scripts give on this page; tests/js/page.test.mjs runs the scripts themselves.

    def _alive(self, target):
        answer = {
            "chart": {"api": "object", "symbol": "BINANCE:AAAUSDT.P"},
            "loading": {"api": "object", "symbol": None},
            "without": {"api": "undefined", "symbol": None},
        }[target.page]
        self.when_asked(target)
        return answer

    def _open(self, target, params):
        site = urlsplit(target.url)
        if site.scheme != "https" or not f".{site.hostname}".endswith(".tradingview.com"):
            return {"requested": False}
        arguments = json.loads(re.search(r"^const ARGS = (.*);$", params["expression"], re.M).group(1))
        address = f"{site.scheme}://{site.netloc}/chart/{arguments['layout']}/"
        self.opened.append(address)
        self.when_opened(address)
        return {"requested": True}
