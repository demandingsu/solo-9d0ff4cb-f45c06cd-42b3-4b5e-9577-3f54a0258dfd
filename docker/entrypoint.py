"""Honour a graceful stop without losing confirmed writes.

SIGTERM: stop accepting connections, finish in-flight requests, exit 0.
SIGINT:  the same.
A hard stop (SIGKILL) is not handled here: it is exactly the scenario the
storage layer is designed for.  Whatever was not committed is rolled back by
SQLite on the next start; whatever was committed is there.
"""

import os
import signal
import sys

sys.path.insert(0, "/app")

from tape.server import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
