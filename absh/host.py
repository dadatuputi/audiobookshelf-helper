"""Native messaging host - the extension's door into the same engine as the CLI.

Protocol: 4-byte little-endian length prefix + UTF-8 JSON, on stdin/stdout.

    ping     -> version, which tag reader is in play, whether config is usable
    config   -> the stored settings (never the API key)
    devices  -> plugged-in volumes that could be the player
    watch    -> push a devices-changed event whenever a volume comes or goes
    status   -> the three-way diff: on both, server only, device only
    libraries/folders -> for choosing an upload target
    pull     -> server to device        (streams progress)
    push     -> device to server        (streams progress)
    remove   -> delete from the device
    update-check -> what is installed, what is latest, and whether this copy
                    can replace itself (answered off the main loop - see main)
    update   -> install a newer release over this one (streams progress), then
                exit, so the browser's next connection runs the new files

Settings come from the request when the extension supplies them, and from the
shared config file otherwise, so the extension and `absh` on the command line
behave identically against the same device.

Progress is opt-in per request: a caller that sends one message and reads one
reply must not find progress events queued ahead of its answer.
"""
import json
import os
import struct
import sys
import queue
import threading
import traceback
from pathlib import Path

from . import config as config_mod
from . import device as device_mod
from . import devices as devices_mod
from . import index as index_mod
from . import mounts as mounts_mod
from . import version as version_mod
from . import sync as sync_mod
from . import tags as tags_mod
from .abs_api import AbsError, Client

VERSION = "2.0.0"


# ---------------------------------------------------------------- transport
def _read_exactly(n, stream=None):
    """A pipe read may return short; that would desynchronise every message
    after it, so keep going until we have what the frame promised."""
    stream = stream or sys.stdin.buffer
    buf = b""
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def read_msg(stream=None):
    raw = _read_exactly(4, stream)
    if raw is None:
        return None
    body = _read_exactly(struct.unpack("<I", raw)[0], stream)
    if body is None:
        return None
    return json.loads(body.decode("utf-8"))


# The mount watcher writes from its own thread, and a reply interleaved with an
# event would be two half-messages on one pipe.
_WRITE_LOCK = threading.Lock()


def write_msg(obj, stream=None):
    stream = stream or sys.stdout.buffer
    b = json.dumps(obj).encode("utf-8")
    with _WRITE_LOCK:
        stream.write(struct.pack("<I", len(b)))
        stream.write(b)
        stream.flush()


# ------------------------------------------------------------------ helpers
def _same_server(a, b):
    return str(a or "").strip().rstrip("/") == str(b or "").strip().rstrip("/")


def settings(msg):
    """Request settings win; the config file fills the gaps.

    Except the API key, which belongs to the server it was stored with. A
    request naming another server and no key of its own would otherwise send
    the stored key to whatever server it named. It gets no key, and is
    refused as not configured.
    """
    supplied = {k: msg[k] for k in config_mod.DEFAULTS if k in msg and msg[k] not in (None, "")}
    stored = config_mod.load()
    cfg = config_mod.load(supplied)
    if "apiKey" not in supplied and not _same_server(cfg["absUrl"], stored["absUrl"]):
        cfg["apiKey"] = ""
    return cfg


def client_for(cfg):
    gaps = config_mod.missing(cfg, need_device=False)
    if gaps:
        raise ValueError("not configured: missing " + ", ".join(gaps))
    return Client(cfg["absUrl"], cfg["apiKey"])


def require_device(cfg):
    if not cfg.get("devicePath"):
        raise ValueError("no device path is set")
    if not Path(cfg["devicePath"]).is_dir():
        raise ValueError(f"device not mounted at {cfg['devicePath']}")


def _same_path(a, b):
    def norm(p):
        return os.path.normcase(os.path.realpath(os.path.expanduser(str(p))))
    return bool(a) and bool(b) and norm(a) == norm(b)


