"""Run one capture batch: switch, wait, extract, screenshot and write every symbol."""

from __future__ import annotations

import base64
import binascii
import contextlib
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import TOOL_NAME, __version__
from .config import Config
from .diagnostics import wait_for_internals
from .driver import ChartDriver, DesktopControl, DesktopInfo
from .errors import (
    CDP_ERROR,
    INTERNAL_ERROR,
    INTERRUPTED,
    INVALID_ARGUMENT,
    NOT_FOUND,
    NOT_READY_TIMEOUT,
    OUTPUT_EXISTS,
    RESOLUTION_REFUSED,
    STUDY_HIDDEN,
    STUDY_MISSING,
    SYMBOL_NOT_FOUND,
    TV_INTERNALS_CHANGED,
    CaptureError,
)
from .history import HistoryLoad, HistoryState, load_history
from .images import png_size
from .readiness import ReadySnapshot, judge, normalize_resolution, wait_until_ready
from .store import (
    JOBS_DIR,
    BatchLock,
    DesktopLock,
    dumps_json,
    ensure_dir,
    make_dir_new,
    read_json,
    replace_json,
    resolve_inside_root,
    safe_name,
    sha256_bytes,
    stamp,
    write_json_new,
    write_new,
)
from .validation import SYMBOL_RE, TIMEFRAME_RE, check_layout, history_from_time, same_symbol

CAPTURE_METHOD = "CDP_DESKTOP"
PNG_SOURCE = "TradingViewApi.takeClientScreenshot"
CSV_SOURCE = "generated from the chart series in the column order of TradingView's own export"
MAX_SYMBOLS = 500
MAX_RESWITCHES = 3
# A chart that says no to another resolution is asked this often, this many seconds apart, before the no
# counts. A chart still loading says no for a moment; so does one showing a symbol whose exchange gives this
# account no intraday data, until the next symbol is up.
RESOLUTION_ASKS = 4
RESOLUTION_PAUSE = 2.0
# Resolutions every symbol has on every account. A chart that said no is asked for one of them: a tab
# that takes it is fine, so the no was about the symbol; a tab that says no to that as well is stuck.
PLAIN_RESOLUTIONS = ("1W", "1D", "1M")


