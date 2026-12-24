"""A disk that opens a name in either Unicode form, for tests on Linux.

APFS, and Chrome's folder access on a Mac, keep the form a name was written
in but find it by either: asking for "й" composed (NFC) finds a file listed
decomposed (NFD). Linux's filesystems tell the two apart. Code that asks
whether a name exists, rather than reading the folder's listing, so gets
different answers on the two, and the macOS CI runner once caught a pull that
named a book by its record's form there and by the listed one here.

normalization_blind() makes the lookups behave as APFS's do, so a Linux run
catches that too. case_blind() also takes "Old A" and "old a" for one name,
as FAT and exFAT player cards do, and a Mac's own disks. It covers looking a name up (stat, exists, is_file,
is_dir); a file opened for writing under the other form still gets a second
entry here, which shows up in the tree a test compares.
"""
import contextlib
import os
import stat as stat_mod
import unicodedata
from pathlib import Path
from unittest import mock


def _nfc(s):
    return unicodedata.normalize("NFC", s)


def _nfc_lower(s):
    return _nfc(s).lower()


def case_blind():
    """normalization_blind, and blind to letter case too."""
    return normalization_blind(_nfc_lower)


@contextlib.contextmanager
def normalization_blind(fold=_nfc):
    real_stat = os.stat

    def other_form(path):
        p = Path(os.fspath(path))
        try:
            names = os.listdir(p.parent)
        except OSError:
            return None
        return next((p.parent / n for n in sorted(names)
                     if n != p.name and fold(n) == fold(p.name)), None)

    def fake_stat(path, *a, **kw):
        try:
            return real_stat(path, *a, **kw)
        except FileNotFoundError:
            if isinstance(path, int):
                raise
            alt = other_form(path)
            if alt is None:
                raise
            return real_stat(alt, *a, **kw)

    def exists(path, *a, **kw):
        try:
            fake_stat(path)
        except (OSError, ValueError):
            return False
        return True

    def is_mode(test):
        def check(path, *a, **kw):
            try:
                return test(fake_stat(path).st_mode)
            except (OSError, ValueError):
                return False
        return check

    isfile, isdir = is_mode(stat_mod.S_ISREG), is_mode(stat_mod.S_ISDIR)
    # Each spelling a Python 3.9 to 3.14 pathlib or os.path may go through:
    # Path.stat once held its own reference to os.stat, and on Windows
    # os.path.exists and its kin are separate C functions.
    with mock.patch.object(os, "stat", fake_stat), \
            mock.patch.object(os.path, "exists", exists), \
            mock.patch.object(os.path, "isfile", isfile), \
            mock.patch.object(os.path, "isdir", isdir), \
            mock.patch.object(Path, "stat", lambda self, **kw: fake_stat(self, **kw)), \
            mock.patch.object(Path, "exists", lambda self, **kw: exists(self)), \
            mock.patch.object(Path, "is_file", lambda self, **kw: isfile(self)), \
            mock.patch.object(Path, "is_dir", lambda self, **kw: isdir(self)):
        yield