def require_player(cfg):
    """Refuse to write to, delete from or upload out of a folder that cannot
    be the player.

    Each request names its own devicePath and subdir, so without this a
    remove naming a home folder deleted from it, and a push uploaded any
    folder to the server. A player is one of: the device set in the config
    file (the person chose it themselves), a volume where this OS mounts
    removable media or one named in ABSH_DEVICE_ROOTS (what Detect offers),
    or a folder carrying the .absh/ index this helper writes, so one synced
    to before, under any mount. Nothing a request can say makes a folder
    any of those. Any mount point would not do: / and /home are mount
    points too.
    """
    path = cfg["devicePath"]
    if _same_path(path, config_mod.load().get("devicePath")):
        return
    marker = Path(path) / index_mod.INDEX_DIR
    if marker.is_dir() and not marker.is_symlink():
        return
    if any(_same_path(path, r) for r in devices_mod.roots()):
        return
    raise ValueError(
        f"{path} does not look like a player: it is not where removable drives "
        f"mount, has not been synced to before, and is not the device in the "
        f"helper's settings. If it is your player, set it with: "
        f"absh config --device \"{path}\"")


def library_id(client, cfg):
    if cfg.get("libraryId"):
        return cfg["libraryId"]
    libs = client.libraries()
    if not libs:
        raise ValueError("the server reports no book libraries")
    return libs[0]["id"]


def _serialisable(st):
    """Trim the status for the wire - the extension does not need file paths."""
    def item(i):
        return {k: i.get(k) for k in ("id", "title", "author", "series", "narrator", "subtitle",
                                      "duration", "publishedYear", "size", "numTracks")}

    def entry(e):
        return {k: e.get(k) for k in
                ("name", "kind", "bytes", "files", "title", "author", "series",
                 "itemId", "source", "matchedBy", "stale", "tagged")}

    return {
        "both": [{**entry(b), "item": item(b["item"])} for b in st["both"]],
        "serverOnly": [item(i) for i in st["serverOnly"]],
        "deviceOnly": [entry(e) for e in st["deviceOnly"]],
        "free": st.get("free", {}),
        "onDeviceBytes": st.get("onDeviceBytes", 0),
    }


# ----------------------------------------------------------------- commands
def cmd_ping(msg, emit):
    cfg = settings(msg)
    return {"ok": True, "version": VERSION,
            # Which release this copy came from, as opposed to VERSION above,
            # which is the protocol this host speaks. "dev" in a checkout.
            "release": version_mod.release(),
            # Whether this copy can update itself, and if not, the sentence
            # saying why. Local and cheap, so it is asked fresh every time
            # rather than cached with the answer from the release feed.
            "updateRefused": _update_refused(),
            "python": sys.version.split()[0],
            "tags": tags_mod.available(),
            "configured": not config_mod.missing(cfg),
            "missing": config_mod.missing(cfg)}


def cmd_config(msg, emit):
    return {"ok": True, "config": config_mod.redacted(settings(msg)),
            "path": str(config_mod.config_path())}


def cmd_libraries(msg, emit):
    cfg = settings(msg)
    return {"ok": True, "libraries": client_for(cfg).libraries()}


def cmd_folders(msg, emit):
    cfg = settings(msg)
    client = client_for(cfg)
    return {"ok": True, "folders": client.library_folders(msg.get("libraryId") or library_id(client, cfg))}


def cmd_group(msg, emit):
    """The books a series, author, collection or playlist page lists, so the
    page can offer to copy the lot. Only the ids: the page already has the
    shelf, which says which are on the player and how big they are."""
    kind = msg.get("kind")
    if kind not in Client.GROUPS or not msg.get("id"):
        raise ValueError("group needs a kind (series, authors, collection, playlist) and an id")
    cfg = settings(msg)
    client = client_for(cfg)
    lib = msg.get("libraryId") or library_id(client, cfg)
    return {"ok": True, "ids": client.group_ids(kind, msg["id"], lib)}


def cmd_devices(msg, emit):
    """What is plugged in, so the options page can offer a choice."""
    cfg = settings(msg)
    return {"ok": True, "devices": devices_mod.candidates(cfg.get("subdir") or "AUDIOBOOKS")}


_WATCHING = None


