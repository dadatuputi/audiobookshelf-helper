"""Swapping a finished file into place.

On Windows a file another process has open - the other helper reading it,
an editor, a virus scanner looking at what just changed - cannot be
replaced, and os.replace raises PermissionError. That lasts a moment, so
try again for about 150 ms before giving up. Elsewhere PermissionError means
the folder is not writable, and the few retries cost no more than that.

Shared by the settings file and the player's index, which are both written
to a temporary file and swapped in.
"""
import os
import time

DELAYS = (0.01, 0.02, 0.04, 0.08)


def replace(src, dst):
    for delay in DELAYS:
        try:
            return os.replace(src, dst)
        except PermissionError:
            time.sleep(delay)
    return os.replace(src, dst)
