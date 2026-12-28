"""The helper process of `report_helper.py`: answers calls into `solver/`.

Started as a script, never imported by Nimbus. It gives Nimbus's package a name
without running its `__init__`, so nothing of Home Assistant is loaded.
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import os
import pickle
import sys
import types


class _ToParent(logging.Handler):
    def __init__(self, send) -> None:
        super().__init__()
        self._send = send

    def emit(self, record: logging.LogRecord) -> None:
        text = record.getMessage()
        if record.exc_info:
            text += "\n" + logging.Formatter().formatException(record.exc_info)
        self._send(("log", record.name, record.levelno, text))


def _name_package(package: str, folder: str) -> None:
    if not package:  # flat imports, as the tests use them
        sys.path.append(folder)
        return
    names = package.split(".")
    for depth in range(len(names), 0, -1):
        module = types.ModuleType(".".join(names[:depth]))
        module.__path__ = [folder]
        sys.modules[module.__name__] = module
        folder = os.path.dirname(folder)


def main() -> None:
    # Answers go out on a private copy of stdout: the solver library prints
    # there itself, and one stray line would garble them.
    answers = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    asked = sys.stdin.buffer

    def send(message: tuple) -> None:
        answers.write(pickle.dumps(message))
        answers.flush()

    setup = pickle.load(asked)
    with contextlib.suppress(AttributeError, OSError):
        os.nice(19)  # below everything else on the machine
    sys.path.extend(p for p in setup["path"] if p not in sys.path)
    _name_package(setup["package"], setup["folder"])
    logging.basicConfig(level=setup["level"], handlers=[_ToParent(send)])

    while True:
        try:
            module, name, args, kwargs = pickle.load(asked)
        except EOFError:
            return
        try:
            answer = (
                "result",
                getattr(importlib.import_module(module), name)(*args, **kwargs),
            )
        except Exception as err:  # noqa: BLE001 -- the caller's to handle
            answer = ("raised", err)
            try:
                pickle.loads(pickle.dumps(err))
            except Exception:  # noqa: BLE001 -- an error that does not travel
                answer = ("raised", RuntimeError(f"{type(err).__name__}: {err}"))
        send(answer)


if __name__ == "__main__":
    main()
