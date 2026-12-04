"""Thread-safe and process-safe file mutex lock for MS Word COM operations."""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from logger_util import get_logger

logger = get_logger("lock_util")

DEFAULT_LOCK_PATH = Path(__file__).resolve().parent / "scratch" / "word_com.lock"
_THREAD_LOCKS: dict[Path, threading.Lock] = {}
_REGISTRY_LOCK = threading.Lock()


class LockTimeoutError(TimeoutError):
    """Raised when the COM mutex lock cannot be acquired within the timeout."""


def _get_thread_lock(lock_path: Path) -> threading.Lock:
    resolved = lock_path.resolve()
    with _REGISTRY_LOCK:
        if resolved not in _THREAD_LOCKS:
            _THREAD_LOCKS[resolved] = threading.Lock()
        return _THREAD_LOCKS[resolved]


def _try_acquire_file_lock(fd: int) -> bool:
    """Attempt non-blocking exclusive 1-byte OS file lock."""
    if os.name == "nt":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    else:
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False


def _release_file_lock(fd: int) -> None:
    """Release OS file lock safely."""
    if os.name == "nt":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


@contextmanager
def word_com_lock(
    lock_path: Path | None = None,
    timeout_seconds: float = 120.0,
    poll_interval_seconds: float = 0.2,
) -> Iterator[None]:
    """Acquire an exclusive thread + file lock to serialize Windows Word COM access."""
    target = (lock_path or DEFAULT_LOCK_PATH).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)

    thread_lock = _get_thread_lock(target)
    deadline = time.monotonic() + max(timeout_seconds, 0.0)

    acquired_thread = thread_lock.acquire(timeout=max(timeout_seconds, 0.0))
    if not acquired_thread:
        raise LockTimeoutError(f"Timed out waiting for thread lock on {target}")

    fd: int | None = None
    try:
        fd = os.open(target, os.O_CREAT | os.O_RDWR, 0o600)
        # Ensure at least 1 byte exists for msvcrt byte-range locking on Windows.
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"0")

        while not _try_acquire_file_lock(fd):
            if time.monotonic() >= deadline:
                raise LockTimeoutError(
                    f"Timed out waiting {timeout_seconds:.1f}s for Word COM lock at {target}"
                )
            time.sleep(poll_interval_seconds)

        logger.debug("Acquired Word COM lock: %s", target)
        yield
    finally:
        if fd is not None:
            try:
                _release_file_lock(fd)
            finally:
                os.close(fd)
                logger.debug("Released Word COM lock: %s", target)
        thread_lock.release()
