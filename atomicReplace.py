# SPDX-License-Identifier: MIT
"""One atomic-replace policy for the files several processes read and write.

Windows fails a rename while another handle still has the destination open (WinError 5,
32 or 33) instead of queueing it; the handle is usually gone a few milliseconds later.
The settings, caches and handoff files here are read by the dashboard, the proxy and the
launcher at the same time, so without the retry a single status read turns into a lost
save or a silently missing cache.
"""
import os
import random
import time

# Bounded: a permanent failure must surface quickly, not hold a request for a second.
ATTEMPTS = 4
TRANSIENT_WINERRORS = (5, 32, 33)  # ERROR_ACCESS_DENIED, _SHARING_VIOLATION, _LOCK_VIOLATION


def replace(source, target):
    """os.replace, retried while the destination is briefly held open.

    Raises the last OSError when every attempt fails, exactly like os.replace, so callers
    keep their own error handling (swallow for caches, report for settings).
    """
    for attempt in range(ATTEMPTS):
        try:
            os.replace(source, target)
            return
        except OSError as error:
            if getattr(error, "winerror", None) not in TRANSIENT_WINERRORS or attempt == ATTEMPTS - 1:
                raise
            time.sleep(0.05 * (2 ** attempt) + random.uniform(0, 0.01))
