import dataclasses
import json
import math
import stat

import pytest
from fakes import OK_DIAGNOSE, FakeChart, FakeClock, FakeDesktop

from tradingview_capture_mcp.capture import CaptureRequest, run_capture, validate_request
from tradingview_capture_mcp.config import Config
from tradingview_capture_mcp.errors import CaptureError
from tradingview_capture_mcp.store import BatchLock, read_json, safe_name, sha256_bytes, write_json_new

SYMBOLS = ("BINANCE:AAAUSDT.P", "BINANCE:BBBUSDT.P", "NYMEX:CL1!")
# 00:00 UTC on this date is 0; the fake chart starts with 101 bars from 1000 to 2000, ten seconds apart.
HISTORY_FROM = "1970-01-01"


@pytest.fixture
def config(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    return Config(app_path=tmp_path / "TradingView.app", debug_port=9333, output_root=root.resolve())


def make_request(config, **changes):
    base = CaptureRequest(
        layout="Layout01",
        symbols=SYMBOLS,
        timeframe="1D",
        output_dir=str(config.output_root / "batch"),
        required_studies=("Alpha",),
    )
    return dataclasses.replace(base, **changes)


def capture(config, request, chart=None, *, job_id="a" * 32, clock=None, **desktop_options):
    chart = chart or FakeChart()
    desktop = FakeDesktop(chart, **desktop_options)
    clock = clock or FakeClock()
    summary = run_capture(
        request, config, job_id=job_id, desktop=desktop, pid=4242, sleep=clock.sleep, clock=clock
    )
    return summary, chart, desktop


def test_captures_every_symbol_and_restores_the_chart(config):
    summary, chart, desktop = capture(config, make_request(config))
    out = config.output_root / "batch"
    assert summary["state"] == "finished"
    assert summary["totals"] == {"requested": 3, "succeeded": 3, "failed": 0, "pending": 0}
    assert (desktop.started, desktop.stopped) == (1, 1)
    assert chart.symbol == "SSE_DLY:000001"
    for code in SYMBOLS:
        folder = out / "raw" / safe_name(code)
        for name in ("image.png", "chart.csv", "data.json", "capture.json"):
            assert stat.S_IMODE((folder / name).stat().st_mode) == 0o600
        record = read_json(folder / "capture.json")
        assert (record["symbol"], record["captureMethod"], record["desktop"]["version"]) == (
            code,
            "CDP_DESKTOP",
            "3.4.1",
        )
        assert record["files"]["chart.csv"]["sha256"] == sha256_bytes((folder / "chart.csv").read_bytes())
        assert record["files"]["image.png"]["width"] == 40
    data = read_json(out / "raw" / safe_name(SYMBOLS[0]) / "data.json")
    assert data["readiness"]["polls"] >= 2
    assert data["readiness"]["unchangedAfterSwitch"] == []
    manifest = read_json(out / "capture-manifest.json")
    assert (manifest["state"], manifest["desktopVersionChanged"], manifest["attempts"]) == (
        "finished",
        False,
        1,
    )
    job = read_json(out / "job.json")
    assert (job["state"], job["succeeded"], job["pid"]) == ("finished", 3, 4242)
    assert read_json(out / "batch.json")["request"]["symbols"] == list(SYMBOLS)
    assert [p.name for p in (out / "raw").iterdir() if p.name.startswith(".")] == []


def test_stops_before_any_symbol_when_the_internals_changed(config):
    broken = json.loads(json.dumps(OK_DIAGNOSE))
    broken["checks"][0] = {"name": "activeChart", "ok": False, "error": "gone"}
    summary, _, desktop = capture(config, make_request(config), FakeChart(diagnose=broken))
    out = config.output_root / "batch"
    assert (summary["state"], summary["error"]["code"]) == ("stopped", "TV_INTERNALS_CHANGED")
    assert summary["error"]["detail"]["failedChecks"] == ["activeChart"]
    assert summary["totals"]["pending"] == 3
    assert list((out / "raw").iterdir()) == []
    assert desktop.stopped == 1
    assert read_json(out / "job.json")["state"] == "failed"


def test_internals_that_appear_late_are_waited_for(config):
    loading = json.loads(json.dumps(OK_DIAGNOSE))
    loading["checks"][2] = {"name": "chartWidget", "ok": False, "error": "not built yet"}
    summary, _, _ = capture(config, make_request(config), FakeChart(diagnose_sequence=[loading, loading]))
    assert summary["state"] == "finished", summary
    assert summary["totals"]["succeeded"] == 3


def test_the_self_check_stops_the_batch_when_the_first_symbol_lacks_a_required_study(config):
    chart = FakeChart(missing_study=(SYMBOLS[0], "Alpha"))
    summary, _, _ = capture(config, make_request(config), chart)
    assert summary["state"] == "stopped"
    # A layout without a required study is a layout problem, not changed internals: say so.
    assert summary["error"]["code"] == "STUDY_MISSING"
    assert summary["error"]["detail"]["missing"] == ["Alpha"]
    assert "Beta" in summary["error"]["detail"]["found"]
    assert summary["totals"]["pending"] == 3
    assert chart.symbol == "SSE_DLY:000001"


def test_the_self_check_moves_to_the_next_symbol_when_the_first_never_reaches_extraction(config):
    chart = FakeChart(unknown={SYMBOLS[0]}, missing_study=(SYMBOLS[1], "Alpha"))
    summary, _, _ = capture(config, make_request(config), chart)
    # The first symbol fails before extraction, so the self-check runs, and stops the batch, on the second.
    assert summary["state"] == "stopped", summary
    assert (summary["error"]["code"], summary["error"]["detail"]["missing"]) == ("STUDY_MISSING", ["Alpha"])


def test_the_batch_stops_when_a_required_study_is_hidden_on_the_layout(config):
    summary, chart, _ = capture(config, make_request(config), FakeChart(hidden_studies=("Alpha",)))
    assert summary["state"] == "stopped"
    assert (summary["error"]["code"], summary["error"]["detail"]["hidden"]) == ("STUDY_HIDDEN", ["Alpha"])
    assert summary["totals"]["succeeded"] == 0
    assert chart.symbol == "SSE_DLY:000001"


def test_a_hidden_study_nobody_asked_for_does_not_matter(config):
    summary, _, _ = capture(config, make_request(config), FakeChart(hidden_studies=("Beta",)))
    assert summary["state"] == "finished"


def test_later_failures_are_recorded_and_the_batch_goes_on(config):
    chart = FakeChart(missing_study=(SYMBOLS[1], "Alpha"), never_ready={SYMBOLS[2]})
    summary, _, _ = capture(config, make_request(config), chart)
    assert summary["state"] == "finished"
    assert summary["totals"] == {"requested": 3, "succeeded": 1, "failed": 2, "pending": 0}
    assert [(f["symbol"], f["code"]) for f in summary["failures"]] == [
        (SYMBOLS[1], "STUDY_MISSING"),
        (SYMBOLS[2], "NOT_READY_TIMEOUT"),
    ]
    assert not (config.output_root / "batch" / "raw" / safe_name(SYMBOLS[1])).exists()


def test_waits_for_the_restored_layout_to_finish_loading_before_switching(config):
    summary, chart, _ = capture(config, make_request(config), FakeChart(loading_polls=5))
    assert summary["totals"]["succeeded"] == 3, summary
    assert chart.symbol == "SSE_DLY:000001"


def test_a_live_market_whose_values_keep_moving_is_still_captured(config):
    summary, _, _ = capture(config, make_request(config), FakeChart(ticking=True))
    assert summary["totals"]["succeeded"] == 3, summary
    data = read_json(config.output_root / "batch" / "raw" / safe_name(SYMBOLS[0]) / "data.json")
    assert data["readiness"]["digestMovingAtRead"] == ["Alpha", "Beta"]


def test_a_switch_the_layout_undoes_is_made_again(config):
    summary, _, _ = capture(config, make_request(config), FakeChart(revert_once={SYMBOLS[1]}))
    assert summary["totals"]["succeeded"] == 3, summary
    data = read_json(config.output_root / "batch" / "raw" / safe_name(SYMBOLS[1]) / "data.json")
    assert data["readiness"]["reswitches"] == 1


class CallbackTimeoutChart(FakeChart):
    """The symbol changes, but TradingView never settles the switch callback."""

    def _switch(self, args):
        result = super()._switch(args)
        result["timedOut"] = True
        return result


def test_matching_symbol_with_callback_timeout_still_requires_full_readiness(config):
    chart = CallbackTimeoutChart(settle_polls=4)
    summary, _, _ = capture(config, make_request(config, symbols=SYMBOLS[:1]), chart)
    assert summary["totals"]["succeeded"] == 1, summary
    assert chart.extracted_settled == [True]
    data = read_json(config.output_root / "batch" / "raw" / safe_name(SYMBOLS[0]) / "data.json")
    assert data["readiness"]["polls"] >= 2


def test_callback_timeout_does_not_accept_wrong_identity(config):
    chart = CallbackTimeoutChart(unknown={SYMBOLS[0]})
    summary, _, _ = capture(config, make_request(config, symbols=SYMBOLS[:1]), chart)
    assert summary["failures"][0]["code"] == "SYMBOL_NOT_FOUND"
    assert list((config.output_root / "batch" / "raw").iterdir()) == []


def test_callback_timeout_does_not_bypass_study_readiness(config):
    chart = CallbackTimeoutChart(never_ready={SYMBOLS[0]})
    summary, _, _ = capture(config, make_request(config, symbols=SYMBOLS[:1], ready_timeout_sec=5), chart)
    assert summary["failures"][0]["code"] == "NOT_READY_TIMEOUT"
    assert not chart.extracted_settled
    assert list((config.output_root / "batch" / "raw").iterdir()) == []


def test_callback_timeout_still_accepts_a_matching_listed_feed(config):
    chart = CallbackTimeoutChart(resolves={SYMBOLS[0]: "BATS:AAA"}, listed={"BATS:AAA": SYMBOLS[0]})
    summary, _, _ = capture(config, make_request(config, symbols=SYMBOLS[:1]), chart)
    assert summary["totals"]["succeeded"] == 1, summary


def test_callback_timeout_does_not_bypass_resolution(config):
    class WrongResolution(CallbackTimeoutChart):
        def _switch(self, args):
            result = super()._switch(args)
            self.resolution = "60"
            result["after"]["resolution"] = self.resolution
            return result

    summary, chart, _ = capture(
        config, make_request(config, symbols=SYMBOLS[:1], ready_timeout_sec=5), WrongResolution()
    )
    assert summary["failures"][0]["code"] == "NOT_READY_TIMEOUT"
    assert not chart.extracted_settled


def test_a_symbol_served_from_a_delayed_feed_is_accepted(config):
    summary, _, _ = capture(config, make_request(config), FakeChart(resolves={SYMBOLS[2]: "NYMEX_DL:CL1!"}))
    assert summary["totals"]["succeeded"] == 3, summary
    record = read_json(config.output_root / "batch" / "raw" / safe_name(SYMBOLS[2]) / "capture.json")
    assert (record["symbol"], record["resolvedSymbol"]) == (SYMBOLS[2], "NYMEX_DL:CL1!")


def test_the_manifest_and_capture_json_carry_the_readiness_evidence(config):
    chart = FakeChart(resolves={SYMBOLS[2]: "NYMEX_DL:CL1!"}, revert_once={SYMBOLS[1]}, static_study="Beta")
    capture(config, make_request(config), chart)
    out = config.output_root / "batch"
    entries = {e["symbol"]: e for e in read_json(out / "capture-manifest.json")["symbols"]}
    assert entries[SYMBOLS[2]]["resolvedSymbol"] == "NYMEX_DL:CL1!"
    assert entries[SYMBOLS[1]]["readiness"]["reswitches"] == 1
    assert entries[SYMBOLS[0]]["readiness"]["unchangedAfterSwitch"] == ["Beta"]
    assert set(entries[SYMBOLS[0]]["readiness"]) == {
        "waitedSec",
        "reswitches",
        "unchangedAfterSwitch",
        "digestMovingAtRead",
    }
    record = read_json(out / "raw" / safe_name(SYMBOLS[1]) / "capture.json")
    assert record["readiness"] == entries[SYMBOLS[1]]["readiness"]


def test_studies_in_a_collapsed_pane_are_named_next_to_the_image(config):
    # Their data is exported as usual, but their own pane shows only its title row in image.png.
    capture(config, make_request(config), FakeChart(second_pane=("Beta",), collapsed_panes=(1,)))
    out = config.output_root / "batch"
    folder = out / "raw" / safe_name(SYMBOLS[0])
    record = read_json(folder / "capture.json")
    assert record["image"] == {"pixelRatio": 2, "collapsedStudies": ["Beta"]}
    entry = read_json(out / "capture-manifest.json")["symbols"][0]
    assert entry["image"] == record["image"]
    view = read_json(folder / "data.json")["view"]
    assert [(p["index"], p["collapsed"]) for p in view["panes"]] == [(0, False), (1, True)]
    assert view["timezone"] == "Etc/UTC"


def test_a_maximized_pane_hides_the_studies_of_the_other_panes(config):
    capture(config, make_request(config), FakeChart(second_pane=("Beta",), maximized_pane=1))
    record = read_json(config.output_root / "batch" / "raw" / safe_name(SYMBOLS[0]) / "capture.json")
    assert record["image"]["collapsedStudies"] == ["Alpha"]


def test_with_every_pane_shown_no_study_is_named(config):
    capture(config, make_request(config), FakeChart(second_pane=("Beta",)))
    record = read_json(config.output_root / "batch" / "raw" / safe_name(SYMBOLS[0]) / "capture.json")
    assert record["image"] == {"pixelRatio": 2, "collapsedStudies": []}


def test_a_symbol_the_chart_shows_under_its_feed_is_accepted_by_its_listing(config):
    # Without the exchange's own real-time data the chart shows the feed (BATS:AAPL); pro_name keeps the
    # listing.
    chart = FakeChart(resolves={"NASDAQ:AAPL": "BATS:AAPL"}, listed={"BATS:AAPL": "NASDAQ:AAPL"})
    summary, _, _ = capture(config, make_request(config, symbols=("NASDAQ:AAPL",)), chart)
    assert summary["totals"]["succeeded"] == 1, summary
    out = config.output_root / "batch"
    assert read_json(out / "capture-manifest.json")["symbols"][0]["resolvedSymbol"] == "BATS:AAPL"
    identity = read_json(out / "raw" / safe_name("NASDAQ:AAPL") / "data.json")["identity"]
    assert identity["listedSymbol"] == "NASDAQ:AAPL"


def test_history_loads_for_a_symbol_shown_under_its_feed(config):
    chart = FakeChart(resolves={"NASDAQ:AAPL": "BATS:AAPL"}, listed={"BATS:AAPL": "NASDAQ:AAPL"})
    request = make_request(config, symbols=("NASDAQ:AAPL",), history_from=HISTORY_FROM)
    summary, _, _ = capture(config, request, chart)
    assert summary["totals"]["succeeded"] == 1, summary


def test_another_listing_is_still_another_symbol(config):
    chart = FakeChart(resolves={"NASDAQ:AAPL": "BATS:MSFT"}, listed={"BATS:MSFT": "NASDAQ:MSFT"})
    summary, _, _ = capture(config, make_request(config, symbols=("NASDAQ:AAPL",)), chart)
    assert summary["failures"][0]["code"] == "SYMBOL_NOT_FOUND"


def test_the_script_body_among_the_inputs_is_kept_as_its_digest(config):
    capture(config, make_request(config))
    data = read_json(config.output_root / "batch" / "raw" / safe_name(SYMBOLS[0]) / "data.json")
    inputs = data["studies"][0]["inputs"]
    assert inputs == {
        "length": 14,
        "text": {"sha256": sha256_bytes(b"QUJDAlpha"), "bytes": 9},
        "pineId": "PUB;0001",
    }


def test_the_restored_chart_may_rename_its_symbol_while_it_loads(config):
    chart = FakeChart(start_alias=("SSE:000001", 3))
    summary, _, _ = capture(config, make_request(config), chart)
    assert summary["totals"]["succeeded"] == 3, summary
    assert chart.symbol == "SSE_DLY:000001"


def test_an_interrupted_batch_cleans_up_and_leaves_a_manifest(config):
    chart = FakeChart(interrupt_on=SYMBOLS[1])
    desktop = FakeDesktop(chart)
    clock = FakeClock()
    with pytest.raises(KeyboardInterrupt):
        run_capture(
            make_request(config), config, job_id="a" * 32, desktop=desktop, sleep=clock.sleep, clock=clock
        )
    out = config.output_root / "batch"
    manifest = read_json(out / "capture-manifest.json")
    assert (manifest["state"], manifest["error"]["code"]) == ("stopped", "INTERRUPTED")
    assert manifest["totals"] == {"requested": 3, "succeeded": 1, "failed": 0, "pending": 2}
    assert read_json(out / "job.json")["state"] == "failed"
    assert desktop.stopped == 1
    assert chart.symbol == "SSE_DLY:000001"


def test_a_restored_chart_that_never_settles_does_not_stop_the_batch(config):
    chart = FakeChart(never_ready={"SSE_DLY:000001"})
    summary, _, _ = capture(config, make_request(config), chart)
    assert summary["totals"]["succeeded"] == 3, summary
    startup = read_json(config.output_root / "batch" / "capture-manifest.json")["startup"]
    assert startup == {
        "symbol": "SSE_DLY:000001",
        "resolution": "1D",
        "settled": False,
        "reason": "status:Alpha",
    }
    assert chart.symbol == "SSE_DLY:000001"


def test_the_manifest_records_a_settled_start(config):
    capture(config, make_request(config))
    startup = read_json(config.output_root / "batch" / "capture-manifest.json")["startup"]
    assert startup == {"symbol": "SSE_DLY:000001", "resolution": "1D", "settled": True, "reason": None}


def test_daily_resolution_is_sent_in_the_form_the_chart_reports(config):
    summary, chart, _ = capture(config, make_request(config, timeframe="D"), FakeChart())
    assert summary["totals"]["succeeded"] == 3, summary
    sent = {args["timeframe"] for script, args in chart.calls if script == "switch"}
    assert sent == {"1D"}


def test_an_unknown_symbol_fails_alone(config):
    summary, _, _ = capture(config, make_request(config), FakeChart(unknown={SYMBOLS[1]}))
    assert [(f["symbol"], f["code"]) for f in summary["failures"]] == [(SYMBOLS[1], "SYMBOL_NOT_FOUND")]
    assert summary["totals"]["succeeded"] == 2


def test_output_that_looks_unchanged_is_accepted_after_the_grace_period(config):
    summary, _, _ = capture(config, make_request(config, symbols=SYMBOLS[:1]), FakeChart(static_study="Beta"))
    data = read_json(config.output_root / "batch" / "raw" / safe_name(SYMBOLS[0]) / "data.json")
    assert summary["state"] == "finished"
    assert data["readiness"]["unchangedAfterSwitch"] == ["Beta"]
    assert data["readiness"]["waitedSec"] >= 10


def test_retry_runs_only_failed_symbols_and_keeps_earlier_files(config):
    chart = FakeChart(unknown={SYMBOLS[1]})
    capture(config, make_request(config), chart)
    out = config.output_root / "batch"
    first = (out / "raw" / safe_name(SYMBOLS[0]) / "capture.json").read_bytes()
    chart.unknown.clear()
    chart.calls.clear()
    summary, _, _ = capture(config, make_request(config, retry_failed=True), chart)
    assert summary["totals"]["succeeded"] == 3
    assert read_json(out / "capture-manifest.json")["attempts"] == 2
    assert read_json(out / "attempts" / "2" / "attempt.json")["symbols"] == [SYMBOLS[1]]
    assert (out / "raw" / safe_name(SYMBOLS[0]) / "capture.json").read_bytes() == first
    assert [args["symbol"] for script, args in chart.calls if script == "switch"] == [
        SYMBOLS[1],
        "SSE_DLY:000001",
    ]


def test_a_batch_killed_before_its_manifest_can_be_resumed(config):
    chart = FakeChart(unknown={SYMBOLS[1]})
    capture(config, make_request(config), chart)
    out = config.output_root / "batch"
    (out / "capture-manifest.json").unlink()  # as if the process was killed before writing it
    chart.unknown.clear()
    chart.calls.clear()
    summary, _, _ = capture(config, make_request(config, retry_failed=True), chart)
    assert summary["totals"]["succeeded"] == 3, summary
    assert [args["symbol"] for script, args in chart.calls if script == "switch"] == [
        SYMBOLS[1],
        "SSE_DLY:000001",
    ]


def test_a_killed_retry_does_not_block_the_next_one(config):
    chart = FakeChart(unknown={SYMBOLS[1]})
    capture(config, make_request(config), chart)
    out = config.output_root / "batch"
    (out / "attempts" / "2").mkdir()  # left behind by a retry that was killed
    chart.unknown.clear()
    summary, _, _ = capture(config, make_request(config, retry_failed=True), chart)
    assert summary["totals"]["succeeded"] == 3, summary
    assert read_json(out / "capture-manifest.json")["attempts"] == 3


def test_retry_with_nothing_left_to_do(config):
    capture(config, make_request(config))
    with pytest.raises(CaptureError) as err:
        capture(config, make_request(config, retry_failed=True))
    assert err.value.code == "NOT_FOUND"


def test_refuses_a_new_batch_inside_another_batch(config):
    capture(config, make_request(config))
    inner = make_request(config, output_dir=str(config.output_root / "batch" / "inner"))
    with pytest.raises(CaptureError) as err:
        capture(config, inner)
    assert err.value.code == "INVALID_ARGUMENT"
    assert not (config.output_root / "batch" / "inner").exists()


def test_refuses_an_existing_output_dir_and_a_held_lock(config):
    (config.output_root / "batch").mkdir()
    with pytest.raises(CaptureError) as err:
        capture(config, make_request(config))
    assert err.value.code == "OUTPUT_EXISTS"
    with BatchLock(config.output_root), pytest.raises(CaptureError) as err:
        capture(config, make_request(config, output_dir=str(config.output_root / "other")))
    assert err.value.code == "BATCH_LOCKED"


def other_root(config, tmp_path, *, port=None):
    """The same TradingView Desktop reached through another config file, with its own output root."""
    root = tmp_path / "other-root"
    root.mkdir()
    return Config(app_path=config.app_path, debug_port=port or config.debug_port, output_root=root.resolve())


def test_a_second_capture_on_the_same_desktop_is_refused_whatever_its_output_root(config, tmp_path):
    other = other_root(config, tmp_path)
    refused = []

    class Busy(FakeChart):
        def _switch(self, args):
            if not refused:  # the first batch is switching its chart: a second one starts now
                with pytest.raises(CaptureError) as err:
                    capture(other, make_request(other))
                refused.append(err.value.code)
            return super()._switch(args)

    summary, _, _ = capture(config, make_request(config), Busy())
    assert refused == ["BATCH_LOCKED"]
    assert not (other.output_root / "batch").exists()  # the refused batch wrote nothing
    assert summary["totals"]["succeeded"] == 3
    # Once the first batch is done the desktop is free again.
    assert capture(other, make_request(other))[0]["totals"]["succeeded"] == 3


def test_a_capture_on_a_desktop_with_another_port_is_not_held_up(config, tmp_path):
    other = other_root(config, tmp_path, port=config.debug_port + 1)
    done = []

    class Busy(FakeChart):
        def _switch(self, args):
            if not done:
                done.append(capture(other, make_request(other))[0]["totals"]["succeeded"])
            return super()._switch(args)

    capture(config, make_request(config), Busy())
    assert done == [3]


def asked_for(chart, code):
    """The resolutions the chart was asked for on the switches to this symbol, in order."""
    return [
        args["timeframe"] for script, args in chart.calls if script == "switch" and args["symbol"] == code
    ]


def switches_to(chart, code):
    return len(asked_for(chart, code))


def test_a_tab_that_keeps_refusing_the_resolution_stops_the_batch_without_waiting(config):
    chart, clock = FakeChart(resolution_refusals=math.inf), FakeClock()
    request = make_request(config, timeframe="240")
    summary, _, _ = capture(config, request, chart, clock=clock)
    assert (summary["state"], summary["error"]["code"]) == ("stopped", "RESOLUTION_REFUSED")
    detail = summary["error"]["detail"]
    assert (detail["symbol"], detail["timeframe"], detail["shown"]) == (SYMBOLS[0], "240", "1D")
    # It asked more than once before it gave up, and says how often.
    asked = asked_for(chart, SYMBOLS[0])
    assert asked[: detail["asks"]] == ["240"] * detail["asks"] and detail["asks"] > 1
    # Then once for a resolution every symbol has. The tab said no to that as well, so the no is the tab's.
    assert (asked[detail["asks"] :], detail["tabStuck"]) == (["1W"], True)
    # The answer says what gets the tab out of it, for a caller that sees nothing but this error.
    for step in ("close the layout's tab", "open the layout again", "leave this symbol out"):
        assert step in summary["error"]["message"]
    assert summary["totals"] == {"requested": 3, "succeeded": 0, "failed": 0, "pending": 3}
    assert list((config.output_root / "batch" / "raw").iterdir()) == []
    assert clock.now < request.ready_timeout_sec / 2  # far from the wait a chart still loading is given
    assert chart.symbol == "SSE_DLY:000001"


def test_a_tab_that_refuses_another_resolution_still_serves_the_one_it_shows(config):
    summary, _, _ = capture(config, make_request(config), FakeChart(resolution_refusals=math.inf))
    assert summary["totals"]["succeeded"] == 3, summary


def test_a_refusal_that_passes_is_asked_again_and_the_symbol_is_captured(config):
    chart = FakeChart(resolution_refusals=2)
    summary, _, _ = capture(config, make_request(config, timeframe="240"), chart)
    assert summary["totals"]["succeeded"] == 3, summary
    assert switches_to(chart, SYMBOLS[0]) == 3  # refused twice, then taken
    record = read_json(config.output_root / "batch" / "raw" / safe_name(SYMBOLS[0]) / "capture.json")
    assert record["timeframe"] == "240"


def test_a_chart_that_is_still_loading_is_given_time_before_its_no_counts(config):
    clock = FakeClock()

    class Loading(FakeChart):
        """Says no to another resolution for three seconds after it is first asked."""

        since = None

        def _switch(self, args):
            if self.since is None:
                self.since = clock.now
            self.resolution_refusals = 1 if clock.now - self.since < 3.0 else 0
            return super()._switch(args)

    chart = Loading()
    summary, _, _ = capture(config, make_request(config, timeframe="240"), chart, clock=clock)
    assert summary["totals"]["succeeded"] == 3, summary
    assert switches_to(chart, SYMBOLS[0]) == 3  # asked again two and four seconds later


def test_a_chart_that_keeps_its_resolution_without_saying_no_waits_as_before(config):
    class Silent(FakeChart):
        """Keeps its resolution and never says no: it only calls back, or does not answer at all."""

        def _switch(self, args):
            kept = self.resolution
            result = super()._switch(args)
            self.resolution = result["after"]["resolution"] = kept
            result["resolutionAnswer"] = None
            return result

    chart = Silent()
    request = make_request(config, timeframe="240", ready_timeout_sec=5)
    summary, _, _ = capture(config, request, chart)
    # Not a refusal: each symbol is tried once and fails on its own, and the batch goes on.
    assert summary["state"] == "finished", summary
    assert [(f["symbol"], f["code"]) for f in summary["failures"]] == [
        (code, "NOT_READY_TIMEOUT") for code in SYMBOLS
    ]
    assert [switches_to(chart, code) for code in SYMBOLS] == [1, 1, 1]


DAILY_ONLY = ("TVC:DAILYA", "TVC:DAILYB")


def test_the_resolution_is_asked_again_once_a_symbol_without_intraday_data_has_left_the_chart(config):
    symbols = (SYMBOLS[0], DAILY_ONLY[0], SYMBOLS[1])
    request = make_request(config, symbols=symbols, timeframe="240", ready_timeout_sec=5)
    summary, _, _ = capture(config, request, FakeChart(daily_only=DAILY_ONLY))
    # While the daily-only symbol was shown the chart refused 240; with the next symbol up it took it.
    assert [(f["symbol"], f["code"]) for f in summary["failures"]] == [(DAILY_ONLY[0], "NOT_READY_TIMEOUT")]
    assert summary["totals"]["succeeded"] == 2, summary


def test_a_refusal_after_a_capture_fails_that_symbol_alone(config):
    symbols = (SYMBOLS[0], *DAILY_ONLY, SYMBOLS[1])
    request = make_request(config, symbols=symbols, timeframe="240", ready_timeout_sec=5)
    summary, _, _ = capture(config, request, FakeChart(daily_only=DAILY_ONLY))
    # The tab took 240 for the first symbol, so a later no is about the symbol shown, not about the tab.
    assert summary["state"] == "finished", summary
    assert [(f["symbol"], f["code"]) for f in summary["failures"]] == [
        (DAILY_ONLY[0], "NOT_READY_TIMEOUT"),
        (DAILY_ONLY[1], "RESOLUTION_REFUSED"),
    ]
    assert summary["totals"]["succeeded"] == 2


def test_a_symbol_the_chart_refuses_fails_alone_while_the_tab_takes_another_resolution(config):
    symbols = (*DAILY_ONLY, SYMBOLS[0])
    request = make_request(config, symbols=symbols, timeframe="240", ready_timeout_sec=5)
    chart = FakeChart(daily_only=DAILY_ONLY)
    summary, _, _ = capture(config, request, chart)
    # Nothing was captured yet when the chart said no to 240, but it took a weekly chart: the no is about
    # the symbol shown, which has no intraday data, and the symbols after it are captured.
    assert summary["state"] == "finished", summary
    assert [(f["symbol"], f["code"]) for f in summary["failures"]] == [
        (DAILY_ONLY[0], "NOT_READY_TIMEOUT"),
        (DAILY_ONLY[1], "RESOLUTION_REFUSED"),
    ]
    assert asked_for(chart, DAILY_ONLY[1])[-1] == "1W"
    assert summary["totals"]["succeeded"] == 1
    manifest = read_json(config.output_root / "batch" / "capture-manifest.json")
    refused = manifest["symbols"][1]["error"]
    assert refused["detail"]["tabStuck"] is False
    assert "close" not in refused["message"]  # nothing is wrong with the tab, so nobody is sent to close it


def test_a_tab_that_gets_stuck_after_a_capture_fails_the_later_symbols_without_stopping_the_batch(config):
    class Stuck(FakeChart):
        """Takes no other resolution any more once the first symbol has been read."""

        def _extract(self, args):
            self.resolution_refusals = math.inf
            return super()._extract(args)

    symbols = (SYMBOLS[0], DAILY_ONLY[0], SYMBOLS[1])
    request = make_request(config, symbols=symbols, timeframe="240", ready_timeout_sec=5)
    summary, _, _ = capture(config, request, Stuck(daily_only=DAILY_ONLY))
    # What was captured stays, and the batch goes on: a no that passes would cost the symbols after it.
    assert summary["state"] == "finished", summary
    assert [(f["symbol"], f["code"]) for f in summary["failures"]] == [
        (DAILY_ONLY[0], "NOT_READY_TIMEOUT"),
        (SYMBOLS[1], "RESOLUTION_REFUSED"),
    ]
    manifest = read_json(config.output_root / "batch" / "capture-manifest.json")
    assert manifest["symbols"][2]["error"]["detail"]["tabStuck"] is True
    assert summary["totals"]["succeeded"] == 1


@pytest.mark.parametrize(
    ("shown", "wanted", "other"), [("1D", "240", "1W"), ("1D", "1W", "1M"), ("1W", "240", "1D")]
)
def test_the_tab_is_told_from_the_symbol_with_a_resolution_neither_shown_nor_wanted(
    config, shown, wanted, other
):
    chart = FakeChart(resolution_refusals=math.inf)
    chart.resolution = shown
    summary, _, _ = capture(config, make_request(config, timeframe=wanted), chart)
    assert summary["error"]["code"] == "RESOLUTION_REFUSED", summary
    assert asked_for(chart, SYMBOLS[0])[-1] == other


def test_a_symbol_the_chart_does_not_know_is_reported_as_such_on_a_tab_that_refuses_the_resolution(config):
    chart = FakeChart(resolution_refusals=math.inf, unknown={SYMBOLS[0]})
    summary, _, _ = capture(config, make_request(config, timeframe="240"), chart)
    assert [(f["symbol"], f["code"]) for f in summary["failures"]] == [(SYMBOLS[0], "SYMBOL_NOT_FOUND")]
    assert switches_to(chart, SYMBOLS[0]) == 1  # not asked again: the no was never about this symbol
    assert (summary["state"], summary["error"]["code"]) == ("stopped", "RESOLUTION_REFUSED")
    assert summary["error"]["detail"]["symbol"] == SYMBOLS[1]


def test_a_no_from_a_chart_that_changed_its_resolution_anyway_is_not_a_refusal(config):
    class SaysNo(FakeChart):
        def _switch(self, args):
            result = super()._switch(args)
            if result["resolutionAnswer"]:
                result["resolutionAnswer"] = False
            return result

    chart = SaysNo()
    summary, _, _ = capture(config, make_request(config, timeframe="240"), chart)
    assert summary["totals"]["succeeded"] == 3, summary
    assert switches_to(chart, SYMBOLS[0]) == 1  # not asked again, and no pause spent on it


def test_a_failed_start_still_leaves_a_manifest(config):
    summary, _, desktop = capture(
        config, make_request(config), fail=CaptureError("TV_ALREADY_RUNNING", "quit it first")
    )
    out = config.output_root / "batch"
    assert (summary["state"], summary["error"]["code"]) == ("stopped", "TV_ALREADY_RUNNING")
    assert read_json(out / "capture-manifest.json")["desktop"] == {
        "version": None,
        "browser": None,
        "previousVersion": None,
        "launched": None,
        "leftOpen": None,
    }
    assert read_json(out / "job.json")["state"] == "failed"
    assert desktop.stopped == 1


@pytest.mark.parametrize("launched, left_open", [(False, True), (True, True), (True, False)])
def test_the_manifest_says_whether_the_batch_started_tradingview_and_left_it_open(
    config, launched, left_open
):
    capture(config, make_request(config), launched=launched, left_open=left_open)
    assert read_json(config.output_root / "batch" / "capture-manifest.json")["desktop"] == {
        "version": "3.4.1",
        "browser": "Chrome/146.0.7680.216",
        "previousVersion": None,
        "launched": launched,
        "leftOpen": left_open,
    }


def test_a_batch_stopped_by_an_open_desktop_is_finished_by_a_retry(config):
    # The TV_ALREADY_RUNNING message tells agents to quit TradingView and call capture_retry; keep that true.
    capture(config, make_request(config), fail=CaptureError("TV_ALREADY_RUNNING", "quit it first"))
    summary, _, _ = capture(config, make_request(config, retry_failed=True), job_id="b" * 32)
    assert (summary["state"], summary["totals"]["succeeded"]) == ("finished", 3)


def test_a_desktop_version_change_is_flagged(config):
    for name, manifest in {
        "old": {
            "tool": {"name": "tradingview-capture-mcp"},
            "state": "finished",
            "totals": {"succeeded": 1},
            "finishedAt": {"unix": 5},
            "desktop": {"version": "3.4.0"},
        },
        "stopped": {
            "tool": {"name": "tradingview-capture-mcp"},
            "state": "stopped",
            "totals": {"succeeded": 0},
            "finishedAt": {"unix": 9},
            "desktop": {"version": "1.0.0"},
        },
        "foreign": {"schemaVersion": 1, "records": []},
    }.items():
        (config.output_root / name).mkdir()
        write_json_new(config.output_root / name / "capture-manifest.json", manifest)
    summary, _, _ = capture(config, make_request(config))
    manifest = read_json(config.output_root / "batch" / "capture-manifest.json")
    assert summary["desktopVersionChanged"] is True
    assert manifest["desktop"]["previousVersion"] == "3.4.0"


def test_a_version_change_is_flagged_after_a_batch_nested_deep_under_the_root(config):
    deep = config.output_root / "2026" / "10" / "14"
    deep.mkdir(parents=True)
    capture(config, make_request(config, output_dir=str(deep / "day")), job_id="b" * 32, version="3.4.0")
    summary, _, _ = capture(config, make_request(config))
    manifest = read_json(config.output_root / "batch" / "capture-manifest.json")
    assert (summary["desktopVersionChanged"], manifest["desktop"]["previousVersion"]) == (True, "3.4.0")


def test_a_batch_without_any_capture_leaves_no_success_record(config):
    failing = FakeChart(unknown={SYMBOLS[1]})
    capture(config, make_request(config, symbols=SYMBOLS[1:2]), failing, job_id="b" * 32, version="3.4.0")
    summary, _, _ = capture(config, make_request(config, output_dir=str(config.output_root / "next")))
    assert summary["desktopVersionChanged"] is False


@pytest.mark.parametrize(
    "changes",
    [
        {"layout": "bad/layout"},
        {"symbols": ()},
        {"symbols": (SYMBOLS[0], SYMBOLS[0])},
        {"symbols": ("btcusdt",)},
        {"symbols": ("A:B!", "A:B&")},
        {"timeframe": "4H"},
        {"ready_timeout_sec": 1.0},
        {"required_studies": ("",)},
        {"history_from": "2019/01/02"},
        {"history_from": "2019-02-30"},
    ],
)
def test_invalid_requests_are_rejected(config, changes):
    with pytest.raises(CaptureError) as err:
        validate_request(make_request(config, **changes))
    assert err.value.code == "INVALID_ARGUMENT"


def test_requests_round_trip_through_json(config):
    for request in (make_request(config), make_request(config, history_from="2019-01-02")):
        assert CaptureRequest.from_dict(json.loads(json.dumps(request.to_dict()))) == request
    with pytest.raises(CaptureError):
        CaptureRequest.from_dict({"layout": "Layout01"})


def test_a_request_without_history_from_reads_and_writes_as_before(config):
    request = make_request(config)
    assert "history_from" not in request.to_dict()  # batch.json and job requests keep their old shape
    assert make_request(config, history_from="2019-01-02").to_dict()["history_from"] == "2019-01-02"
    assert CaptureRequest.from_dict(request.to_dict()).history_from is None


def history_of(config, code):
    return read_json(config.output_root / "batch" / "raw" / safe_name(code) / "capture.json")["history"]


def test_history_from_loads_older_bars_before_the_chart_is_read(config):
    summary, chart, _ = capture(config, make_request(config, history_from=HISTORY_FROM))
    assert summary["totals"]["succeeded"] == 3, summary
    history = history_of(config, SYMBOLS[0])
    # 1000 seconds to go at ten seconds a bar, plus 10%: one request for 110 bars reaches -100.
    assert {k: v for k, v in history.items() if k != "waitedSec"} == {
        "from": HISTORY_FROM,
        "targetTime": 0,
        "reached": True,
        "endOfData": None,
        "firstBarTime": -100,
        "barsCount": 211,
        "barsBefore": 101,
        "requests": 1,
    }
    assert history["waitedSec"] > 0
    out = config.output_root / "batch"
    manifest = read_json(out / "capture-manifest.json")
    assert manifest["historyFrom"] == HISTORY_FROM
    assert [entry["history"] for entry in manifest["symbols"]] == [history_of(config, c) for c in SYMBOLS]
    assert read_json(out / "batch.json")["request"]["history_from"] == HISTORY_FROM
    assert chart.symbol == "SSE_DLY:000001"


def test_history_stops_where_tradingview_has_no_older_bars(config):
    request = make_request(config, symbols=SYMBOLS[:1], history_from=HISTORY_FROM)
    summary, _, _ = capture(config, request, FakeChart(history_floor=500))
    assert summary["state"] == "finished", summary
    history = history_of(config, SYMBOLS[0])
    assert (history["reached"], history["endOfData"], history["firstBarTime"], history["barsCount"]) == (
        False,
        "limit",
        500,
        151,
    )


def test_the_studies_are_waited_for_again_after_the_history_loads(config):
    chart = FakeChart()
    capture(config, make_request(config, symbols=SYMBOLS[:1], history_from=HISTORY_FROM), chart)
    assert chart.extracted_settled == [True]
    scripts = [script for script, _ in chart.calls]
    assert "ready" in scripts[scripts.index("history") : scripts.index("extract")]


def test_history_that_never_loads_fails_that_symbol_alone(config):
    chart = FakeChart(history_stuck={SYMBOLS[1]})
    summary, _, _ = capture(config, make_request(config, history_from=HISTORY_FROM), chart)
    assert [(f["symbol"], f["code"]) for f in summary["failures"]] == [(SYMBOLS[1], "NOT_READY_TIMEOUT")]
    assert summary["totals"]["succeeded"] == 2
    entry = next(
        s
        for s in read_json(config.output_root / "batch" / "capture-manifest.json")["symbols"]
        if s["symbol"] == SYMBOLS[1]
    )
    assert entry["error"]["detail"]["reason"] == "history"


def test_studies_that_never_finish_on_the_longer_history_fail_with_reason_history(config):
    request = make_request(config, symbols=SYMBOLS[:1], history_from=HISTORY_FROM)
    summary, _, _ = capture(config, request, FakeChart(history_breaks_studies=True))
    assert [(f["symbol"], f["code"]) for f in summary["failures"]] == [(SYMBOLS[0], "NOT_READY_TIMEOUT")]
    manifest = read_json(config.output_root / "batch" / "capture-manifest.json")
    detail = manifest["symbols"][0]["error"]["detail"]
    assert (detail["reason"], detail["studyReason"]) == ("history", "status:Alpha")


def test_a_history_batch_stops_when_the_chart_cannot_load_history(config):
    broken = json.loads(json.dumps(OK_DIAGNOSE))
    next(c for c in broken["checks"] if c["name"] == "mainSeriesHistory")["detail"] = ["requestMoreData"]
    summary, _, _ = capture(
        config, make_request(config, history_from=HISTORY_FROM), FakeChart(diagnose=broken)
    )
    assert (summary["state"], summary["error"]["code"]) == ("stopped", "TV_INTERNALS_CHANGED")
    assert summary["error"]["detail"]["failedChecks"] == ["mainSeriesHistory.methods"]
    # Without history_from the same chart captures as before.
    other = make_request(config, output_dir=str(config.output_root / "plain"))
    assert capture(config, other, FakeChart(diagnose=broken))[0]["state"] == "finished"


def test_without_history_from_nothing_about_history_is_asked_or_written(config):
    summary, chart, _ = capture(config, make_request(config))
    assert summary["totals"]["succeeded"] == 3
    assert "history" not in {script for script, _ in chart.calls}
    out = config.output_root / "batch"
    assert "history_from" not in read_json(out / "batch.json")["request"]
    manifest = read_json(out / "capture-manifest.json")
    assert "historyFrom" not in manifest
    assert all("history" not in entry for entry in manifest["symbols"])
    for code in SYMBOLS:
        assert "history" not in read_json(out / "raw" / safe_name(code) / "capture.json")


def test_a_retry_loads_history_for_the_symbols_it_runs(config):
    chart = FakeChart(unknown={SYMBOLS[1]})
    capture(config, make_request(config, history_from=HISTORY_FROM), chart)
    chart.unknown.clear()
    chart.calls.clear()
    summary, _, _ = capture(config, make_request(config, retry_failed=True, history_from=HISTORY_FROM), chart)
    assert summary["totals"]["succeeded"] == 3, summary
    assert history_of(config, SYMBOLS[1])["reached"] is True


class TransientExtractionChart(FakeChart):
    """Only the external extraction response flickers; the capture pipeline stays real."""

    def __init__(self, *, incomplete_reads=1, partial=False, clock=None, extract_cost=0, **kwargs):
        super().__init__(**kwargs)
        self.incomplete_reads = incomplete_reads
        self.partial = partial
        self.extracts = 0
        self.clock = clock
        self.extract_cost = extract_cost

    def _extract(self, args):
        result = super()._extract(args)
        self.extracts += 1
        if self.clock is not None:
            self.clock.sleep(self.extract_cost)
        if self.extracts <= self.incomplete_reads:
            result["studies"] = result["studies"][:1] if self.partial else []
        return result


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("history_from", [None, HISTORY_FROM])
def test_transient_incomplete_extraction_is_rechecked_before_any_output(config, partial, history_from):
    request = make_request(
        config, symbols=SYMBOLS[:1], required_studies=("Alpha", "Beta"), history_from=history_from
    )
    chart = TransientExtractionChart(partial=partial)
    summary, _, _ = capture(config, request, chart)
    assert summary["totals"] == {"requested": 1, "succeeded": 1, "failed": 0, "pending": 0}
    folder = config.output_root / "batch" / "raw" / safe_name(SYMBOLS[0])
    data = read_json(folder / "data.json")
    assert [s["name"] for s in data["studies"]] == ["Alpha", "Beta"]
    assert len(list(folder.parent.iterdir())) == 1
    assert data["readiness"]["polls"] >= 4


def test_persistent_empty_extraction_uses_one_bounded_wait_and_writes_no_symbol(config):
    clock = FakeClock()
    chart = TransientExtractionChart(incomplete_reads=100, settle_polls=0)
    request = make_request(config, symbols=SYMBOLS[:1], ready_timeout_sec=5)
    summary = run_capture(
        request, config, job_id="a" * 32, desktop=FakeDesktop(chart), sleep=clock.sleep, clock=clock
    )
    assert (summary["state"], summary["error"]["code"]) == ("stopped", "STUDY_MISSING")
    assert summary["error"]["detail"]["missing"] == ["Alpha"]
    assert summary["error"]["detail"]["found"] == []
    assert clock.now == 6.0  # One second of startup, then the caller's five-second read budget.
    assert list((config.output_root / "batch" / "raw").iterdir()) == []


def test_slow_incomplete_extract_does_not_receive_a_fresh_retry_budget(config):
    clock = FakeClock()
    chart = TransientExtractionChart(incomplete_reads=2, settle_polls=0, clock=clock, extract_cost=3)
    request = make_request(config, symbols=SYMBOLS[:1], ready_timeout_sec=5)
    summary = run_capture(
        request, config, job_id="a" * 32, desktop=FakeDesktop(chart), sleep=clock.sleep, clock=clock
    )
    assert (summary["state"], summary["error"]["code"]) == ("stopped", "STUDY_MISSING")
    assert clock.now == 6.0  # A reset timeout would eventually accept the third, late extraction.
    assert chart.extracts == 1
    assert list((config.output_root / "batch" / "raw").iterdir()) == []


def test_required_study_hidden_after_a_transient_empty_read_is_still_rejected(config):
    chart = TransientExtractionChart(hidden_studies=("Alpha",))
    summary, _, _ = capture(config, make_request(config, symbols=SYMBOLS[:1]), chart)
    assert (summary["state"], summary["error"]["code"]) == ("stopped", "STUDY_HIDDEN")
    assert list((config.output_root / "batch" / "raw").iterdir()) == []


def test_wrong_extracted_symbol_is_not_hidden_by_an_incomplete_study_retry(config):
    class WrongChart(TransientExtractionChart):
        def _extract(self, args):
            result = super()._extract(args)
            result["identity"]["symbol"] = "BINANCE:OTHERUSDT.P"
            result["identity"]["listedSymbol"] = "BINANCE:OTHERUSDT.P"
            return result

    summary, _, _ = capture(config, make_request(config, symbols=SYMBOLS[:1]), WrongChart())
    assert [f["code"] for f in summary["failures"]] == ["SYMBOL_NOT_FOUND"]
    assert list((config.output_root / "batch" / "raw").iterdir()) == []


@pytest.mark.parametrize("history_from", [None, HISTORY_FROM])
def test_required_studies_must_be_present_in_ready_before_extraction(config, history_from):
    class InitiallyEmptyChart(FakeChart):
        target_reads = 0

        def _ready(self, args):
            result = super()._ready(args)
            if self.symbol == SYMBOLS[0]:
                self.target_reads += 1
                if self.target_reads <= 4:
                    result["studies"] = []
            return result

        def _extract(self, args):
            if self.target_reads <= 4:
                raise AssertionError("extracted before required studies were observed")
            return super()._extract(args)

    chart = InitiallyEmptyChart(settle_polls=0)
    summary, _, _ = capture(
        config, make_request(config, symbols=SYMBOLS[:1], history_from=history_from), chart
    )
    assert summary["totals"]["succeeded"] == 1, summary


def test_persistently_missing_ready_study_never_reaches_extraction(config):
    class EmptyChart(FakeChart):
        def _ready(self, args):
            result = super()._ready(args)
            if self.symbol == SYMBOLS[0]:
                result["studies"] = []
            return result

        def _extract(self, args):
            raise AssertionError("missing required studies must prevent extraction")

    summary, _, _ = capture(
        config, make_request(config, symbols=SYMBOLS[:1], ready_timeout_sec=5), EmptyChart()
    )
    assert summary["totals"]["succeeded"] == 0
    assert summary["failures"][0]["code"] == "NOT_READY_TIMEOUT"
    manifest = read_json(config.output_root / "batch" / "capture-manifest.json")
    assert manifest["symbols"][0]["error"]["detail"]["reason"] == "missing:Alpha"
    assert list((config.output_root / "batch" / "raw").iterdir()) == []


def test_history_and_extraction_retries_share_the_history_wait_budget(config):
    clock = FakeClock()
    chart = TransientExtractionChart(incomplete_reads=100, settle_polls=0)
    request = make_request(config, symbols=SYMBOLS[:1], ready_timeout_sec=5, history_from=HISTORY_FROM)
    summary = run_capture(
        request, config, job_id="a" * 32, desktop=FakeDesktop(chart), sleep=clock.sleep, clock=clock
    )
    assert (summary["state"], summary["error"]["code"]) == ("stopped", "STUDY_MISSING")
    assert clock.now <= 7.0  # Startup + initial ready + one five-second history/read budget.
    assert list((config.output_root / "batch" / "raw").iterdir()) == []


def test_transient_studies_do_not_allow_a_broken_screenshot(config):
    class BrokenScreenshotChart(TransientExtractionChart):
        def _screenshot(self, args):
            return {"base64": "not-a-png"}

    summary, _, _ = capture(config, make_request(config, symbols=SYMBOLS[:1]), BrokenScreenshotChart())
    assert (summary["state"], summary["error"]["code"]) == ("stopped", "TV_INTERNALS_CHANGED")
    assert list((config.output_root / "batch" / "raw").iterdir()) == []


def test_missing_studies_with_no_bars_are_not_retried_as_a_transient_read(config):
    class BrokenBarsChart(TransientExtractionChart):
        def _extract(self, args):
            result = super()._extract(args)
            result["series"]["rows"] = 0
            return result

    chart = BrokenBarsChart()
    summary, _, _ = capture(config, make_request(config, symbols=SYMBOLS[:1]), chart)
    assert (summary["state"], summary["error"]["code"]) == ("stopped", "TV_INTERNALS_CHANGED")
    assert chart.extracts == 1
    assert list((config.output_root / "batch" / "raw").iterdir()) == []


def test_transient_extraction_keeps_the_unchanged_study_evidence(config):
    chart = TransientExtractionChart(static_study="Beta")
    summary, _, _ = capture(config, make_request(config, symbols=SYMBOLS[:1]), chart)
    assert summary["totals"]["succeeded"] == 1
    data = read_json(config.output_root / "batch" / "raw" / safe_name(SYMBOLS[0]) / "data.json")
    assert data["readiness"]["unchangedAfterSwitch"] == ["Beta"]


def test_changed_extracted_resolution_is_not_retried_as_missing_studies(config):
    class ChangedResolutionChart(TransientExtractionChart):
        def _extract(self, args):
            result = super()._extract(args)
            result["identity"]["resolution"] = "240"
            return result

    chart = ChangedResolutionChart()
    summary, _, _ = capture(config, make_request(config, symbols=SYMBOLS[:1]), chart)
    assert [f["code"] for f in summary["failures"]] == ["NOT_READY_TIMEOUT"]
    manifest = read_json(config.output_root / "batch" / "capture-manifest.json")
    assert manifest["symbols"][0]["error"]["detail"]["reason"] == "resolution"
    assert chart.extracts == 1
    assert list((config.output_root / "batch" / "raw").iterdir()) == []


def test_studies_missing_in_extraction_and_retry_ready_still_stop_the_self_check(config):
    class DisappearingChart(TransientExtractionChart):
        def _ready(self, args):
            result = super()._ready(args)
            if self.extracts:
                result["studies"] = []
            return result

    chart = DisappearingChart()
    summary, _, _ = capture(config, make_request(config, symbols=SYMBOLS[:1], ready_timeout_sec=5), chart)
    assert (summary["state"], (summary["error"] or {}).get("code")) == ("stopped", "STUDY_MISSING")
    assert summary["error"]["detail"]["missing"] == ["Alpha"]
    assert summary["error"]["detail"]["found"] == []
    assert summary["totals"]["pending"] == 1
    assert list((config.output_root / "batch" / "raw").iterdir()) == []


def test_history_is_not_silently_lost_when_the_chart_drifts_during_a_read_retry(config):
    class DriftingHistoryChart(TransientExtractionChart):
        def _extract(self, args):
            result = super()._extract(args)
            if self.extracts == 1:
                self.symbol = self.start_symbol
            return result

    summary, _, _ = capture(
        config,
        make_request(config, symbols=SYMBOLS[:1], ready_timeout_sec=20, history_from=HISTORY_FROM),
        DriftingHistoryChart(settle_polls=0),
    )
    assert summary["totals"]["succeeded"] == 0
    manifest = read_json(config.output_root / "batch" / "capture-manifest.json")
    assert manifest["symbols"][0]["error"]["detail"]["reason"] == "symbol"
    assert list((config.output_root / "batch" / "raw").iterdir()) == []


def test_a_call_without_required_studies_keeps_its_existing_extract_timeout(config):
    clock = FakeClock()
    chart = TransientExtractionChart(incomplete_reads=0, settle_polls=0, clock=clock, extract_cost=10)
    request = make_request(config, symbols=SYMBOLS[:1], required_studies=(), ready_timeout_sec=5)
    summary = run_capture(
        request, config, job_id="a" * 32, desktop=FakeDesktop(chart), sleep=clock.sleep, clock=clock
    )
    assert summary["totals"]["succeeded"] == 1
    assert (config.output_root / "batch" / "raw" / safe_name(SYMBOLS[0]) / "capture.json").is_file()
