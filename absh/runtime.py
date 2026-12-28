"""The helper's own Python environment: where it is, whether it is ready, and
building it.

The helper's dependencies (absh/requirements.txt: PyNaCl for release
signatures, keyring for the API key) are installed into a virtual environment
of its own, under the install, from that file's version and sha256 pins
(`pip install --require-hashes`). Nothing is installed into the Python the
helper was installed with, and nothing it brings can shadow a dependency.

    <install>/absh-venv/<key>/        one environment per requirements file
                                      and Python version
    <install>/absh-venv/current       the <key> the launcher should run

One per key, not one environment changed in place, because an update that
changes the requirements has to build the next environment while the helper
is running from the current one: Windows will not replace a loaded .pyd or
rename a folder a running python.exe lives in. A new key gets a new folder,
`current` moves to it once it is complete, and the old one is removed when
nothing is using it.

Who builds it:
  - install.py, during the install, in the foreground.
  - `absh update`, after swapping the files and before the self-check, so an
    update whose environment cannot be built is put back.
  - The helper itself, in a detached process, when it starts without a ready
    environment: after an update from a release that predates this file (its
    updater knows nothing of environments), after the Python it was built
    with goes away or becomes another version under the same path, or when
    an install could not build one.

An environment is made from the interpreter's versioned name, python3.13
rather than the python3 link beside it (_versioned), so a package manager
moving python3 to the next minor version leaves it working - the updater,
which needs it to check a release's signature, included - for as long as
that version stays installed. Only once it is removed is the environment
rebuilt for the new one.

Until one is ready the helper runs on the Python it was started with, and
does without: the API key stays in the config file (absh/config.py), and
`absh update` refuses with the reason (absh/signing.py), because a release
it cannot check is a release it will not install.

Standard library only, and no imports from the rest of the package:
absh_host.py and install.py load this before the environment exists, and run
it as a script to build one.
"""
import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ENV_DIR = "absh-venv"
POINTER = "current"
STAMP = "absh-ready.json"
# The interpreter an environment was made from, one line, in each
# environment's folder. The launchers read it (the .bat cannot read JSON),
# and take the environment only while that interpreter is still there.
BASE = "absh-base"
FAILURE = "last-failure.json"
LOG = "build.log"
# Earlier builds' logs kept beside it, as build.log.1 (the last) and on.
LOGS_KEPT = 3
# Held with an OS lock for as long as a build runs (_lock). Not
# "build.lock", the name of the PID-file lock of releases before it: one of
# those, left by a builder that was killed, would otherwise be mistaken for
# a live build by a release that goes back to that scheme.
LOCK = "build.flock"

# A build that failed is not tried again by the helper on its own until this
# has passed, so a machine with no network does not start pip on every
# request. The installer and `absh update` always try.
RETRY_AFTER = 6 * 3600
BUILD_TIMEOUT = 15 * 60

# Set in the process this module re-executes into, so a mistake here can
# never loop.
_REEXEC = "ABSH_RUNTIME_REEXEC"


class EnvError(Exception):
    """Why the environment could not be built, in words a person can act on."""


def install_root():
    """The folder holding absh_host.py and the absh package."""
    return Path(__file__).resolve().parent.parent


def requirements(root):
    return Path(root) / "absh" / "requirements.txt"


def pip_requirements(root):
    """The pinned pip that installs requirements(root); see
    absh/requirements-pip.in for why a build does not use the one it finds."""
    return Path(root) / "absh" / "requirements-pip.txt"


def env_base(root):
    return Path(root) / ENV_DIR


def key_for(root, version=None, implementation=None):
    """Which environment the given Python wants: a hash of the requirements
    file and the interpreter's major.minor. None without a requirements file
    (a release from before this module, or a damaged install)."""
    try:
        data = requirements(root).read_bytes()
    except OSError:
        return None
    try:
        pip = pip_requirements(root).read_bytes()
    except OSError:
        pip = b""                               # build() refuses; the key only names it
    version = version or sys.version_info[:2]
    implementation = implementation or sys.implementation.name
    h = hashlib.sha256()
    h.update(f"{implementation}-{version[0]}.{version[1]}\n".encode("ascii"))
    # Line endings normalised, so a checkout on Windows with autocrlf names
    # the same environment as the release archive.
    h.update(data.replace(b"\r\n", b"\n"))
    if pip:
        h.update(b"\0" + pip.replace(b"\r\n", b"\n"))
    return h.hexdigest()[:16]


