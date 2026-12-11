"""End the desktop process at its true boundary, once every application-level ``finally`` has run.

CPython's finalisation includes Python.NET's shutdown. On the machine that reported this defect that shutdown
raises inside the CLR after the desktop's own cleanup has finished (exit code 0xE0434352, WER
``Python.Runtime.InternalPythonnet``, "Exception.ToString() failed"). Running that shutdown earlier was tried and
rejected: it is the same code path, and it crashed there too, with nothing Python can catch.

So the outermost entry points decide at the end of their own ``finally`` - after the desktop entry's dev frontend
and single-instance lock, and the launcher's log, have been closed - whether the process may end through
interpreter finalisation:

* if Python.NET was loaded (this process built a WebView2 window), it may not: the process leaves with ``leave``,
  which flushes the log and calls ``os._exit``. That skips ``atexit`` handlers and the CLR teardown on purpose;
  it happens only after all application cleanup has finished and been reported;
* if it was never loaded (startup failure before the window, a second instance handing over, ``--uninstall``),
  the ordinary ``SystemExit`` is raised and CPython's normal teardown runs.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
from typing import NoReturn

log = logging.getLogger("talyx.desktop")


def clr_loaded() -> bool:
    """Whether Python.NET was loaded in this process (its shutdown is what crashes here)."""
    return "pythonnet" in sys.modules or "clr" in sys.modules


def leave(code: int) -> NoReturn:
    """End this process with ``code`` after the log and standard streams are written out.

    Skips ``atexit`` handlers and the CLR/interpreter teardown by design; callers must be at the process boundary
    with all application cleanup finished.
    """
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()
    os._exit(code)


def finish(code: int) -> NoReturn:
    """End the process at its outer boundary with ``code``: deliberately when the CLR is loaded, otherwise normally."""
    # The final line is best effort: the log may already be closed by the time the boundary is reached, and a closed
    # log must never turn a finished exit into an exception.
    with contextlib.suppress(Exception):
        log.info("Desktop process ends with code %s (Python.NET loaded: %s)", code, clr_loaded())
    if clr_loaded():
        log.info("Leaving without interpreter finalisation; Python.NET is loaded and its shutdown crashes here")
        leave(code)
    raise SystemExit(code)