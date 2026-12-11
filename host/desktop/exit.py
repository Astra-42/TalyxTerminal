"""End the desktop process after its cleanup, without interpreter teardown.

The desktop's own cleanup finishes inside :meth:`host.desktop.app.Desktop.run`: its windows are destroyed, the tray
is stopped, the bridge is closed, the Host it started is waited for and its job and mutex are released. What is
left after that is CPython finalisation, which includes Python.NET's own shutdown. On the machine that reported
this defect that shutdown raises inside the CLR after the cleanup has already finished (exit code 0xE0434352,
WER ``Python.Runtime.InternalPythonnet``, "Exception.ToString() failed"). Trying to run that shutdown earlier does
not help: it is the same code path and it crashed there too, with nothing Python can catch.

So a completed desktop quit ends the process here instead, with the code the cleanup produced. This deliberately
skips ``atexit`` handlers, the CLR teardown and interpreter finalisation; it is confined to the end of
``Desktop.run()``, where the only remaining work is exactly that teardown, and it is never used for startup
failures, a second instance handing over, or any path that still has work to clean up - those keep the ordinary
``SystemExit`` and their real exit codes and diagnostics.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
from typing import NoReturn

log = logging.getLogger("talyx.desktop")


def leave(code: int) -> NoReturn:
    """End this process with ``code`` after the log and standard streams are written out.

    Callers must have finished their cleanup: nothing after this point runs, so ``atexit`` handlers and the CLR's
    own shutdown are skipped on purpose.
    """
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()
    os._exit(code)