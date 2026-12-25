"""What a helper release is made of, file by file.

One list, read by tools/package.py to build the archive and by install.py to
copy a release into its home. The archive is flat - install.py sits at its
root - so after unzipping it into Downloads the installer's own folder is
Downloads, and copying that folder whole took everything else in it along.

Standard library only, and no imports from the rest of the package: install.py
loads this file by path, before anything is installed anywhere.
"""

# Name in the archive -> where it lives in a checkout.
RELEASE_FILES = {
    "absh_host.py": "native/absh_host.py",
    "install.py": "native/install.py",
    # identity.py derives the Chrome extension id from the pinned key; without
    # it the archive cannot register the Chrome host.
    "identity.json": "extension/identity.json",
    "identity.py": "extension/identity.py",
    # The helper's dependencies, pinned by hash, which absh/runtime.py
    # installs into the helper's own Python environment.
    "absh/requirements.txt": "absh/requirements.txt",
    # And the pinned pip that installs them, which a new environment's own
    # pip may be too old to do (absh/requirements-pip.in).
    "absh/requirements-pip.txt": "absh/requirements-pip.txt",
}

# The host is a thin shim over this package, so the package travels with it or
# the browser launches a helper that cannot import itself. Its top-level .py
# files are what ship.
RELEASE_PACKAGE = "absh"


def release_files(base):
    """The archive names of a release unpacked at base, as base-relative
    POSIX paths: the fixed files, then the package's modules."""
    from pathlib import Path
    base = Path(base)
    names = list(RELEASE_FILES)
    names += sorted(f"{RELEASE_PACKAGE}/{p.name}"
                    for p in (base / RELEASE_PACKAGE).glob("*.py"))
    return names
