"""Owner-only, create-only file writes, output-root checks and the batch lock."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import pwd
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Self

from .errors import (
    BATCH_LOCKED,
    INTERNAL_ERROR,
    INVALID_ARGUMENT,
    OUTPUT_EXISTS,
    OUTPUT_OUTSIDE_ROOT,
    CaptureError,
)

FILE_MODE = 0o600
DIR_MODE = 0o700
LOCK_NAME = ".tradingview-capture.lock"


def user_home() -> Path:
    """The user's home as the user database has it. A sandbox can point $HOME somewhere else, and a lock
    that moved with it would not be the one the other captures hold."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


# Where the per-desktop locks live (DesktopLock): fixed for the user, and not a setting.
DESKTOP_LOCKS = user_home() / ".config" / "tradingview-capture-mcp" / "locks"
# Per-root state kept between batches: job index, requests, logs and success records.
JOBS_DIR = ".tradingview-capture-jobs"
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]
    os.fsync(fd)


def write_new(path: Path, data: bytes) -> str:
    """Create `path` with mode 0600 and return the SHA-256 of `data`; never overwrite."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    except FileExistsError as exc:
        raise CaptureError(OUTPUT_EXISTS, f"refusing to overwrite {path.name}", {"path": str(path)}) from exc
    try:
        _write_all(fd, data)
    finally:
        os.close(fd)
    return sha256_bytes(data)


def dumps_json(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_json_new(path: Path, value: Any) -> str:
    return write_new(path, dumps_json(value))


def replace_json(path: Path, value: Any) -> None:
    """Atomically replace a progress file; the only kind of file this tool rewrites."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
    try:
        _write_all(fd, dumps_json(value))
    finally:
        os.close(fd)
    os.replace(tmp, path)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def make_dir_new(path: Path) -> None:
    try:
        path.mkdir(mode=DIR_MODE)
    except FileExistsError as exc:
        raise CaptureError(OUTPUT_EXISTS, f"{path.name} already exists", {"path": str(path)}) from exc
    os.chmod(path, DIR_MODE)


def ensure_dir(path: Path) -> None:
    path.mkdir(mode=DIR_MODE, exist_ok=True)
    os.chmod(path, DIR_MODE)


def resolve_inside_root(root: Path, value: str | Path) -> Path:
    """Resolve an absolute path whose parent exists inside `root`; the leaf may not exist yet."""
    candidate = Path(value).expanduser()
    if not candidate.is_absolute() or candidate.name in ("", ".", ".."):
        raise CaptureError(INVALID_ARGUMENT, "the path must be absolute", {"path": str(value)})
    try:
        parent = candidate.parent.resolve(strict=True)
    except FileNotFoundError as exc:
        raise CaptureError(INVALID_ARGUMENT, "the parent directory must exist", {"path": str(value)}) from exc
    resolved = parent / candidate.name
    real_root = root.resolve()
    if parent != real_root and real_root not in parent.parents:
        raise CaptureError(
            OUTPUT_OUTSIDE_ROOT, "the path must be inside the output root", {"path": str(resolved)}
        )
    if resolved.is_symlink():
        raise CaptureError(OUTPUT_OUTSIDE_ROOT, "the path must not be a symlink", {"path": str(resolved)})
    return resolved


def safe_name(code: str) -> str:
    """Folder name for a TradingView code, e.g. BINANCE:BTCUSDT.P -> BINANCE_BTCUSDT.P."""
    return _UNSAFE.sub("_", code)


def stamp(moment: datetime | None = None) -> dict[str, Any]:
    """A timestamp in both forms the outputs use: local ISO 8601 with offset, and UNIX seconds."""
    moment = moment or datetime.now().astimezone()
    return {"iso": moment.isoformat(timespec="milliseconds"), "unix": round(moment.timestamp(), 3)}


class _FileLock:
    """An exclusive flock on one file that never waits: held, or BATCH_LOCKED."""

    path: Path
    busy = "another capture is running"

    def __init__(self) -> None:
        self._fd: int | None = None

    def _open(self) -> int:
        return os.open(self.path, os.O_RDWR | os.O_CREAT, FILE_MODE)

    def _held(self) -> dict[str, Any]:
        """What BATCH_LOCKED says about the lock somebody else holds."""
        return {"lock": str(self.path)}

    def acquire(self) -> None:
        fd = self._open()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise CaptureError(BATCH_LOCKED, self.busy, self._held()) from exc
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


class BatchLock(_FileLock):
    """One capture at a time per output root, held with flock for the whole batch."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.path = root / LOCK_NAME


class DesktopLock(_FileLock):
    """One capture at a time per TradingView Desktop, which its debugging port names.

    The output root's lock cannot see a capture started from another config file with another root, and two
    captures switching one tab at the same time left it refusing every later change of resolution
    (TradingView Desktop 3.5.1, 2026-12-31). So this lock sits in one folder for the user, whatever the config
    says, and whoever drives the desktop takes it: a capture, the doctor and reopen-layout."""

    # The answer says what to do: it reaches every caller, while a client may cut the server's instructions.
    busy = (
        "another capture is using this TradingView Desktop: wait for it to finish, or read a batch that "
        "already exists; another config file or output root does not get around it"
    )

    def __init__(self, port: int) -> None:
        super().__init__()
        self.port = port
        self.path = DESKTOP_LOCKS / f"port-{port}.lock"

    def _held(self) -> dict[str, Any]:
        return {"port": self.port}  # the desktop; callers keep error details, so no path under the home

    def _open(self) -> int:
        try:
            try:
                # flock needs no write access, so a process that may only read this folder still takes part.
                return os.open(self.path, os.O_RDONLY)
            except FileNotFoundError:
                self.path.parent.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
                return os.open(self.path, os.O_RDWR | os.O_CREAT, FILE_MODE)
        except OSError as exc:
            # Going on without the lock is how two captures came to share one tab.
            raise CaptureError(
                INTERNAL_ERROR,
                "the lock of this TradingView Desktop cannot be opened, so nothing is captured; it is "
                f"{self.path.name} in ~/.config/tradingview-capture-mcp/locks",
                {"port": self.port, "error": type(exc).__name__},
            ) from exc


def _is_held(lock: _FileLock) -> bool:
    try:
        lock.acquire()
    except CaptureError as exc:
        if exc.code != BATCH_LOCKED:
            raise  # a lock that cannot be opened is not a free one
        return True
    lock.release()
    return False


def lock_is_held(root: Path) -> bool:
    return _is_held(BatchLock(root))


def desktop_is_busy(port: int) -> bool:
    return _is_held(DesktopLock(port))