def cmd_watch(msg, emit):
    """Start telling the extension when volumes come and go.

    Answers immediately and keeps watching in the background for the life of
    the connection, pushing an unsolicited {"event": "devices-changed"} on each
    change. The point is that the page stops asking: plugging a player in is an
    event the OS already knows about, and the extension was rediscovering it on
    a timer.

    Idempotent - the extension may call it again after a reconnect, and one
    watcher per host process is enough.
    """
    global _WATCHING
    if _WATCHING is None:
        _WATCHING = mounts_mod.watch_in_background(
            lambda: write_msg({"event": "devices-changed"}))
    return {"ok": True, "watching": True, "polls": mounts_mod.is_polling()}


def cmd_status(msg, emit):
    cfg = settings(msg)
    require_device(cfg)
    client = client_for(cfg)
    lib = msg.get("libraryId") or library_id(client, cfg)
    items = client.items(lib)
    st = device_mod.status(cfg["devicePath"], cfg["subdir"], items,
                           cfg["folderTemplate"], read_tags=msg.get("readTags", True))
    # Which library this is, so the popup's Library card can open it.
    return {"ok": True, **_serialisable(st), "libraryId": lib}


def cmd_pull(msg, emit):
    cfg = settings(msg)
    require_device(cfg)
    require_player(cfg)
    client = client_for(cfg)
    lib = msg.get("libraryId") or library_id(client, cfg)
    ids = [str(i) for i in (msg.get("ids") or [])]
    wanted = set(ids)
    items = [i for i in client.items(lib) if not wanted or i["id"] in wanted]
    if not items and not wanted:
        raise ValueError("no matching books to pull")
    # "Force copy": check every file of a book already on the player, even
    # ones the server has not touched. Still writes only what differs.
    if msg.get("force"):
        cfg["force"] = True
    report = sync_mod.pull(client, items, cfg, emit) if items else sync_mod.Report()
    # A book asked for by id that this library does not have - deleted since
    # the page was drawn, or in another library - fails by its id. Left out,
    # the extension heard nothing about it and counted it as copied.
    found = {i["id"] for i in items}
    for i in (i for i in dict.fromkeys(ids) if i not in found):
        report.book = i
        report.fail(i, "not in this library")
        report.book = None
    return {"ok": True, **report}


def cmd_push(msg, emit):
    cfg = settings(msg)
    require_device(cfg)
    require_player(cfg)
    client = client_for(cfg)
    lib = msg.get("libraryId") or library_id(client, cfg)
    # The saved folder belongs to the saved library. The page now sends its
    # own library, and a folder of another one would put the book there, so
    # the folder is kept only when this library has it; otherwise the book
    # goes into this library's first folder. A folder with no id is no place
    # to upload to, so it does not count as one.
    folder = msg.get("folderId") or cfg.get("folderId")
    folders = [f.get("id") for f in client.library_folders(lib) if f and f.get("id")]
    if not folders:
        raise ValueError("that library has no folder to upload into")
    if folder not in folders:
        folder = folders[0]

    entries = device_mod.scan(cfg["devicePath"], cfg["subdir"], cfg["folderTemplate"])
    names = set(msg.get("names") or [])
    chosen = [e for e in entries if not names or e["name"] in names]
    if not chosen:
        raise ValueError("no matching books on the device to push")
    opts = dict(cfg, libraryId=lib, folderId=folder)
    return {"ok": True, **sync_mod.push(client, chosen, opts, emit)}


def cmd_remove(msg, emit):
    cfg = settings(msg)
    require_device(cfg)
    require_player(cfg)
    names = msg.get("names") or []
    if not names:
        raise ValueError("nothing to remove")
    return {"ok": True, **sync_mod.remove(names, cfg, emit)}


def _update_refused():
    from . import update as update_mod
    try:
        return update_mod.refuse_reason()
    except Exception as e:                      # a ping must still answer
        return f"could not tell whether this copy can update itself: {e}"