@dataclass(frozen=True)
class CaptureRequest:
    layout: str
    symbols: tuple[str, ...]
    timeframe: str
    output_dir: str
    required_studies: tuple[str, ...] = ()
    ready_timeout_sec: float = 60.0
    retry_failed: bool = False
    # YYYY-MM-DD: load the chart's history back to 00:00 UTC on this date before each symbol is read.
    history_from: str | None = None

    def to_dict(self) -> dict[str, Any]:
        raw = {
            "layout": self.layout,
            "symbols": list(self.symbols),
            "timeframe": self.timeframe,
            "output_dir": self.output_dir,
            "required_studies": list(self.required_studies),
            "ready_timeout_sec": self.ready_timeout_sec,
            "retry_failed": self.retry_failed,
        }
        if self.history_from is not None:  # without it, batch.json keeps the shape it had before 0.3.0
            raw["history_from"] = self.history_from
        return raw

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CaptureRequest:
        try:
            return cls(
                layout=str(raw["layout"]),
                symbols=tuple(str(s) for s in raw["symbols"]),
                timeframe=str(raw["timeframe"]),
                output_dir=str(raw["output_dir"]),
                required_studies=tuple(str(s) for s in raw.get("required_studies") or ()),
                ready_timeout_sec=float(raw.get("ready_timeout_sec", 60.0)),
                retry_failed=bool(raw.get("retry_failed", False)),
                history_from=None if raw.get("history_from") is None else str(raw["history_from"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise CaptureError(INVALID_ARGUMENT, f"invalid capture request: {exc}", {}) from exc


def validate_request(request: CaptureRequest) -> None:
    def bad(message: str, **detail: Any) -> None:
        raise CaptureError(INVALID_ARGUMENT, message, detail)

    check_layout(request.layout)
    if not request.symbols:
        bad("symbols must not be empty")
    if len(request.symbols) > MAX_SYMBOLS:
        bad(f"at most {MAX_SYMBOLS} symbols per batch")
    if len(set(request.symbols)) != len(request.symbols):
        bad("symbols must be unique")
    for code in request.symbols:
        if not SYMBOL_RE.fullmatch(code):
            bad("a symbol must be a TradingView code such as EXCHANGE:TICKER", symbol=code)
    if len({safe_name(code) for code in request.symbols}) != len(request.symbols):
        bad("two symbols map to the same folder name")
    if not TIMEFRAME_RE.fullmatch(request.timeframe):
        bad("timeframe must be a TradingView resolution such as 1D, 240 or 1W", timeframe=request.timeframe)
    if not 5 <= request.ready_timeout_sec <= 600:
        bad("ready_timeout_sec must be between 5 and 600")
    if len(request.required_studies) > 32 or any(not s or len(s) > 128 for s in request.required_studies):
        bad("required_studies must be up to 32 non-empty names")
    if request.history_from is not None:
        history_from_time(request.history_from)


class Progress:
    """The job.json file that status calls read while a batch runs."""

    def __init__(self, path: Path, *, job_id: str, pid: int, output_dir: Path, total: int) -> None:
        self._path = path
        now = stamp()
        self.state: dict[str, Any] = {
            "schemaVersion": 1,
            "jobId": job_id,
            "pid": pid,
            "state": "running",
            "outputDir": str(output_dir),
            "startedAt": now,
            "updatedAt": now,
            "total": total,
            "done": 0,
            "succeeded": 0,
            "failed": 0,
            "current": None,
            "failures": [],
            "desktopVersionChanged": None,
            "error": None,
        }
        replace_json(self._path, self.state)

    def update(self, **fields: Any) -> None:
        self.state.update(fields)
        self.state["updatedAt"] = stamp()
        replace_json(self._path, self.state)

    def record(self, result: dict[str, Any]) -> None:
        self.state["done"] += 1
        if result["status"] == "ok":
            self.state["succeeded"] += 1
        else:
            self.state["failed"] += 1
            self.state["failures"].append({"symbol": result["symbol"], **result["error"]})
        self.update(current=None)


SUCCESS_SUFFIX = ".success.json"


def previous_desktop_version(output_root: Path, exclude: Path) -> str | None:
    """Desktop version of the newest finished batch from this tool under the output root.

    Every batch with at least one capture leaves a success record in the root's jobs folder, wherever the
    batch itself lives; manifests one or two levels down are read too, for batches that left no record."""
    best: tuple[float, str | None] | None = None
    candidates = [
        *((path, False) for path in (output_root / JOBS_DIR).glob(f"*{SUCCESS_SUFFIX}")),
        *((path, True) for path in output_root.glob("*/capture-manifest.json")),
        *((path, True) for path in output_root.glob("*/*/capture-manifest.json")),
    ]
    for path, is_manifest in candidates:
        try:
            record = read_json(path)
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or (record.get("tool") or {}).get("name") != TOOL_NAME:
            continue
        if is_manifest:
            if path.parent == exclude:
                continue
            if record.get("state") != "finished" or (record.get("totals") or {}).get("succeeded", 0) <= 0:
                continue
        elif record.get("outputDir") == str(exclude):
            continue
        finished = float((record.get("finishedAt") or {}).get("unix") or 0)
        if best is None or finished > best[0]:
            best = (finished, (record.get("desktop") or {}).get("version"))
    return best[1] if best else None


def run_capture(
    request: CaptureRequest,
    config: Config,
    *,
    job_id: str,
    desktop: DesktopControl,
    pid: int = 0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    validate_request(request)
    out = resolve_inside_root(config.output_root, request.output_dir)
    with DesktopLock(config.debug_port), BatchLock(config.output_root):
        if request.retry_failed:
            previous, results = _previous_state(out)
            todo = [code for code in request.symbols if results.get(code, {}).get("status") != "ok"]
            if not todo:
                raise CaptureError(
                    NOT_FOUND,
                    "nothing left to retry: every symbol already has a capture",
                    {"output_dir": str(out)},
                )
            ensure_dir(out / "attempts")
            attempt = _next_attempt(out, previous)
            started_at = previous.get("startedAt") or stamp()
        else:
            _refuse_inside_a_batch(config.output_root, out)
            make_dir_new(out)
            ensure_dir(out / "raw")
            ensure_dir(out / "attempts")
            started_at = stamp()
            write_json_new(
                out / "batch.json",
                {
                    "schemaVersion": 1,
                    "tool": {"name": TOOL_NAME, "version": __version__},
                    "jobId": job_id,
                    "startedAt": started_at,
                    "request": request.to_dict(),
                    "symbolsSha256": sha256_bytes("\n".join(request.symbols).encode("utf-8")),
                },
            )
            results, todo, attempt = {}, list(request.symbols), 1
        attempt_dir = out / "attempts" / str(attempt)
        make_dir_new(attempt_dir)
        progress = Progress(out / "job.json", job_id=job_id, pid=pid, output_dir=out, total=len(todo))
        info: DesktopInfo | None = None
        previous_version: str | None = None
        changed: bool | None = None
        stopped: CaptureError | None = None
        interrupted: BaseException | None = None
        startup: dict[str, Any] | None = None
        try:
            info, driver = desktop.start()
            previous_version = previous_desktop_version(config.output_root, exclude=out)
            changed = previous_version is not None and previous_version != info.version
            progress.update(desktopVersionChanged=changed)
            issues, _ = wait_for_internals(
                driver, sleep=sleep, clock=clock, history=request.history_from is not None
            )
            if issues:
                raise CaptureError(
                    TV_INTERNALS_CHANGED, "TradingView's internals changed", {"failedChecks": issues}
                )
            original = startup = _settle_current_chart(driver, request, sleep=sleep, clock=clock)
            try:
                checked = False  # the self-check runs until one symbol has reached extraction
                for code in todo:
                    progress.update(current=code)
                    try:
                        result = capture_symbol(
                            driver,
                            request,
                            out,
                            code,
                            attempt=attempt,
                            attempt_dir=attempt_dir,
                            self_check=not checked,
                            info=info,
                            sleep=sleep,
                            clock=clock,
                        )
                        checked = True
                    except CaptureError as exc:
                        # Before any symbol is captured these say the layout's tab cannot serve this batch:
                        # a study it lacks, internals that changed, a tab that takes no other resolution.
                        # A no to one resolution on a tab that takes another is about the symbol.
                        if not checked and (
                            exc.code in (TV_INTERNALS_CHANGED, STUDY_MISSING, STUDY_HIDDEN)
                            or (exc.code == RESOLUTION_REFUSED and exc.detail.get("tabStuck") is True)
                        ):
                            raise
                        result = {
                            "symbol": code,
                            "safeName": safe_name(code),
                            "status": "failed",
                            "attempt": attempt,
                            "error": exc.to_dict(),
                        }
                    results[code] = result
                    progress.record(result)
            finally:
                _restore(driver, original, request)
        except CaptureError as exc:
            stopped = exc
        except Exception as exc:  # a bug must still leave a manifest and a final job state behind
            stopped = CaptureError(INTERNAL_ERROR, f"{type(exc).__name__}: {exc}", {})
        except BaseException as exc:  # SIGTERM/SIGHUP arrive as SystemExit, Ctrl-C as KeyboardInterrupt
            stopped = CaptureError(INTERRUPTED, f"the batch was interrupted ({type(exc).__name__})", {})
            interrupted = exc
        finally:
            desktop.stop()
        symbols = [
            results.get(code) or {"symbol": code, "safeName": safe_name(code), "status": "pending"}
            for code in request.symbols
        ]
        totals = {
            "requested": len(symbols),
            "succeeded": sum(1 for s in symbols if s["status"] == "ok"),
            "failed": sum(1 for s in symbols if s["status"] == "failed"),
            "pending": sum(1 for s in symbols if s["status"] == "pending"),
        }
        state = "stopped" if stopped else "finished"
        error = stopped.to_dict() if stopped else None
        manifest = {
            "schemaVersion": 1,
            "tool": {"name": TOOL_NAME, "version": __version__},
            "jobId": job_id,
            "state": state,
            "error": error,
            "startedAt": started_at,
            "finishedAt": stamp(),
            "attempts": attempt,
            "layout": request.layout,
            "timeframe": request.timeframe,
            **({"historyFrom": request.history_from} if request.history_from is not None else {}),
            "desktop": {
                "version": info.version if info else None,
                "browser": info.browser if info else None,
                "previousVersion": previous_version,
                # Did this batch start TradingView Desktop, and is it left running for the user?
                "launched": info.launched if info else None,
                "leftOpen": info.left_open if info else None,
            },
            "desktopVersionChanged": changed,
            "startup": startup,
            "totals": totals,
            "symbols": symbols,
        }
        write_json_new(
            attempt_dir / "attempt.json",
            {
                "attempt": attempt,
                "jobId": job_id,
                "symbols": todo,
                "results": [results[c] for c in todo if c in results],
                "error": error,
            },
        )
        if (out / "capture-manifest.json").exists():
            replace_json(out / "capture-manifest.json", manifest)
        else:
            write_json_new(out / "capture-manifest.json", manifest)
        if state == "finished" and totals["succeeded"] > 0 and info is not None:
            _record_success(config.output_root, job_id, attempt, out, manifest["finishedAt"], info.version)
        progress.update(state="failed" if stopped else "finished", current=None, error=error)
        if interrupted is not None:
            raise interrupted
        failures = [
            {"symbol": s["symbol"], "code": s["error"]["code"], "message": s["error"]["message"]}
            for s in symbols
            if s["status"] == "failed"
        ]
        return {
            "jobId": job_id,
            "outputDir": str(out),
            "state": state,
            "totals": totals,
            "failures": failures,
            "desktopVersionChanged": changed,
            "error": error,
        }


def _refuse_inside_a_batch(root: Path, out: Path) -> None:
    """A batch inside another one would be moved with it when the outer one is pruned."""
    real_root = root.resolve()
    for folder in out.parents:
        if folder == real_root or real_root not in folder.parents:
            break
        if (folder / "batch.json").is_file():
            raise CaptureError(
                INVALID_ARGUMENT,
                "output_dir must not be inside another batch; choose a folder next to it",
                {"batch": str(folder)},
            )


def _record_success(
    root: Path, job_id: str, attempt: int, out: Path, finished_at: dict[str, Any], version: str
) -> None:
    """Leave a record the next batch finds however deep this batch sits under the root."""
    folder = root / JOBS_DIR
    ensure_dir(folder)
    try:
        write_json_new(
            folder / f"{job_id}.{attempt}{SUCCESS_SUFFIX}",
            {
                "tool": {"name": TOOL_NAME, "version": __version__},
                "jobId": job_id,
                "attempt": attempt,
                "outputDir": str(out),
                "finishedAt": finished_at,
                "desktop": {"version": version},
            },
        )
    except CaptureError as exc:
        if exc.code != OUTPUT_EXISTS:  # a record for this job and attempt is already there
            raise


def _previous_state(out: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """The last manifest, or, after a crash that left none, what batch.json and the finished folders show."""
    manifest_path = out / "capture-manifest.json"
    if manifest_path.is_file():
        previous = read_json(manifest_path)
        return previous, {s["symbol"]: s for s in previous.get("symbols", [])}
    batch_path = out / "batch.json"
    if not batch_path.is_file():
        raise CaptureError(NOT_FOUND, "no batch at output_dir", {"output_dir": str(out)})
    batch = read_json(batch_path)
    results: dict[str, dict[str, Any]] = {}
    for code in (batch.get("request") or {}).get("symbols", []):
        capture_path = out / "raw" / safe_name(code) / "capture.json"
        if capture_path.is_file():
            results[code] = {
                "symbol": code,
                "safeName": safe_name(code),
                "status": "ok",
                "attempt": read_json(capture_path).get("attempt"),
                "captureSha256": sha256_bytes(capture_path.read_bytes()),
            }
    return {"startedAt": batch.get("startedAt"), "attempts": 0}, results


def _next_attempt(out: Path, previous: dict[str, Any]) -> int:
    """One past every attempt recorded or started, so a killed retry never blocks the next one."""
    started = [int(p.name) for p in (out / "attempts").iterdir() if p.name.isdigit()]
    return max([int(previous.get("attempts") or 0), *started]) + 1


def _settle_current_chart(
    driver: ChartDriver,
    request: CaptureRequest,
    *,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> dict[str, Any]:
    """Wait until the chart TradingView restored at startup has finished loading.

    A switch made while the layout is still loading is undone when the layout's own load completes, and the
    restored symbol can be renamed while it loads (for example to its delayed feed), so this follows whatever
    the chart shows until two reads agree."""
    start = clock()
    previous: ReadySnapshot | None = None
    while True:
        current = ReadySnapshot.from_page(driver.run("ready"))
        verdict = judge(
            target=current.symbol,
            timeframe=current.resolution or request.timeframe,
            current=current,
            previous=previous,
            before_switch=None,
            elapsed=clock() - start,
            required_studies=request.required_studies,
        )
        if current.symbol and verdict.ready:
            return {
                "symbol": current.symbol,
                "resolution": current.resolution,
                "settled": True,
                "reason": None,
            }
        if clock() - start >= request.ready_timeout_sec:
            # A study that never finishes on the restored symbol must not cost the whole batch; carry on
            # from what the chart shows and let the manifest say so.
            return {
                "symbol": current.symbol,
                "resolution": current.resolution,
                "settled": False,
                "reason": verdict.reason,
            }
        previous = current
        sleep(1.0)


def _restore(driver: ChartDriver, original: Any, request: CaptureRequest) -> None:
    """Put the chart back on the symbol and resolution it showed before the batch."""
    if isinstance(original, dict) and original.get("symbol"):
        with contextlib.suppress(CaptureError):
            driver.run(
                "switch",
                {"symbol": original["symbol"], "timeframe": original.get("resolution") or request.timeframe},
                timeout=40.0,
            )


def _switch(
    driver: ChartDriver, code: str, timeframe: str, *, sleep: Callable[[float], None]
) -> dict[str, Any]:
    """Switch the chart to the symbol and resolution, asking again while it says no to the resolution.

    Only the chart's own no counts, and only while it still shows another resolution: a wrong resolution
    without a no stays with the readiness wait. A chart that shows another symbol is the caller's
    SYMBOL_NOT_FOUND, whatever it said about the resolution. A no that outlasts every ask is either the
    tab's or the symbol's, and the error says which (tabStuck): TradingView Desktop 3.5.1 kept saying no
    to every change after two captures had switched one tab at the same time (2026-12-31), and each symbol
    then waited out its readiness timeout."""
    for ask in range(1, RESOLUTION_ASKS + 1):
        switched = driver.run("switch", {"symbol": code, "timeframe": timeframe}, timeout=40.0) or {}
        after = switched.get("after") or {}
        shown = normalize_resolution(str(after.get("resolution") or ""))
        refused = switched.get("resolutionAnswer") is False and shown != timeframe
        if not refused or not same_symbol(str(after.get("symbol") or ""), code, after.get("listedSymbol")):
            return switched
        if ask < RESOLUTION_ASKS:
            sleep(RESOLUTION_PAUSE)
    stuck = _tab_is_stuck(driver, code, shown, timeframe)
    raise CaptureError(
        RESOLUTION_REFUSED,
        "the tab takes no other resolution at all: ask the user to close the layout's tab in TradingView and "
        "open the layout again, then retry; if a fresh tab says the same, leave this symbol out"
        if stuck
        else "the chart takes other resolutions, but not this one for this symbol",
        {"symbol": code, "timeframe": timeframe, "shown": shown, "asks": RESOLUTION_ASKS, "tabStuck": stuck},
    )


def _tab_is_stuck(driver: ChartDriver, code: str, shown: str, timeframe: str) -> bool:
    """Whether the tab that said no to `timeframe` says no to a resolution every symbol has as well.

    A symbol without intraday data for this account is refused 240 on a tab that is fine, and still gets
    a weekly chart; the tab of 2026-12-31 refused every change. The chart may be left on the resolution
    asked for here: the next switch asks for the batch's own again, and the batch puts the original one
    back when it ends."""
    other = next(plain for plain in PLAIN_RESOLUTIONS if plain not in (shown, timeframe))
    probed = driver.run("switch", {"symbol": code, "timeframe": other}, timeout=40.0) or {}
    return normalize_resolution(str((probed.get("after") or {}).get("resolution") or "")) != other


def capture_symbol(
    driver: ChartDriver,
    request: CaptureRequest,
    out: Path,
    code: str,
    *,
    attempt: int,
    attempt_dir: Path,
    self_check: bool,
    info: DesktopInfo,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> dict[str, Any]:
    started_at = stamp()
    # Send the resolution in the form the chart reports (1D, not D) so an unchanged one is not re-set.
    timeframe = normalize_resolution(request.timeframe)
    before = ReadySnapshot.from_page(driver.run("ready"))
    switched = _switch(driver, code, timeframe, sleep=sleep)
    after = switched.get("after") or {}
    if not same_symbol(str(after.get("symbol") or ""), code, after.get("listedSymbol")):
        raise CaptureError(SYMBOL_NOT_FOUND, "the chart did not switch to this symbol", {"after": after})
    # A missing callback is not a missing symbol. The normal bounded readiness loop still checks
    # resolution, bars, required studies and stable reads before extraction can write any output.
    switched_at = stamp()
    reswitches = 0
    history_loaded = False
    read_started = clock()
    read_deadline = read_started + request.ready_timeout_sec

    def read() -> ReadySnapshot:
        nonlocal reswitches
        snapshot = ReadySnapshot.from_page(
            driver.run("ready", timeout=max(0.001, min(60.0, read_deadline - clock())))
        )
        if not snapshot.shows(code) and reswitches < MAX_RESWITCHES and not history_loaded:
            # The layout can put its own symbol back right after a switch; ask again.
            reswitches += 1
            driver.run(
                "switch",
                {"symbol": code, "timeframe": timeframe},
                timeout=max(0.001, min(40.0, read_deadline - clock())),
            )
            snapshot = ReadySnapshot.from_page(
                driver.run("ready", timeout=max(0.001, min(60.0, read_deadline - clock())))
            )
        return snapshot

    verdict, snapshot, polls, waited = wait_until_ready(
        read,
        target=code,
        timeframe=timeframe,
        before_switch=before,
        timeout=request.ready_timeout_sec,
        sleep=sleep,
        clock=clock,
        required_studies=request.required_studies,
    )
    ready_at = stamp()
    loaded = (
        _load_history(driver, request, code, timeframe, sleep=sleep, clock=clock)
        if request.history_from is not None
        else None
    )
    if loaded is not None:
        history_loaded = True
        # History already has its own budget; re-reads use only what that step left.
        read_deadline = clock() + max(0.0, request.ready_timeout_sec - loaded[1])
    while True:
        remaining = read_deadline - clock()
        if request.required_studies and remaining <= 0:
            raise CaptureError(
                NOT_READY_TIMEOUT, "the chart read did not finish before its deadline", {"reason": "extract"}
            )
        extract_timeout = min(120.0, remaining) if request.required_studies else 120.0
        extracted = driver.run("extract", timeout=extract_timeout) or {}
        extracted_at = stamp()
        identity = extracted.get("identity") or {}
        if identity.get("symbol") and not same_symbol(
            str(identity["symbol"]), code, identity.get("listedSymbol")
        ):
            raise CaptureError(
                SYMBOL_NOT_FOUND, "the extracted chart is not this symbol", {"symbol": identity["symbol"]}
            )
        if identity.get("resolution") and normalize_resolution(str(identity["resolution"])) != timeframe:
            raise CaptureError(
                NOT_READY_TIMEOUT, "the extracted chart changed timeframe", {"reason": "resolution"}
            )
        names = [str(s.get("name") or "") for s in extracted.get("studies") or []]
        missing = [want for want in request.required_studies if not any(want in name for name in names)]
        if request.required_studies and clock() > read_deadline:
            raise CaptureError(
                NOT_READY_TIMEOUT, "the chart read did not finish before its deadline", {"reason": "extract"}
            )
        # Only an otherwise readable chart with incomplete studies is a transient read.
        if not missing or not identity.get("symbol") or not (extracted.get("series") or {}).get("rows"):
            break
        remaining = read_deadline - clock()
        if remaining > 0:
            sleep(min(1.0, remaining))
        remaining = read_deadline - clock()
        if remaining <= 0:
            raise CaptureError(
                STUDY_MISSING,
                "required studies were not observed before the read deadline",
                {"missing": missing, "found": names},
            )
        try:
            verdict, snapshot, extra_polls, _ = wait_until_ready(
                read,
                target=code,
                timeframe=timeframe,
                before_switch=before,
                timeout=remaining,
                sleep=sleep,
                clock=clock,
                required_studies=request.required_studies,
                grace_sec=max(0.0, 10.0 - (clock() - read_started)),
            )
        except CaptureError as exc:
            if exc.code != NOT_READY_TIMEOUT or not str(exc.detail.get("reason", "")).startswith("missing:"):
                raise
            # Keep the existing self-check failure semantics after an incomplete extraction.
            raise CaptureError(
                STUDY_MISSING,
                "required studies were not observed before the read deadline",
                {"missing": missing, "found": names},
            ) from exc
        polls += extra_polls
        waited = clock() - read_started - (loaded[1] if loaded is not None else 0.0)
        ready_at = stamp()
        if clock() >= read_deadline:
            raise CaptureError(
                STUDY_MISSING,
                "required studies were not observed before the read deadline",
                {"missing": missing, "found": names},
            )
    shot = driver.run("screenshot", timeout=60.0) or {}
    screenshot_at = stamp()
    try:
        png = base64.b64decode(str(shot.get("base64") or ""), validate=True)
    except (binascii.Error, ValueError):
        png = b""
    size = png_size(png)
    identity = extracted.get("identity") or {}
    view = extracted.get("view") or {}
    studies = [_without_script_body(s) for s in extracted.get("studies") or []]
    series = extracted.get("series") or {}
    history = _history_record(request, *loaded, identity) if loaded is not None else None
    names = [str(s.get("name") or "") for s in studies]
    missing = [want for want in request.required_studies if not any(want in name for name in names)]
    # A study switched off with its eye icon still computes, so its data would come without its picture.
    hidden = [
        want
        for want in request.required_studies
        if want not in missing
        and not any(want in str(s.get("name") or "") and s.get("visible") is not False for s in studies)
    ]
    if self_check:
        failed = [
            name
            for name, ok in (
                ("identity", bool(identity.get("symbol"))),
                ("studies", bool(studies)),
                ("requiredStudies", not missing),
                ("series", bool(series.get("rows"))),
                ("screenshot", size is not None),
            )
            if not ok
        ]
        if failed and missing and set(failed) <= {"studies", "requiredStudies"}:
            # An incomplete read does not establish that a study was removed from the layout.
            raise CaptureError(
                STUDY_MISSING,
                "required studies were not observed in the extracted chart data",
                {"missing": missing, "found": names},
            )
        if failed:
            raise CaptureError(
                TV_INTERNALS_CHANGED,
                f"the self-check failed on {code}",
                {"failedChecks": failed, "missingStudies": missing},
            )
    if not same_symbol(str(identity.get("symbol") or ""), code, identity.get("listedSymbol")):
        raise CaptureError(
            SYMBOL_NOT_FOUND, "the extracted chart is not this symbol", {"symbol": identity.get("symbol")}
        )
    if missing:
        raise CaptureError(STUDY_MISSING, "required studies are missing", {"missing": missing})
    if hidden:
        raise CaptureError(
            STUDY_HIDDEN,
            "required studies are hidden on the layout, so the picture would lack them; ask the user to show "
            "them again (the eye icon in the chart legend) and retry",
            {"hidden": hidden},
        )
    if size is None:
        raise CaptureError(CDP_ERROR, "the screenshot is not a PNG", {})
    if not series.get("rows"):
        raise CaptureError(CDP_ERROR, "the chart returned no bars", {})
    name = safe_name(code)
    final = out / "raw" / name
    if final.exists():
        raise CaptureError(OUTPUT_EXISTS, "this symbol already has a capture", {"symbol": code})
    partial = out / "raw" / f".{name}.partial-{attempt}"
    make_dir_new(partial)
    # The evidence a caller should look at first; the full readiness record stays in data.json.
    evidence = {
        "waitedSec": round(waited, 3),
        "reswitches": reswitches,
        "unchangedAfterSwitch": list(verdict.unchanged),
        "digestMovingAtRead": list(verdict.moving),
    }
    image = {"pixelRatio": view.get("pixelRatio"), "collapsedStudies": collapsed_studies(view, studies)}
    try:
        csv_bytes = str(series.get("csv") or "").encode("utf-8")
        data = {
            "schemaVersion": 1,
            "identity": identity,
            "view": view,
            "studies": studies,
            "drawings": extracted.get("drawings") or [],
            "readiness": {
                "polls": polls,
                "waitedSec": round(waited, 3),
                "lastBarTime": snapshot.last_bar_time,
                "unchangedAfterSwitch": list(verdict.unchanged),
                "reswitches": reswitches,
                "digestMovingAtRead": list(verdict.moving),
                "studies": [
                    {
                        "id": s.id,
                        "name": s.name,
                        "status": s.status,
                        "lastTime": s.last_time,
                        "digest": s.digest,
                    }
                    for s in snapshot.studies
                ],
            },
        }
        data_bytes = dumps_json(data)
        files = {
            "image.png": {
                "sha256": write_new(partial / "image.png", png),
                "bytes": len(png),
                "width": size[0],
                "height": size[1],
            },
            "chart.csv": {
                "sha256": write_new(partial / "chart.csv", csv_bytes),
                "bytes": len(csv_bytes),
                "rows": series.get("rows"),
                "columns": series.get("columns"),
            },
            "data.json": {"sha256": write_new(partial / "data.json", data_bytes), "bytes": len(data_bytes)},
        }
        finished_at = stamp()
        capture = {
            "schemaVersion": 1,
            "tool": {"name": TOOL_NAME, "version": __version__},
            "desktop": {"version": info.version, "browser": info.browser},
            "captureMethod": CAPTURE_METHOD,
            "pngSource": PNG_SOURCE,
            "csvSource": CSV_SOURCE,
            "symbol": code,
            "resolvedSymbol": identity.get("symbol"),
            "readiness": evidence,
            "image": image,
            **({"history": history} if history is not None else {}),
            "layout": request.layout,
            "timeframe": request.timeframe,
            "attempt": attempt,
            "times": {
                "startedAt": started_at,
                "switchedAt": switched_at,
                "readyAt": ready_at,
                "extractedAt": extracted_at,
                "screenshotAt": screenshot_at,
                "finishedAt": finished_at,
            },
            "files": files,
        }
        capture_sha = write_json_new(partial / "capture.json", capture)
        os.rename(partial, final)
    except BaseException:
        if partial.exists():
            os.rename(partial, attempt_dir / f"{name}.failed")  # keep the evidence; never delete
        raise
    return {
        "symbol": code,
        "safeName": name,
        "status": "ok",
        "resolvedSymbol": identity.get("symbol"),
        "readiness": evidence,
        "image": image,
        **({"history": history} if history is not None else {}),
        "attempt": attempt,
        "captureSha256": capture_sha,
        "finishedAt": finished_at,
    }


def _without_script_body(study: dict[str, Any]) -> dict[str, Any]:
    """TradingView keeps a script's encoded body among its inputs as `text`, tens of kilobytes that say
    nothing about the chart; its SHA256 and size still tell when the script changed."""
    inputs = study.get("inputs")
    if not isinstance(inputs, dict) or not isinstance(inputs.get("text"), str):
        return study
    body = inputs["text"].encode("utf-8")
    return {**study, "inputs": {**inputs, "text": {"sha256": sha256_bytes(body), "bytes": len(body)}}}


def collapsed_studies(view: dict[str, Any], studies: list[dict[str, Any]]) -> list[str]:
    """Names of the studies whose own pane is missing from image.png: collapsed to its title row, or hidden
    because another pane is maximized. Their data is complete; plots with forceOverlay still draw on the main
    chart."""
    panes = [pane for pane in view.get("panes") or [] if isinstance(pane, dict)]
    maximized = any(pane.get("maximized") is True for pane in panes)
    hidden = {
        pane.get("index")
        for pane in panes
        if pane.get("collapsed") is True or (maximized and pane.get("maximized") is not True)
    }
    return [str(s.get("name") or "") for s in studies if s.get("pane") in hidden]


def _load_history(
    driver: ChartDriver,
    request: CaptureRequest,
    code: str,
    timeframe: str,
    *,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> tuple[HistoryLoad, float]:
    """Load older bars back to request.history_from, then wait for the studies to finish on them.

    Runs after the switch is ready, so the symbol is settled and the studies are this symbol's; the load and
    the studies' new computation share one ready_timeout_sec. Returns the load and the seconds it all took."""
    target = history_from_time(str(request.history_from))
    start = clock()
    loaded = load_history(
        lambda count: HistoryState.from_page(driver.run("history", {"request": count})),
        symbol=code,
        target=target,
        timeout=request.ready_timeout_sec,
        sleep=sleep,
        clock=clock,
    )

    def read() -> ReadySnapshot:
        return ReadySnapshot.from_page(driver.run("ready"))

    # The studies compute again over the longer history; their output must not be read half done.
    try:
        wait_until_ready(
            read,
            target=code,
            timeframe=timeframe,
            before_switch=None,
            timeout=max(request.ready_timeout_sec - (clock() - start), 0.0),
            sleep=sleep,
            clock=clock,
            required_studies=request.required_studies,
        )
    except CaptureError as exc:
        if exc.code != NOT_READY_TIMEOUT:
            raise
        # One reason for the whole history step; studyReason says which study condition never held.
        raise CaptureError(
            NOT_READY_TIMEOUT,
            f"the studies did not finish on the loaded history within {request.ready_timeout_sec:g}s",
            {**exc.detail, "reason": "history", "studyReason": exc.detail.get("reason")},
        ) from exc
    return loaded, clock() - start


def _history_record(
    request: CaptureRequest, loaded: HistoryLoad, waited: float, identity: dict[str, Any]
) -> dict[str, Any]:
    """The history block of capture.json and the manifest, counted on the extracted bars (chart.csv)."""
    target = history_from_time(str(request.history_from))
    first_bar = identity.get("firstBarTime")
    return {
        "from": request.history_from,
        "targetTime": target,
        "reached": first_bar is not None and first_bar <= target,
        "endOfData": loaded.after.end_of_data,
        "firstBarTime": first_bar,
        "barsCount": identity.get("barsCount"),
        "barsBefore": loaded.before.bars,
        "requests": loaded.requests,
        "waitedSec": round(waited, 3),
    }
