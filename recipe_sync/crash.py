"""Named points where the tests can kill the process, as a power cut would.

Set RECIPE_SYNC_CRASH_AT to a point's name and the process exits at once
(os._exit: no cleanup, no finally blocks, no flushing) the first time it gets
there. Without the variable this does nothing.
"""

from __future__ import annotations

import os

CRASH_EXIT_CODE = 99

POINTS = (
    "snapshot-committed",     # snapshot commit written, branch not moved yet
    "snapshot-main-updated",  # branch moved, folder state not recorded yet
    "merge-committed",        # merge commit written, branch not moved yet
    "merge-main-updated",     # branch moved to the merge, not pushed yet
    "pushed",                 # GitHub has the commit, not recorded locally yet
    "apply-temp-written",     # new version written to a hidden temp file
    "apply-old-moved",        # old version moved aside: the file is missing
    "apply-new-linked",       # new version in place, old one not removed yet
    "apply-before-base",      # every file written, folder state not recorded
)


def crashpoint(name: str) -> None:
    if os.environ.get("RECIPE_SYNC_CRASH_AT") == name:
        os._exit(CRASH_EXIT_CODE)
