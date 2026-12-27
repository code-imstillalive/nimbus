"""The daily reports' heavy maths, in a helper process of its own (nimbus #2891).

Scoring yesterday replays the day in about a hundred small plans. Inside Home
Assistant that shares one interpreter lock with the live plan and with Home
Assistant itself: on a slow machine both stood still for minutes, once a day.

Four calls into `solver/` do that work (`run()` below marks them). `solver/`
imports nothing from Home Assistant, so the helper process loads only that
folder: it starts fast, stays small, runs at the lowest priority, and ends when
the reports are done. What the reports read and publish stays here.

`helper()` opens the session, `run()` sends one call. With no session open, or
if the helper cannot start on this machine, the call runs here as it always
did: a score that arrives slowly is better than none.
"""

from __future__ import annotations

import contextlib
import logging
import os
import pickle
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from typing import Any

_LOGGER = logging.getLogger(__name__)

_HERE = os.path.dirname(os.path.abspath(__file__))
_CHILD = os.path.join(_HERE, "report_helper_child.py")

#: Turned on by solver_runtime inside Home Assistant. Off, every call runs here.
ENABLED = False

#: One helper at a time, whoever asks: the reports, or a card asking for a day.
_ONE_AT_A_TIME = threading.Lock()
_SESSION = threading.local()
_OPEN: set[_Helper] = set()
_SAID: set[str] = set()


class Stopped(BaseException):
    """Nimbus is unloading or Home Assistant is stopping: leave the report
    unfinished. A BaseException, so a report's own "this step failed, carry
    on" handling cannot turn it into a wrong figure."""


class _Unavailable(Exception):
    """The helper could not be started, or it ended before it answered."""


def _package_of(module: str) -> str:
    """`a.b.solver.network` -> `a.b`; `solver.network` -> `` (flat imports)."""
    return module[: module.rindex("solver.")].rstrip(".")


class _Helper:
    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._holds_turn = False
        self._broken = False
        self._stopped = False

    def call(self, fn: Callable, args: tuple, kwargs: dict) -> Any:
        if self._stopped:
            raise Stopped
        if not self._broken:
            try:
                return self._ask(fn, args, kwargs)
            except _Unavailable as err:
                if self._stopped:
                    raise Stopped from err
                self._broken = True
                self._end()
                _LOGGER.log(
                    logging.DEBUG if "unavailable" in _SAID else logging.WARNING,
                    "Nimbus: the daily reports' helper process is not available "
                    "(%s). They are worked out inside Home Assistant instead",
                    err,
                )
                _SAID.add("unavailable")
        return fn(*args, **kwargs)

    def _ask(self, fn: Callable, args: tuple, kwargs: dict) -> Any:
        if self._proc is None:
            self._start(_package_of(fn.__module__))
        proc = self._proc
        assert proc is not None and proc.stdin and proc.stdout
        try:
            # Whole before it is sent: half a message would leave the helper waiting.
            job = pickle.dumps((fn.__module__, fn.__qualname__, args, kwargs))
            proc.stdin.write(job)
            proc.stdin.flush()
            while True:
                kind, *rest = pickle.load(proc.stdout)
                if kind != "log":
                    break
                name, level, text = rest
                logging.getLogger(name).log(level, "%s", text)
        except Exception as err:  # any broken pipe, half message or unpicklable input
            raise _Unavailable(f"{type(err).__name__}: {err}") from err
        if kind == "raised":
            raise rest[0]
        return rest[0]

    def _start(self, package: str) -> None:
        _ONE_AT_A_TIME.acquire()
        self._holds_turn = True
        if self._stopped:
            raise Stopped
        if not sys.executable:
            raise _Unavailable("no Python interpreter to start")
        try:
            self._proc = subprocess.Popen(
                # -P: this folder holds a select.py and a time.py of Home
                # Assistant's making, which must not stand in for Python's own.
                [sys.executable, "-P", _CHILD],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            assert self._proc.stdin
            pickle.dump(
                {
                    "package": package,
                    "folder": _HERE,
                    "path": [p for p in sys.path if p and p != _HERE],
                    "level": logging.getLogger(package or "solver").getEffectiveLevel(),
                },
                self._proc.stdin,
            )
        except OSError as err:
            raise _Unavailable(str(err)) from err

    def stop(self) -> None:
        self._stopped = True
        if self._proc is not None:
            self._proc.kill()

    def _end(self) -> None:
        proc, self._proc = self._proc, None
        try:
            if proc is not None:
                with contextlib.suppress(OSError):
                    if proc.stdin:
                        proc.stdin.close()  # the helper ends when its input does
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                if proc.stdout:
                    proc.stdout.close()
        finally:
            if self._holds_turn:
                self._holds_turn = False
                _ONE_AT_A_TIME.release()


@contextlib.contextmanager
def helper() -> Iterator[None]:
    """Calls marked with `run()` in this thread go to one helper process, which
    starts at the first of them and ends with this block."""
    if not ENABLED or getattr(_SESSION, "helper", None) is not None:
        yield
        return
    mine = _SESSION.helper = _Helper()
    _OPEN.add(mine)
    try:
        yield
    finally:
        _SESSION.helper = None
        _OPEN.discard(mine)
        mine._end()


def run(fn: Callable, *args: Any, **kwargs: Any) -> Any:
    """`fn(*args, **kwargs)`, for an `fn` of `solver/`: in this thread's helper
    process when it has one, else here. Same code, same numbers, same errors."""
    mine = getattr(_SESSION, "helper", None)
    return fn(*args, **kwargs) if mine is None else mine.call(fn, args, kwargs)


def stop_all() -> None:
    """End every helper now, without waiting (unload, Home Assistant stopping)."""
    for mine in list(_OPEN):
        mine.stop()