def cmd_update_check(msg, emit):
    """What an update would do, without doing it.

    The feed half can fail - offline, rate limited, GitHub down - and the
    local half cannot, so a failed check is still an answer: ok, with what is
    installed and whether it could be replaced, and checkError saying why the
    latest is unknown. The page shows "couldn't check" and carries on.
    """
    from . import releases as releases_mod
    from . import update as update_mod

    installed = update_mod.installed_release()
    out = {"ok": True, "installed": installed,
           "refused": _update_refused(),
           "latest": None, "prerelease": None, "newer": False,
           "releaseRefused": None, "checkError": None}
    try:
        rel = releases_mod.latest(installed)
    except update_mod.UpdateError as e:
        out["checkError"] = str(e)
        return out
    out.update(latest=rel["tag"], prerelease=rel["prerelease"],
               newer=releases_mod.newer(rel["tag"], installed))
    if out["newer"] and not out["refused"]:
        # Whether this copy would accept that release: its signature, by a
        # key this copy pins. A few hundred bytes, and the difference between
        # offering a button and offering one that is then refused - an
        # unsigned release, or one whose signature is not attached yet.
        try:
            update_mod.verify_release(rel)
        except update_mod.UpdateError as e:
            out["releaseRefused"] = str(e)
    return out


def cmd_update(msg, emit):
    """Replace this installation with a newer release, then step aside.

    The code answering this is the old code, loaded into memory before the
    files under it changed, and it stays the old code until the process ends.
    So after a successful swap the reply says restarting, and main() exits
    once it is sent: the browser sees the port close, and the next message
    the extension sends spawns a fresh helper from the new files. No browser
    restart, and no window in which a half-old helper keeps answering.

    Only ever forward. The CLI's --tag can go back to a known-good build on
    purpose; a button on a page should not be able to do that by accident.
    """
    from . import releases as releases_mod
    from . import update as update_mod

    tag = msg.get("tag")
    if tag is not None and not releases_mod.valid_tag(tag):
        raise ValueError(f"not a release tag: {tag!r}")
    try:
        why = update_mod.refuse_reason()
        if why:
            # Before touching the network: a copy that cannot be replaced
            # should not cost a request to learn it.
            raise update_mod.UpdateError(why)
        installed = update_mod.installed_release()
        target = tag or releases_mod.latest(installed)["tag"]
        if not releases_mod.newer(target, installed):
            return {"ok": True, "updated": False, "installed": installed,
                    "latest": target, "restarting": False,
                    "reason": "already on the latest release"}
        out = update_mod.apply(
            tag=target, on_step=lambda m: emit({"event": "step", "message": m}))
    except update_mod.UpdateError as e:
        # Verbatim. These are written for the person reading them - including
        # a refusal to install a release that cannot be verified - and
        # rewording one here is how it would stop meaning what it says.
        return {"ok": False, "error": str(e)}
    return {"ok": True, "updated": bool(out.get("updated")),
            "from": out.get("current"), "to": out.get("latest"),
            "prerelease": out.get("prerelease"),
            "restarting": bool(out.get("updated"))}


COMMANDS = {
    "ping": cmd_ping, "config": cmd_config, "libraries": cmd_libraries,
    "devices": cmd_devices, "group": cmd_group,
    "folders": cmd_folders, "status": cmd_status, "pull": cmd_pull,
    "push": cmd_push, "remove": cmd_remove, "watch": cmd_watch,
    "update-check": cmd_update_check, "update": cmd_update,
}

# Commands answered from a thread of their own. Everything else runs in order
# on the main loop, which is what keeps a pull from interleaving with a remove;
# but an update check waits on someone else's server, and an unreachable one
# would otherwise hold the device badges on the page hostage for the length of
# a network timeout. It only reads, so letting it run alongside is safe.
#
# The same goes for ping, devices and status. All three only read, and they
# are what a page asks first: queued behind a long copy, or behind a look at a
# slow network volume, the popup sat at "Checking the helper…" with no end,
# and a popup opened mid-copy had no shelf until the copy ended. Mid-copy, the
# book being written may read as partly there; the shelf is read again when the
# copy finishes.
CONCURRENT = {"update-check", "ping", "devices", "status", "group"}


