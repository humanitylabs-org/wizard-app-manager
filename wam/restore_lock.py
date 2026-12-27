"""One lock between a restore (`wam backup import` / `undo`) and what starts apps by itself (#1846).

While an import or undo swaps app data, the network and connections watches of `wam serve` and the hourly app updates
must not restart those apps or rewrite their overrides and grants: a restarted app writes into the data being put back.

The lock is a flock on the Runtipi folder itself: taking it creates nothing, no restore ever moves that folder, and the
kernel drops it when a process dies, so a killed restore never leaves the watches waiting.
"""
from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager
from pathlib import Path

WAIT_S = 15 * 60      # a restore waits this long for an app restart or app update that is already going


class RestoreBusy(RuntimeError):
    """Something is still restarting or updating apps; the restore has not changed anything."""


class Hold:
    """What `replacing` yields. `release()` lets the watches go on before the block ends (the data is back)."""

    def __init__(self, fd: int) -> None:
        self.fd: int | None = fd

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _open(root: Path) -> int:
    return os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))


@contextmanager
def replacing(root: Path, timeout: float = WAIT_S, log=None, sleep=time.sleep):
    """The restore's side: nothing below starts apps by itself until release(). Waits for a step already going."""
    held = Hold(_open(root))
    try:
        deadline, told = time.monotonic() + timeout, False
        while True:
            try:
                fcntl.flock(held.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RestoreBusy("Wizard is still restarting or updating apps; nothing was changed. "
                                      "Try again when it is done") from None
            if log and not told:
                log("waiting for an app restart or update that is already going")
                told = True
            sleep(0.5)
        yield held
    finally:
        held.release()


@contextmanager
def no_restore(root: Path | None, wait: bool = True):
    """The other side: yields True while no restore replaces app data, and holds one off until the block ends.
    `wait=False` yields False at once when a restore is going."""
    try:
        fd = _open(root) if root is not None else None
    except OSError:       # no Runtipi folder here (or not readable): no restore can be using it
        fd = None
    if fd is None:
        yield True
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | (0 if wait else fcntl.LOCK_NB))
            free = True
        except BlockingIOError:
            free = False
        yield free
    finally:
        os.close(fd)