def env_python(env):
    env = Path(env)
    if os.name == "nt":
        return env / "Scripts" / "python.exe"
    return env / "bin" / "python"


def _stamp(env):
    try:
        data = json.loads((Path(env) / STAMP).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def record_base(env, base):
    """Write which interpreter `env` was made from, for the launchers, in
    the line ending of `current` (pointer_newline)."""
    _write_atomic(Path(env) / BASE, f"{base}\n", newline=pointer_newline())


def recorded_base(env):
    try:
        text = (Path(env) / BASE).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    line = text.splitlines()[0].strip() if text.strip() else ""
    return line or None


def _venv_home(env):
    """pyvenv.cfg's `home`: the folder of the Python the venv runs."""
    return _venv_cfg(env, "home")


def _version(text):
    """(major, minor) from "3.12", "3.12.3" or "3.12.3.final.0", or None."""
    try:
        version = tuple(int(x) for x in str(text).split(".")[:2])
    except ValueError:
        return None
    return version if len(version) == 2 else None


def _venv_cfg(env, *names):
    """The first of `names` that pyvenv.cfg sets, or None."""
    try:
        text = (Path(env) / "pyvenv.cfg").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    found = {}
    for line in text.splitlines():
        name, sep, value = line.partition("=")
        if sep:
            found.setdefault(name.strip().lower(), value.strip())
    for name in names:
        if found.get(name):
            return found[name]
    return None


def _runs(env):
    """(implementation or None, (major, minor)) of the Python `env` runs
    now, or None where that cannot be told without running it.

    Not what it was built with: on POSIX its python is a link to the path
    it was made from. Builds use the versioned name now (_versioned), but
    one made before that, or from a Python with no versioned name beside
    it, links to an unversioned /usr/bin/python3 or
    /opt/homebrew/bin/python3, and `brew upgrade` or a distribution upgrade
    moves that path from 3.12 to 3.13. The environment then runs 3.13, with
    its packages in lib/python3.12, which 3.13 does not read. So: the
    running Python, from inside; from outside, the version in the name of
    the file the link ends at (python3.13), where it has one, and else
    pyvenv.cfg's.
    """
    if running_in(env):
        return sys.implementation.name, tuple(sys.version_info[:2])
    if os.name != "nt":
        name = Path(os.path.realpath(env_python(env))).name
        if name.startswith("python") and _version(name[len("python"):]):
            return None, _version(name[len("python"):])
    version = _version(_venv_cfg(env, "version_info", "version") or "")
    return (None, version) if version else None


def _built_for(stamp):
    """(implementation, (major, minor)) an environment was built for, from
    its stamp, or None."""
    version = _version(stamp.get("python"))
    if not version:
        return None
    return str(stamp.get("implementation") or "cpython"), version


def _moved_on(env, stamp):
    """"3.13" if `env` now runs another Python than it was built for (see
    _runs), else None."""
    built, now = _built_for(stamp), _runs(env)
    if not built or not now:
        return None
    if now[1] != built[1] or (now[0] and now[0] != built[0]):
        return f"{now[1][0]}.{now[1][1]}"
    return None


def ready_env(root, key=None):
    """The ready environment for this Python, or None.

    Ready means built to the end (the stamp is written last) for this key,
    and the Python it was made from is still there, and still the version
    it was built for (_runs). Its own python being there is not enough: on
    POSIX that is a link to the base Python, but on Windows it is a
    redirector, which stays when the base Python is uninstalled and then
    exits with "No Python at ...". So the base the launchers check (BASE)
    must exist, and so must pyvenv.cfg's `home`, the folder the redirector
    runs from. One that fails this is rebuilt with the Python the helper is
    running on, as if it had never been built.
    """
    key = key or key_for(root)
    if not key:
        return None
    env = env_base(root) / key
    stamp = _stamp(env)
    if not stamp or stamp.get("key") != key:
        return None
    if not env_python(env).exists():
        return None
    base = recorded_base(env)
    if not base or not Path(base).exists():
        return None
    home = _venv_home(env)
    if home and not Path(home).is_dir():
        return None
    if _moved_on(env, stamp):
        return None
    return env


def pointed_key(root):
    """The key `current` names, if it is one this module could have written."""
    try:
        key = (env_base(root) / POINTER).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    if len(key) != 16 or key.strip("0123456789abcdef"):
        return None
    return key


def current_env(root):
    """The environment the launcher runs, whichever Python it was built
    for: (env, None) if it is ready, or (None, why it cannot be used).

    For a command line started with another Python than the helper's - a
    `python3 -m absh.cli` where python3 is not the Python install.py ran
    with. That Python has no environment of its own (ready_env is per
    Python version), but the program is pure Python and runs as well in
    the helper's. It has to have been built from this copy's requirements,
    or it may lack what the code now imports.
    """
    key = pointed_key(root)
    if not key:
        return None, "none has been built yet"
    env = env_base(root) / key
    stamp = _stamp(env)
    if not stamp or stamp.get("key") != key:
        return None, f"{env} was not built to the end"
    built = _built_for(stamp)
    if not built or key_for(root, built[1], built[0]) != key:
        return None, ("it was built for other requirements than this copy's "
                      "(absh/requirements.txt)")
    if ready_env(root, key) is None:
        base = recorded_base(env) or stamp.get("base") or "unknown"
        now = _moved_on(env, stamp)
        if now:
            return None, (f"the Python it was made from ({base}) is Python {now} "
                          f"now, not {stamp.get('python')}")
        return None, f"the Python it was made from ({base}) is gone"
    return env, None


def running_in(env):
    try:
        return Path(sys.prefix).resolve() == Path(env).resolve()
    except OSError:
        return False


def _versioned(path, version):
    """`path` by its versioned name: python3.13 beside a python3 that is
    the same file, if there is one, else `path` as it is.

    An environment is made from, and its python links to, the path it is
    built with. python3 - /usr/bin/python3, /opt/homebrew/bin/python3 - is
    a link the package manager moves to the next minor version, and then
    the environment's packages, built for the old one, no longer load in
    the Python it runs, and the pinned wheels may not exist for the new one
    (cffi's are per minor version). python3.13 stays 3.13 for as long as it
    is installed; Homebrew and the distributions keep it beside the new
    one. Windows installs each version in a folder of its own already.
    """
    if os.name == "nt" or not path:
        return path
    path = str(path)
    name = f"python{version[0]}.{version[1]}"
    if Path(path).name == name:
        return path
    sibling = Path(path).with_name(name)
    try:
        if os.path.samefile(path, sibling):
            return str(sibling)
    except OSError:
        pass
    return path


def _stamp_base(stamp):
    """The interpreter to rebuild an environment from, by its stamp: the
    one it was made from, or None if that is gone. One made before builds
    used the versioned name (_versioned) recorded python3; if that has
    moved to another version, python3.X beside it is still the version
    this copy's pins were built and checked for."""
    base = stamp.get("base")
    if not base:
        return None
    version = _version(stamp.get("python"))
    if version and os.name != "nt":
        sibling = Path(base).with_name(f"python{version[0]}.{version[1]}")
        if os.access(sibling, os.X_OK):
            return str(sibling)
    return base if Path(base).exists() else None


def base_python():
    """The interpreter to build an environment from.

    Not an environment's own python: on POSIX that is a link to the real
    one, and an environment made from it would break when its parent is
    removed. Inside an environment this module built, the stamp says which
    interpreter it came from (_stamp_base); elsewhere it is the one running.
    """
    if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        stamp = _stamp(sys.prefix)
        base = _stamp_base(stamp) if stamp else None
        if base:
            return base
        base = getattr(sys, "_base_executable", None)
        if base and Path(base).exists() and Path(base).parent.parent != Path(sys.prefix):
            return base
        return os.path.realpath(sys.executable)
    return sys.executable


# ------------------------------------------------------------------ state
def last_failure(root):
    try:
        data = json.loads((env_base(root) / FAILURE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _record_failure(root, key, reason):
    base = env_base(root)
    try:
        base.mkdir(parents=True, exist_ok=True)
        _write_atomic(base / FAILURE, json.dumps(
            {"key": key, "time": time.time(), "reason": reason}) + "\n")
    except OSError:
        pass


def _lock(root):
    """Take the build lock without waiting: an open file the OS holds the
    lock on, for _unlock, or None while another process holds it.

    The standard library's file locks: flock on POSIX, msvcrt.locking on
    Windows. The OS releases them when the process holding one exits or is
    killed, so there is no stale lock to detect and nothing to take over.
    (filelock is the library form of the same calls, but this has to work
    before the environment that could hold it exists.) The file itself is
    never removed: between another process opening it and locking it, a
    removal would let a third create and lock a new file of the same name,
    and two builds would each hold a lock.
    """
    base = env_base(root)
    base.mkdir(parents=True, exist_ok=True)
    fh = open(base / LOCK, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def _unlock(fh):
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass                                    # closing it lets go as well
    fh.close()


def _building(root):
    """Whether another process holds the build lock."""
    try:
        if not (env_base(root) / LOCK).exists():
            return False
        fh = _lock(root)
    except OSError:
        return False
    if fh is None:
        return True
    _unlock(fh)
    return False


def _remove_orphans(root):
    """Remove the .<name>.<pid>.tmp folders and files that builds and
    atomic writes leave when their process is killed. Called with the build
    lock held, so no other build is running: every one of them but this
    process's own is left from one that ended."""
    try:
        entries = list(env_base(root).iterdir())
    except OSError:
        return
    mine = str(os.getpid())
    for p in entries:
        parts = p.name.split(".")
        if len(parts) < 4 or parts[0] != "" or parts[-1] != "tmp" or parts[-2] == mine:
            continue
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)
        else:
            try:
                p.unlink()
            except OSError:
                pass


def status(root=None):
    """{"state": ready | building | missing | failed, ...} for doctor and ping.

    "missing" with no reason is the normal state of a git checkout, whose
    dependencies are the developer's own environment's business.
    """
    root = Path(root or install_root())
    key = key_for(root)
    out = {"python": sys.executable}
    if not key:
        return {**out, "state": "missing",
                "reason": "this copy has no absh/requirements.txt"}
    env = ready_env(root, key)
    if env:
        return {**out, "state": "ready", "env": str(env), "active": running_in(env)}
    if _building(root):
        return {**out, "state": "building"}
    fail = last_failure(root)
    if fail and fail.get("key") == key:
        return {**out, "state": "failed", "reason": fail.get("reason") or "unknown"}
    return {**out, "state": "missing"}


# ------------------------------------------------------------------ build
def _write_atomic(path, text, newline="\n"):
    """`text` to `path` all at once. newline="" writes it as it is."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline=newline) as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _keep_logs(root):
    """Move the last build's log to build.log.1, and so on, so the next
    build does not overwrite it."""
    log = env_base(root) / LOG
    try:
        for i in range(LOGS_KEPT - 1, 0, -1):
            older = log.with_name(f"{LOG}.{i}")
            if older.exists():
                os.replace(older, log.with_name(f"{LOG}.{i + 1}"))
        if log.exists():
            os.replace(log, log.with_name(f"{LOG}.1"))
    except OSError:
        pass                                    # the next build overwrites it


def _why_word(reason):
    """A word for why a build failed, for absh.log, which holds names and
    short reasons but never paths or a tool's full output."""
    text = str(reason).lower()
    if "no matching distribution" in text or "could not find a version" in text:
        return "no wheel"
    if "do not match the hashes" in text or "hashes are required" in text:
        return "hash"
    if any(w in text for w in ("connection", "max retries", "temporary failure in name",
                               "network", "ssl", "timed out", "proxy")):
        return "network"
    if "took longer" in text:
        return "timeout"
    if "virtual environment" in text:
        return "venv"
    return "error"


def _run(argv, log, timeout, cwd):
    """Run one build step; its output goes to the log, its failure to an
    EnvError naming the step and the last thing it said.

    `argv` is [python, "-I", ...]: isolated mode keeps the folder the step
    runs in, PYTHON* variables and the user's site-packages out of it. With
    `cwd` the environment's own folder rather than wherever the helper was
    started, there is nothing there for a step to pick up either.
    """
    log.write(f"$ {' '.join(str(a) for a in argv)}\n")
    log.flush()
    try:
        p = subprocess.run([str(a) for a in argv], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout, cwd=str(cwd))
    except subprocess.TimeoutExpired:
        step = " ".join(str(a) for a in argv[2:4])
        raise EnvError(f"{Path(str(argv[0])).name} {step} took longer "
                       f"than {timeout // 60} minutes")
    except OSError as e:
        raise EnvError(f"could not run {argv[0]}: {e}")
    text = p.stdout.decode("utf-8", "replace")
    log.write(text)
    log.flush()
    if p.returncode != 0:
        last = [ln.strip() for ln in text.splitlines() if ln.strip()]
        raise EnvError(last[-1][:300] if last else f"exit status {p.returncode}")
    return text


QUARANTINE = "com.apple.quarantine"


def clear_quarantine(env, log=None, platform=None, remove=None):
    """Take macOS's quarantine flag off the files of a new environment.

    The helper is started by the browser, and macOS marks every file a
    browser's child process writes with com.apple.quarantine (Firefox and
    Chrome both ask for that). pip's files inherit it, and the first import
    of a compiled module from a wheel, such as PyNaCl's _sodium.abi3.so,
    then meets Gatekeeper: wheels from PyPI are ad hoc signed and never
    notarized, so it cannot pass, and macOS shows "Apple could not verify
    ... is free of malware" while the import hangs. A build started from a
    Terminal (install.py) writes no flag, which is why only builds the
    helper starts itself hit this.

    The environment is a folder this build made: what venv copied from the
    base Python (pyvenv.cfg, the activate scripts, its bundled pip), and
    what the pinned pip installed from wheels whose sha256 the signed
    release pins (--require-hashes, --only-binary). The native code in it
    is all of the latter, so the release signature already vouches for it. Gatekeeper has nothing to add for them: it
    would refuse them all. Only the quarantine attribute is removed, only in
    `env`, never following a link out of it; anything else the build did
    not write keeps its flag. A file the attribute cannot be removed from
    is noted in the log and left; the import check that follows says
    whether that matters.
    """
    if (platform or sys.platform) != "darwin":
        return 0
    remove = remove or _removexattr()
    if remove is None:
        if log:
            log.write("could not load removexattr; quarantine flags left in place\n")
        return 0
    cleared = 0
    env = Path(env)
    for top, dirs, files in os.walk(env, followlinks=False):
        for name in dirs + files:
            path = os.path.join(top, name)
            try:
                if remove(path):
                    cleared += 1
            except OSError as e:
                if log:
                    log.write(f"could not clear the quarantine flag of {path}: {e}\n")
    try:
        if remove(str(env)):
            cleared += 1
    except OSError as e:
        if log:
            log.write(f"could not clear the quarantine flag of {env}: {e}\n")
    if log:
        log.write(f"cleared macOS's quarantine flag from {cleared} paths of the new environment\n")
        log.flush()
    return cleared


def _removexattr():
    """A function removing QUARANTINE from one path, not following a final
    link: True if it was there, False if not, OSError otherwise. None if
    the C library cannot be loaded. ctypes because os.removexattr is Linux
    only, and this module may use nothing but the standard library."""
    try:
        import ctypes
        import ctypes.util
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.dylib", use_errno=True)
        fn = libc.removexattr
    except (OSError, AttributeError):
        return None
    fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    fn.restype = ctypes.c_int
    xattr_nofollow = 0x0001
    enoattr = 93                                # macOS <sys/errno.h>

    def remove(path):
        if fn(os.fsencode(path), QUARANTINE.encode(), xattr_nofollow) == 0:
            return True
        err = ctypes.get_errno()
        if err == enoattr:
            return False
        raise OSError(err, os.strerror(err), path)
    return remove


def build(root=None, base=None, timeout=BUILD_TIMEOUT, force=False, record=None):
    """Make the environment for `base` ready, and point the launcher at it.

    Returns its path. Raises EnvError with the reason if it cannot, or if
    another build is already running; any failure once the lock is held is
    recorded (last_failure). `record`, if given, is absh/actionlog.py's
    record(), told when a build starts installing and how it ended; one
    that finds the environment ready installs nothing and tells it nothing. Built in a folder of its own and
    renamed into place only when complete, so a build that fails or is cut
    off leaves nothing a launcher would pick up.
    """
    root = Path(root or install_root())
    base = base or base_python()
    where = env_base(root)
    try:
        where.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise EnvError(f"cannot create {where}: {e}")
    try:
        probe = subprocess.run(
            [str(base), "-I", "-c", "import sys; print(sys.implementation.name, "
                                    "sys.version_info[0], sys.version_info[1])"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60,
            cwd=str(where))
    except (OSError, subprocess.TimeoutExpired) as e:
        raise EnvError(f"could not run {base}: {e}")
    try:
        impl, major, minor = probe.stdout.decode().split()
        version = (int(major), int(minor))
    except ValueError:
        raise EnvError(f"{base} did not run")
    base = _versioned(base, version)
    key = key_for(root, version, impl)
    if not key:
        raise EnvError(f"{requirements(root)} is missing")
    if not pip_requirements(root).is_file():
        raise EnvError(f"{pip_requirements(root)} is missing; this copy of the "
                       "helper is incomplete - install it again")
    lock = _lock(root)
    env = ready_env(root, key)
    if env and not force:
        # Pointed at only under the lock, as a build does: a build that
        # holds it is the one that moves `current`.
        if lock is not None:
            try:
                _point(root, key)
            finally:
                _unlock(lock)
        return env

    deadline = time.time() + timeout
    while lock is None and time.time() < deadline:
        # Another build - the helper's own, in the background - is running.
        # Wait for it rather than fail; it may be building this very key.
        time.sleep(2)
        lock = _lock(root)
    if lock is None:
        raise EnvError("another build of the helper's Python environment is running")
    work = env_base(root) / f".{key}.{os.getpid()}.tmp"

    def note(action, **details):
        if record:
            record(action, key=key, python=f"{version[0]}.{version[1]}", **details)

    try:
        # Looked at again now that the lock is held: the build this one
        # waited for may have made this very key and let go of the lock
        # between the last look and the taking. Building it again would
        # remove the environment its helpers have started running from.
        env = ready_env(root, key)
        if env and not force:
            _point(root, key)
            return env
        _remove_orphans(root)
        _keep_logs(root)
        note("environment build started")
        with open(env_base(root) / LOG, "w", encoding="utf-8") as log:
            shutil.rmtree(work, ignore_errors=True)
            try:
                _run([base, "-I", "-m", "venv", work], log, 300, where)
            except EnvError as e:
                raise EnvError(
                    f"Python could not create a virtual environment ({e}). On "
                    "Debian and Ubuntu, install the python3-venv package "
                    "(sudo apt install python3-venv), then restart the browser")
            py = env_python(work)
            # The pinned pip first: the one the venv came with may be too old
            # for the wheels' tags (absh/requirements-pip.in). The same
            # options as below, so it is as pinned and as checked.
            _run([py, "-I", "-m", "pip", "install", "--isolated",
                  "--disable-pip-version-check",
                  "--no-input", "--no-deps", "--require-hashes",
                  "--only-binary=:all:", "-r", pip_requirements(root)], log, timeout, where)
            # Only binaries, only what the file lists, only with the hashes it
            # names: nothing is compiled on this machine and nothing is
            # resolved here that was not resolved and reviewed in the repo.
            # --isolated: no PIP_* variable or pip.conf adds options, such as
            # another index or a --pre, to what the file says. A proxy in
            # HTTPS_PROXY still applies; that is not pip's setting.
            _run([py, "-I", "-m", "pip", "install", "--isolated",
                  "--disable-pip-version-check",
                  "--no-input", "--no-deps", "--require-hashes",
                  "--only-binary=:all:", "-r", requirements(root)], log, timeout, where)
            clear_quarantine(work, log)
            _run([py, "-I", "-c", "import nacl.signing, keyring"], log, 120, where)
            base = str(base)
            record_base(work, base)
            _write_atomic(work / STAMP, json.dumps({
                "key": key, "base": base, "python": f"{version[0]}.{version[1]}",
                "implementation": impl,
                "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }, indent=2) + "\n")
            # Again for what was written since: the stamp, the base record
            # and anything the import check cached. Not code, but they are
            # this build's own files too.
            clear_quarantine(work, log)
        try:
            previous = (env_base(root) / POINTER).read_text(encoding="utf-8").strip()
        except OSError:
            previous = None
        final = env_base(root) / key
        if final.exists():
            shutil.rmtree(final, ignore_errors=True)
        try:
            os.replace(work, final)
        except OSError as e:
            raise EnvError(f"could not move the new environment into place: {e}")
        # What the launcher and the next start will ask of it, asked before
        # the launcher is pointed at it.
        if ready_env(root, key) is None:
            shutil.rmtree(final, ignore_errors=True)
            raise EnvError(f"the new environment is not ready: its python, or the "
                           f"Python it was made from ({base}), is missing or "
                           f"not Python {version[0]}.{version[1]}")
        _point(root, key)
        try:
            (env_base(root) / FAILURE).unlink()
        except OSError:
            pass
        # The one the launcher ran until now stays a generation: a command
        # line or TUI started from it may still be importing from it.
        _tidy(root, keep={key, previous})
        note("environment built")
        return final
    except EnvError as e:
        _record_failure(root, key, str(e))
        note("environment build failed", why=_why_word(e))
        raise
    except Exception as e:
        # Recorded as well, whatever it was: without a record the helper
        # would start the whole build again on every start, not after
        # RETRY_AFTER.
        reason = f"{type(e).__name__}: {e}"
        _record_failure(root, key, reason)
        note("environment build failed", why=_why_word(reason))
        raise EnvError(reason) from e
    finally:
        shutil.rmtree(work, ignore_errors=True)
        _unlock(lock)


def pointer_newline(os_name=None):
    """The line ending of `current` on this OS: CR LF on Windows.

    The .bat launcher reads it with `set /p V=<current`. cmd's line ending
    is CR LF, and Microsoft does not document how set /p treats a lone LF,
    so the file is written in the form cmd expects rather than relying on
    undocumented behaviour. tests/python/test_install_launchers.py runs the
    .bat against a real environment named this way on Windows CI. The sh
    launcher's `read -r` would keep a CR, so elsewhere it is LF.
    """
    return "\r\n" if (os_name or os.name) == "nt" else "\n"


def _point(root, key):
    _write_atomic(env_base(root) / POINTER, key + "\n", newline=pointer_newline())


def _tidy(root, keep):
    """Remove environments nothing points at. One a running helper still
    uses cannot be removed on Windows; it goes next time."""
    for p in env_base(root).iterdir():
        if p.is_dir() and not p.name.startswith(".") and p.name not in keep \
                and not running_in(p):
            shutil.rmtree(p, ignore_errors=True)


# --------------------------------------------------------------- starting
def build_in_background(root=None, base=None):
    """Start a build that outlives this process, unless one is running or
    one failed recently for the same requirements. Returns whether it
    started. Its output goes to absh-venv/build.log, never to this
    process's stdout, which is the browser's channel."""
    root = Path(root or install_root())
    if os.environ.get("ABSH_ENV_BUILD", "").lower() in ("off", "0", "no"):
        return False                            # tests; or an environment kept by hand
    key = key_for(root)
    if not key or _building(root):
        return False
    fail = last_failure(root)
    if fail and fail.get("key") == key and time.time() - float(fail.get("time") or 0) < RETRY_AFTER:
        return False
    try:
        env_base(root).mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    argv = [str(base or base_python()), "-I", str(Path(__file__).resolve()), "build", str(root)]
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL, close_fds=True, cwd=str(root))
    if os.name == "nt":
        flags = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                 | getattr(subprocess, "CREATE_NO_WINDOW", 0))
        # Out of the browser's job object where it allows that, so closing
        # the browser does not cut the build off half way.
        breakaway = 0x01000000                  # CREATE_BREAKAWAY_FROM_JOB
        try:
            subprocess.Popen(argv, creationflags=flags | breakaway, **kw)
            return True
        except OSError:
            pass
        try:
            subprocess.Popen(argv, creationflags=flags, **kw)
            return True
        except OSError:
            return False
    try:
        subprocess.Popen(argv, start_new_session=True, **kw)
        return True
    except OSError:
        return False


def _in_unready_env(root):
    """Whether this process runs in one of the helper's environments that
    is not ready (ready_env): one whose Python has moved on to another
    version under it."""
    here = Path(sys.prefix)
    try:
        if here.resolve().parent != env_base(root).resolve():
            return False
    except OSError:
        return False
    return _stamp(here) is not None and ready_env(root, here.name) is None


def activate(root=None, argv=None, auto_build=False):
    """Run the rest of this program in the helper's environment.

    Called first thing by absh_host.py and `python -m absh.cli`, before
    anything that may need a dependency is imported. If this process is
    already in the ready environment, nothing happens. If another Python
    started it - an older launcher, or `python3 -m absh.cli` as the README
    says - and the environment is ready, this re-executes in it with the
    same arguments and standard streams. Otherwise the program carries on
    where it is, without the dependencies, and with auto_build a build is
    started in the background for next time.

    `argv` is what to run after the interpreter: [script, *args] or
    ["-m", "absh.cli", *args].
    """
    root = Path(root or install_root())
    # Taken out as it is read, so what this process starts - the update's
    # self-check - chooses its environment for itself.
    if os.environ.pop(_REEXEC, None):
        # The Python that started this one took the environment for ready
        # from outside, where a version change cannot always be seen (a
        # pyenv shim names no version). From inside it can.
        if auto_build and _in_unready_env(root) and not (root / ".git").exists():
            build_in_background(root)
        return
    # This Python's own environment, or else the helper's: a command line
    # started with another Python runs in that one (current_env).
    env = ready_env(root) or current_env(root)[0]
    if env is None:
        if auto_build and not (root / ".git").exists():
            build_in_background(root)
        return
    if running_in(env):
        return
    argv = list(argv if argv is not None else sys.argv)
    cmd = [str(env_python(env)), *argv]
    child_env = dict(os.environ, **{_REEXEC: "1"})
    # `-m absh.cli` has to find the package wherever it was run from.
    child_env["PYTHONPATH"] = os.pathsep.join(
        [str(root)] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else []))
    if os.name == "nt":
        # Windows has no exec: os.execv starts a new process and ends this
        # one, and a browser watching this process would see its helper
        # exit. So wait for the child, which has this process's standard
        # handles, and leave with its status.
        try:
            rc = subprocess.call(cmd, env=child_env)
        except OSError:
            return
        sys.stdout.flush()
        os._exit(rc)
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        os.execve(cmd[0], cmd, child_env)
    except OSError:
        return                                  # carry on where we are


def main(argv=None):
    """python3 absh/runtime.py build [ROOT] | status [ROOT]"""
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in ("build", "status"):
        print(main.__doc__, file=sys.stderr)
        return 2
    root = Path(argv[1]) if len(argv) > 1 else install_root()
    if argv[0] == "status":
        print(json.dumps(status(root), indent=2))
        return 0
    with contextlib.ExitStack() as stack:
        try:
            env = build(root, base=sys.executable, record=_action_log(root, stack))
        except EnvError as e:
            print(f"the helper's Python environment was not built: {e}", file=sys.stderr)
            return 1
    print(env)
    return 0


def _action_log(root, stack):
    """absh/actionlog.py's record(), writing to absh.log for as long as
    `stack` lasts, or None. This runs as a script, which the helper starts
    in the background and `absh update` runs, so what it installs from the
    network is in the same record as what the helper changed. Imported here
    only: the rest of this module must load before the package can."""
    added = str(root) not in sys.path
    if added:
        sys.path.insert(0, str(root))
    try:
        from absh import actionlog
        stack.enter_context(actionlog.to())
        return actionlog.record
    except Exception:
        return None
    finally:
        if added:
            sys.path.remove(str(root))


if __name__ == "__main__":
    sys.exit(main())