def handle(msg, emit=None):
    emit = emit or (lambda _ev: None)
    fn = COMMANDS.get(msg.get("cmd"))
    if not fn:
        return {"ok": False, "error": f"unknown cmd {msg.get('cmd')!r}"}
    try:
        return fn(msg, emit)
    except (ValueError, AbsError) as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:                      # never take the host down
        return {"ok": False, "error": f"{type(e).__name__}: {e}",
                "trace": traceback.format_exc()[-800:]}


def _replier(rid):
    # Bound per request rather than closing over the loop's variable: a reply
    # sent from a thread after the loop has moved on must still carry its own
    # request's id.
    def send(ev):
        write_msg({**ev, "rid": rid} if rid is not None else ev)
    return send


def main():
    """Read requests as they arrive; answer them in order, except CONCURRENT.

    Reading happens on a thread of its own, so a request that blocks - a copy,
    a server that never answers - does not stop the next one being read. Those
    in CONCURRENT start at once; everything else waits its turn on this
    thread, which is what keeps a pull from interleaving with a remove.
    """
    work = queue.Queue()
    threads = []
    # What the main loop is doing: None, "update" or "other". Only an update
    # can swap files, so the read-only commands are held back only while one
    # runs: answered after the swap they would be the old code speaking from
    # memory. One let through just before the update starts is joined before
    # the update does anything. An update queued behind a copy has changed
    # nothing yet, and holding ping behind it held ping behind the whole
    # copy: it outlived the extension's ping timeout and the helper was
    # dropped mid-copy, copy and all.
    state = {"running": None}
    gate = threading.Lock()

    def reader():
        while True:
            try:
                msg = read_msg()
            except (struct.error, ValueError, UnicodeDecodeError) as e:
                write_msg({"ok": False, "error": f"malformed message: {e}", "event": "done"})
                break
            if msg is None:
                break
            send = _replier(msg.get("rid"))
            emit = send if msg.get("progress") else None
            # Held back, it waits behind the update. If that restarts, what
            # waited is never answered here, and the next connection asks a
            # new helper.
            with gate:
                held = state["running"] == "update"
                concurrent = msg.get("cmd") in CONCURRENT and not held
                if concurrent:
                    t = threading.Thread(
                        target=lambda m=msg, s=send, e=emit: s({**handle(m, e), "event": "done"}),
                        name=f"absh-{msg.get('cmd')}", daemon=True)
                    t.start()
                    threads.append(t)
            if not concurrent:
                work.put((msg, send, emit))
        work.put(None)                  # stdin closed: finish what is queued, then stop

    threading.Thread(target=reader, name="absh-reader", daemon=True).start()
    while True:
        item = work.get()
        if item is None:
            break
        msg, send, emit = item
        is_update = msg.get("cmd") == "update"
        with gate:
            state["running"] = "update" if is_update else "other"
            running = [t for t in threads if t.is_alive()] if is_update else []
        # Out of the queue and holding pings from here on, the reads still
        # finishing included: the extension stops treating a slow ping as a
        # stuck helper only once it hears this, not while the update still
        # waited behind a copy.
        if is_update and emit:
            emit({"event": "started"})
        # A read-only command let through while the update was queued has to
        # finish first, or it could import a module after the swap and answer
        # half from new code. Bounded by the network timeouts inside it.
        for t in running:
            t.join()
        reply = handle(msg, emit)
        restarting = is_update and reply.get("restarting") is True
        # After an update that did not restart, still the code that was
        # loaded, so its answers are current again. What was read while it
        # ran is already queued behind it and keeps its place. Cleared before
        # the reply goes out: a caller that pings as soon as it reads the
        # reply must not find the update still marked as running.
        if not restarting:
            with gate:
                state["running"] = None
        send({**reply, "event": "done"})
        if restarting:
            break               # see cmd_update: the files changed under us

    # stdin closing is the caller hanging up on its side, but an answer already
    # being worked on is still owed to whoever reads stdout to the end - a
    # test, or a script. Bounded by the network timeouts inside it.
    for t in list(threads):
        t.join()


if __name__ == "__main__":
    main()
