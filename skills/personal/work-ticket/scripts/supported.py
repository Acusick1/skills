"""Stops an old Python with a clear message. Imported before anything it cannot
run, so the two commands' own files must stay readable to Python 3.9, which macOS
still ships as `python3`."""

import sys

if sys.version_info < (3, 11):  # noqa: UP036
    sys.exit(
        f"{sys.argv[0]} needs Python 3.11 or newer, but {sys.executable} is "
        f"{sys.version_info.major}.{sys.version_info.minor}. Put a newer python3 "
        "first on PATH, or run this with one."
    )
