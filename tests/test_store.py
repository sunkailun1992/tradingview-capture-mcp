import stat
from datetime import datetime, timedelta, timezone

import pytest

from tradingview_capture_mcp import store
from tradingview_capture_mcp.errors import CaptureError
from tradingview_capture_mcp.store import (
    BatchLock,
    ensure_dir,
    lock_is_held,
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


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_write_new_is_owner_only_and_returns_the_sha(tmp_path):
    path = tmp_path / "a.bin"
    assert write_new(path, b"abc") == sha256_bytes(b"abc")
    assert path.read_bytes() == b"abc"
    assert mode(path) == 0o600


def test_write_new_refuses_to_overwrite(tmp_path):
    path = tmp_path / "a.bin"
    write_new(path, b"one")
    with pytest.raises(CaptureError) as err:
        write_new(path, b"two")
    assert err.value.code == "OUTPUT_EXISTS"
    assert path.read_bytes() == b"one"


def test_json_helpers_round_trip(tmp_path):
    path = tmp_path / "x.json"
    write_json_new(path, {"名称": 1})
    assert read_json(path) == {"名称": 1}
    assert path.read_text(encoding="utf-8").endswith("\n")


def test_replace_json_swaps_content_and_keeps_the_mode(tmp_path):
    path = tmp_path / "job.json"
    replace_json(path, {"n": 1})
    replace_json(path, {"n": 2})
    assert read_json(path) == {"n": 2}
    assert mode(path) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["job.json"]


def test_make_dir_new_is_private_and_exclusive(tmp_path):
    target = tmp_path / "batch"
    make_dir_new(target)
    assert mode(target) == 0o700
    with pytest.raises(CaptureError) as err:
        make_dir_new(target)
    assert err.value.code == "OUTPUT_EXISTS"
    ensure_dir(target)


@pytest.mark.parametrize("value", ["relative/dir", "/no/such/parent/dir"])
def test_resolve_rejects_bad_paths(tmp_path, value):
    with pytest.raises(CaptureError) as err:
        resolve_inside_root(tmp_path, value)
    assert err.value.code == "INVALID_ARGUMENT"


def test_resolve_accepts_paths_inside_the_root(tmp_path):
    (tmp_path / "day").mkdir()
    assert (
        resolve_inside_root(tmp_path, tmp_path / "day" / "capture")
        == (tmp_path / "day" / "capture").resolve()
    )


def test_resolve_rejects_paths_outside_the_root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(CaptureError) as err:
        resolve_inside_root(root, tmp_path / "elsewhere")
    assert err.value.code == "OUTPUT_OUTSIDE_ROOT"
    with pytest.raises(CaptureError):
        resolve_inside_root(root, root)


def test_resolve_follows_symlinked_parents(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    with pytest.raises(CaptureError) as err:
        resolve_inside_root(root, root / "link" / "batch")
    assert err.value.code == "OUTPUT_OUTSIDE_ROOT"


def test_safe_name():
    assert safe_name("BINANCE:BTCUSDT.P") == "BINANCE_BTCUSDT.P"
    assert safe_name("NYMEX:CL1!") == "NYMEX_CL1_"


def test_stamp_has_iso_with_offset_and_unix_seconds():
    moment = datetime(2026, 10, 14, 1, 2, 3, 456000, tzinfo=timezone(timedelta(hours=8)))
    assert stamp(moment) == {"iso": "2026-10-14T01:02:03.456+08:00", "unix": round(moment.timestamp(), 3)}


def test_batch_lock_is_exclusive(tmp_path):
    with BatchLock(tmp_path):
        assert lock_is_held(tmp_path)
        with pytest.raises(CaptureError) as err:
            BatchLock(tmp_path).acquire()
        assert err.value.code == "BATCH_LOCKED"
    assert not lock_is_held(tmp_path)


def test_a_unit_test_keeps_its_desktop_locks_away_from_the_real_ones(desktop_locks, tmp_path):
    assert store.DESKTOP_LOCKS == desktop_locks
    assert tmp_path in desktop_locks.parents


def test_the_desktop_lock_is_exclusive_for_one_port_and_leaves_the_others_free():
    with store.DesktopLock(9333):
        assert store.desktop_is_busy(9333)
        with pytest.raises(CaptureError) as err:
            store.DesktopLock(9333).acquire()
        # It names the desktop, not a path under the user's home.
        assert (err.value.code, err.value.detail) == ("BATCH_LOCKED", {"port": 9333})
        # Whoever is stopped reads what to do in the answer itself, whatever else their client shows them.
        assert "wait for it" in err.value.message and "does not get around it" in err.value.message
        assert not store.desktop_is_busy(9444)
        with store.DesktopLock(9444):  # another TradingView Desktop, on another port
            assert store.desktop_is_busy(9444)
    assert not store.desktop_is_busy(9333)


def test_the_desktop_lock_is_a_private_file_in_a_private_folder(desktop_locks):
    with store.DesktopLock(9333):
        files = list(desktop_locks.iterdir())
    assert [mode(path) for path in (desktop_locks, *files)] == [0o700, 0o600]


def test_the_desktop_lock_is_taken_by_a_process_that_may_only_read_it(desktop_locks):
    with store.DesktopLock(9333):
        pass  # an ordinary capture has left the lock file behind
    (lock_file,) = desktop_locks.iterdir()
    lock_file.chmod(0o400)
    desktop_locks.chmod(0o500)  # as in a sandbox that may read the folder and write nothing in it
    try:
        with store.DesktopLock(9333):
            with pytest.raises(CaptureError) as err:
                store.DesktopLock(9333).acquire()
            assert err.value.code == "BATCH_LOCKED"
        assert not store.desktop_is_busy(9333)
    finally:
        desktop_locks.chmod(0o700)


def test_without_a_desktop_lock_it_can_open_nothing_is_captured(desktop_locks):
    desktop_locks.mkdir(mode=0o500)  # no lock file yet, and none can be made
    try:
        with pytest.raises(CaptureError) as err:
            store.DesktopLock(9333).acquire()
        assert (err.value.code, err.value.detail) == (
            "INTERNAL_ERROR",
            {"port": 9333, "error": "PermissionError"},
        )
        assert str(desktop_locks) not in err.value.message  # it says where the lock is without the home
        with pytest.raises(CaptureError) as err:
            store.desktop_is_busy(9333)  # not "free": a capture must not start on this answer
        assert err.value.code == "INTERNAL_ERROR"
    finally:
        desktop_locks.chmod(0o700)


def test_the_folder_of_the_desktop_locks_does_not_follow_the_home_variable(monkeypatch, tmp_path):
    real = store.user_home()
    monkeypatch.setenv("HOME", str(tmp_path))
    assert store.user_home() == real
    assert real != tmp_path
