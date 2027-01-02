"""Fixtures every test gets."""

import pytest

from tradingview_capture_mcp import store


@pytest.fixture(autouse=True)
def desktop_locks(request, tmp_path, monkeypatch):
    """Keep each test's per-desktop locks in its own temporary folder: a test must neither wait for a capture
    that really runs on this machine nor hold one up.

    A live test is the exception. It drives the real TradingView Desktop, so it takes the real lock, as any
    other capture on this machine does."""
    if request.node.get_closest_marker("live"):
        return store.DESKTOP_LOCKS
    folder = tmp_path / "desktop-locks"
    monkeypatch.setattr(store, "DESKTOP_LOCKS", folder)
    return folder
