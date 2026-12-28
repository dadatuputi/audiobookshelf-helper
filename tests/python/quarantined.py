"""Run a command the way a browser runs the helper on macOS: in a process
that macOS marks as quarantining, so every file it or its children write
gets com.apple.quarantine, as files written by Firefox's or Chrome's child
processes do (observed: `0081;<time>;Firefox;` on a helper's files).

    python quarantined.py COMMAND [ARGS...]

It uses libquarantine's process calls, the ones Launch Services makes for
an app whose Info.plist sets LSFileQuarantineEnabled. They are not public
API, which is acceptable in a test and nowhere else: the helper never calls
them. Exits with the command's status; 97 if the process could not be
marked, so a test can tell "not simulated" from "failed".
"""
import ctypes
import subprocess
import sys

QTN_FLAG_DOWNLOAD = 0x0001


def mark_self(agent=b"Firefox"):
    lib = ctypes.CDLL("/usr/lib/system/libquarantine.dylib")
    alloc = lib._qtn_proc_alloc
    alloc.restype = ctypes.c_void_p
    ident = lib._qtn_proc_set_identifier
    ident.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    flags = lib._qtn_proc_set_flags
    flags.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    apply = lib._qtn_proc_apply_to_self
    apply.argtypes = [ctypes.c_void_p]
    proc = alloc()
    if not proc or ident(proc, agent) or flags(proc, QTN_FLAG_DOWNLOAD) or apply(proc):
        raise OSError("could not mark this process as quarantining")


if __name__ == "__main__":
    try:
        mark_self()
    except (OSError, AttributeError) as e:
        print(f"quarantined.py: {e}", file=sys.stderr)
        sys.exit(97)
    sys.exit(subprocess.run(sys.argv[1:]).returncode)
