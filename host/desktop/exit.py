"""Leave the desktop process without tearing down the CLR.

The desktop's own cleanup finishes inside :meth:`host.desktop.app.Desktop.run`: its windows are destroyed, the tray
is stopped, the bridge is closed, the Host it started is waited for and its job and mutex are released. What is
left afterwards is CPython's shutdown of Python.NET. On some machines that shutdown raises inside the CLR while
the interpreter is already finalising ("Exception.ToString() failed", process exit code 0xE0434352), which turns
a finished quit into a crash. Flushing what was logged and leaving with the real exit code keeps the log intact
and makes quitting deterministic; nothing after this point has anything left to clean up.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
from typing import NoReturn


def leave(code: int) -> NoReturn:
    """End this process with ``code`` after the log and standard streams are written out."""
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()
    os._exit(code)
