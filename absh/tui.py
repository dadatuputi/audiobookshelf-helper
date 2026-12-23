"""Full-screen picker over the three-way status.

curses, from the standard library, so `absh tui` needs no install anywhere the
standard library ships it - which is everywhere except Windows, where the fix
is one `pip install windows-curses`. The import is guarded rather than assumed,
so the rest of `absh` keeps working there and the row model stays importable
and testable without a terminal.

    up/down j/k  move          space  select        a  select all shown
    /            filter        enter  pull or push the selection (never deletes)
    p pull   u push   d delete   r refresh   s settings   q quit
"""
try:
    import curses
except ImportError:                     # Windows ships Python without _curses
    curses = None
from pathlib import Path

from . import config as config_mod
from . import device as device_mod
from . import devices as devices_mod
from . import sync as sync_mod
from .abs_api import AbsError, Client
from .naming import human

BOTH, SERVER, DEVICE = "both", "server", "device"

MARK = {BOTH: "=", SERVER: "v", DEVICE: "^"}
STALE_MARK = "~"
LEGEND = "= on both   ~ changed on server   v server only (pull)   ^ device only (push)"
TAG_CHOICES = ("ask", "always", "never")


def build_rows(status):
    """Flatten the status into display rows, in a stable, useful order.

    Server-only first: that is the list you act on most, and burying it under
    two hundred already-synced books would make the screen useless.
    """
    rows = []
    for i in sorted(status["serverOnly"], key=lambda x: (x.get("author") or "", x.get("title") or "")):
        rows.append({"kind": SERVER, "id": i.get("id"), "name": None,
                     "title": i.get("title") or "?", "author": i.get("author") or "",
                     "bytes": i.get("size") or 0, "item": i})
    for e in sorted(status["deviceOnly"], key=lambda x: (x.get("author") or "", x.get("title") or "")):
        rows.append({"kind": DEVICE, "id": None, "name": e["name"],
                     "title": e.get("title") or e["name"], "author": e.get("author") or "",
                     "bytes": e.get("bytes") or 0, "entry": e})
    for b in sorted(status["both"], key=lambda x: (x.get("author") or "", x.get("title") or "")):
        rows.append({"kind": BOTH, "id": b.get("itemId"), "name": b["name"],
                     "title": b.get("title") or b["name"], "author": b.get("author") or "",
                     "bytes": b.get("bytes") or 0, "entry": b, "item": b.get("item"),
                     "stale": bool(b.get("stale"))})
    return rows


def filter_rows(rows, query):
    q = (query or "").strip().lower()
    if not q:
        return rows
    return [r for r in rows
            if q in f"{r['title']} {r['author']} {r.get('name') or ''}".lower()]


def summarise(rows, selected):
    """What the footer says about the current selection."""
    chosen = [r for r in rows if _key(r) in selected]
    if not chosen:
        return "nothing selected"
    by = {}
    for r in chosen:
        by[r["kind"]] = by.get(r["kind"], 0) + 1
    total = sum(r["bytes"] for r in chosen)
    bits = [f"{n} {k}" for k, n in sorted(by.items())]
    return f"{len(chosen)} selected ({', '.join(bits)})  {human(total)}"


def _key(row):
    return (row["kind"], row.get("id") or row.get("name"))


class App:
    def __init__(self, cfg, config_path=None):
        self.cfg = cfg
        # The file --config named, if any: settings changed here go back to it.
        self.config_path = config_path
        self.client = Client(cfg["absUrl"], cfg["apiKey"])
        self.rows = []
        self.selected = set()
        self.query = ""
        self.cursor = 0
        self.top = 0
        self.message = "loading..."
        self.busy = False
        self.status = {"both": [], "serverOnly": [], "deviceOnly": [], "free": {}}

    # ------------------------------------------------------------- data
    def refresh(self):
        self.message = "refreshing..."
        try:
            lib = self.cfg.get("libraryId")
            if not lib:
                libs = self.client.libraries()
                if not libs:
                    self.message = "no book libraries on the server"
                    return
                lib = libs[0]["id"]
                self.cfg["libraryId"] = lib
            items = self.client.items(lib)

            # No device yet, or it is unplugged: still show the library, and
            # say what to press. Pressing "s" is how you set it.
            path = self.cfg.get("devicePath")
            if not path or not Path(path).is_dir():
                self.status = {"both": [], "serverOnly": items, "deviceOnly": [], "free": {}}
                self.rows = build_rows(self.status)
                self.message = (("no device set" if not path
                                 else f"device not mounted at {path}")
                                + " - press s to choose one")
                return

            self.status = device_mod.status(path, self.cfg["subdir"],
                                            items, self.cfg["folderTemplate"])
            self.rows = build_rows(self.status)
            free = self.status.get("free", {}).get("free")
            self.message = (f"{len(self.status['both'])} on both, "
                            f"{len(self.status['serverOnly'])} to pull, "
                            f"{len(self.status['deviceOnly'])} to push"
                            + (f"  -  {human(free)} free" if free else ""))
        except (AbsError, OSError) as e:
            self.message = f"error: {e}"

    def visible(self):
        return filter_rows(self.rows, self.query)

    # ---------------------------------------------------------- actions
    def _run(self, steps):
        """Run operations one after another, feeding progress into the footer,
        then sum up all of them in it. Steps are (label, fn) pairs; an error
        stops the ones after it, since they were chosen together."""
        self.busy = True
        label = ""

        def emit(ev):
            if ev.get("event") == "item":
                self.message = (f"{label} {ev.get('index','?')}/{ev.get('count','?')}: "
                                f"{ev.get('title','')}")
            elif ev.get("event") == "progress" and (ev.get("total") or 0) > 1:
                self.message = (f"{label} {ev.get('title','')}  "
                                f"[{ev.get('done')}/{ev.get('total')}]")
        reps = []
        for label, fn in steps:
            try:
                reps.append(fn(emit))
            except (AbsError, ValueError, OSError) as e:
                self.message = f"error: {e}"
                self.busy = False
                return
        bits = []
        for k, word in (("copied", "copied"), ("updated", "updated"),
                        ("uploaded", "uploaded"), ("skipped", "skipped")):
            n = sum(rep.get(k) or 0 for rep in reps)
            if n:
                bits.append(f"{word} {n}")
        removed = sum(len(rep.get("removed") or ()) for rep in reps)
        if removed:
            bits.append(f"removed {removed}")
        errors = [e for rep in reps for e in rep.get("errors") or ()]
        notes = [n for rep in reps for n in rep.get("notes") or ()]
        if errors:
            bits.append(f"{len(errors)} error(s): {errors[0]}")
        elif notes:
            bits.append(notes[0])
        self.selected.clear()
        self.busy = False
        self.refresh()
        if bits:
            self.message = " - ".join(bits)

    # Set by the screen: shows a question on the bottom line, returns the answer.
    ask = None

    def write_tags(self):
        """The writeTags setting, asking when it says to."""
        v = str(self.cfg.get("writeTags") or "ask").strip().lower()
        if v != "ask":
            return config_mod.writes_tags(self.cfg)
        if self.ask is None:
            return False
        a = self.ask("embed tags in the library's files first (Embed Metadata)? "
                     "[y]es [n]o [a]lways ne[v]er: ").lower()
        if a in ("a", "always", "v", "never"):
            self.cfg["writeTags"] = "always" if a.startswith("a") else "never"
            config_mod.remember("writeTags", self.cfg["writeTags"], self.config_path)
            return self.cfg["writeTags"] == "always"
        return a in ("y", "yes")

    def act(self, kinds=None):
        # Enter acts without naming a kind, and it never deletes: removing
        # from the device only happens through "d", which asks first.
        want = kinds or {SERVER, DEVICE}
        # A book the server changed since it was copied counts as a pull, but
        # only when pulling was asked for - under "d" it is deleted like any
        # other book on the device, not quietly copied again.
        refresh_stale = SERVER in want
        chosen = [r for r in self.rows if _key(r) in self.selected]
        chosen = [r for r in chosen if r["kind"] in want
                  or (refresh_stale and r["kind"] == BOTH and r.get("stale"))]
        if not chosen:
            on_device = any(r["kind"] == BOTH for r in self.rows if _key(r) in self.selected)
            self.message = ("press d to delete the selected books from the device"
                            if kinds is None and on_device
                            else "nothing selected for that action")
            return
        # Only what differs is written when a stale book is pulled again.
        pulls = [r["item"] for r in chosen
                 if r["kind"] == SERVER
                 or (refresh_stale and r["kind"] == BOTH and r.get("stale"))]
        pushes = [r["entry"] for r in chosen if r["kind"] == DEVICE]
        removes = [r["name"] for r in chosen
                   if BOTH in want and r["kind"] == BOTH and r.get("name")]

        # A selection can hold books to pull and books to push at once (Enter
        # acts on both kinds); doing only one would silently drop the rest.
        # The upload folder is settled before anything runs, so a library
        # without one stops the whole action rather than half of it.
        steps = []
        if pushes:
            folder = self.cfg.get("folderId")
            if not folder:
                folders = self.client.library_folders(self.cfg["libraryId"])
                if not folders:
                    self.message = "that library has no folder to upload into"
                    return
                folder = folders[0]["id"]
            push_opts = dict(self.cfg, folderId=folder)
        if pulls:
            opts = dict(self.cfg, writeTags=self.write_tags())
            steps.append(("pull", lambda emit: sync_mod.pull(self.client, pulls, opts, emit)))
        if pushes:
            steps.append(("push", lambda emit: sync_mod.push(self.client, pushes, push_opts, emit)))
        if removes and not steps:
            steps.append(("remove", lambda emit: sync_mod.remove(removes, self.cfg, emit)))
        if steps:
            self._run(steps)


def _draw(stdscr, app):
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    rows = app.visible()
    body = max(1, h - 4)

    if app.cursor >= len(rows):
        app.cursor = max(0, len(rows) - 1)
    if app.cursor < app.top:
        app.top = app.cursor
    if app.cursor >= app.top + body:
        app.top = app.cursor - body + 1

    header = f" absh  {LEGEND}"
    stdscr.addnstr(0, 0, header.ljust(w - 1), w - 1, curses.A_REVERSE)

    for i, row in enumerate(rows[app.top:app.top + body]):
        y = i + 1
        sel = "x" if _key(row) in app.selected else " "
        size = human(row["bytes"]).rjust(7)
        mark = STALE_MARK if row.get("stale") else MARK[row["kind"]]
        line = f" [{sel}] {mark} {size}  {row['title']}"
        if row["author"]:
            line += f"  -  {row['author']}"
        attr = curses.A_BOLD if (app.top + i) == app.cursor else curses.A_NORMAL
        if (app.top + i) == app.cursor:
            attr |= curses.A_REVERSE
        stdscr.addnstr(y, 0, line.ljust(w - 1), w - 1, attr)

    filt = f" /{app.query}" if app.query else ""
    stdscr.addnstr(h - 2, 0, (" " + summarise(rows, app.selected) + filt).ljust(w - 1),
                   w - 1, curses.A_REVERSE)
    stdscr.addnstr(h - 1, 0, (" " + app.message)[:w - 1], w - 1)
    stdscr.refresh()


def _loop(stdscr, app):
    curses.curs_set(0)
    stdscr.timeout(-1)
    app.ask = lambda label: _prompt(stdscr, label)
    app.refresh()
    while True:
        _draw(stdscr, app)
        try:
            ch = stdscr.getch()
        except KeyboardInterrupt:
            return
        rows = app.visible()

        if ch in (ord("q"), 27):
            return
        elif ch in (curses.KEY_DOWN, ord("j")):
            app.cursor = min(app.cursor + 1, max(0, len(rows) - 1))
        elif ch in (curses.KEY_UP, ord("k")):
            app.cursor = max(app.cursor - 1, 0)
        elif ch == curses.KEY_NPAGE:
            app.cursor = min(app.cursor + 10, max(0, len(rows) - 1))
        elif ch == curses.KEY_PPAGE:
            app.cursor = max(app.cursor - 10, 0)
        elif ch == ord(" ") and rows:
            k = _key(rows[app.cursor])
            app.selected.symmetric_difference_update({k})
        elif ch == ord("a"):
            keys = {_key(r) for r in rows}
            if keys <= app.selected:
                app.selected -= keys
            else:
                app.selected |= keys
        elif ch == ord("/"):
            app.query = _prompt(stdscr, "filter: ", app.query)
            app.cursor = app.top = 0
        elif ch == ord("r"):
            app.refresh()
        elif ch == ord("s"):
            _settings(stdscr, app)
        elif ch == ord("p"):
            app.act({SERVER})
        elif ch == ord("u"):
            app.act({DEVICE})
        elif ch == ord("d"):
            if _confirm(stdscr, app):
                app.act({BOTH})
        elif ch in (10, 13, curses.KEY_ENTER):
            app.act()


def _prompt(stdscr, label, initial=""):
    h, w = stdscr.getmaxyx()
    curses.echo()
    curses.curs_set(1)
    stdscr.addnstr(h - 1, 0, (label + initial).ljust(w - 1), w - 1)
    stdscr.move(h - 1, min(len(label) + len(initial), w - 2))
    try:
        s = stdscr.getstr(h - 1, len(label), 80).decode("utf-8", "replace")
    except Exception:
        s = initial
    curses.noecho()
    curses.curs_set(0)
    return s.strip()


def _settings(stdscr, app):
    """Change the device and the folder on it, without leaving the picker.

    The device path is the one setting nobody can type from memory, so it is
    offered as a list of what is actually plugged in.
    """
    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        cfg = app.cfg
        stdscr.addnstr(0, 0, " absh settings".ljust(w - 1), w - 1, curses.A_REVERSE)
        lines = [
            ("d", "device", cfg.get("devicePath") or "(not set)"),
            ("f", "folder on device", cfg.get("subdir") or "AUDIOBOOKS"),
            ("t", "folder template", cfg.get("folderTemplate") or ""),
            ("w", "write tags", cfg.get("writeTags") or "ask"),
            ("c", "cue sheets", "on (for Rockbox)" if config_mod.writes_cues(cfg) else "off"),
            ("", "server", cfg.get("absUrl") or "(not set)"),
        ]
        for i, (key, label, value) in enumerate(lines):
            prefix = f" [{key}] " if key else "     "
            stdscr.addnstr(i + 2, 0, f"{prefix}{label:<18} {value}"[:w - 1], w - 1)
        stdscr.addnstr(h - 2, 0,
                       " d device   f folder   t template   w tags   c cues   q back".ljust(w - 1),
                       w - 1, curses.A_REVERSE)
        stdscr.addnstr(h - 1, 0, (" " + app.message)[:w - 1], w - 1)
        stdscr.refresh()

        ch = stdscr.getch()
        if ch in (ord("q"), 27, 10, 13):
            return
        if ch == ord("d"):
            _pick_device(stdscr, app)
        elif ch == ord("f"):
            v = _prompt(stdscr, "folder on device: ", app.cfg.get("subdir") or "")
            if v:
                app.cfg["subdir"] = v
                _save(app, "subdir", f"folder set to {v}")
        elif ch == ord("w"):
            now = str(app.cfg.get("writeTags") or "ask").lower()
            nxt = TAG_CHOICES[(TAG_CHOICES.index(now) + 1) % 3 if now in TAG_CHOICES else 0]
            app.cfg["writeTags"] = nxt
            _save(app, "writeTags", f"write tags: {nxt}")
        elif ch == ord("c"):
            app.cfg["writeCues"] = not config_mod.writes_cues(app.cfg)
            _save(app, "writeCues", "cue sheets: " + ("on - written as books are copied"
                                                      if app.cfg["writeCues"] else "off"))
        elif ch == ord("t"):
            v = _prompt(stdscr, "folder template: ", app.cfg.get("folderTemplate") or "")
            if v:
                app.cfg["folderTemplate"] = v
                _save(app, "folderTemplate", "template updated - already-synced books may look absent")


def _save(app, key, note):
    # Only the setting just changed is written: app.cfg also holds the
    # environment's values, which belong in the environment, not the file.
    config_mod.remember(key, app.cfg[key], app.config_path)
    app.message = note
    app.refresh()


def _pick_device(stdscr, app):
    """Choose from what is actually mounted, or type a path."""
    found = devices_mod.candidates(app.cfg.get("subdir") or "AUDIOBOOKS")
    h, w = stdscr.getmaxyx()
    cursor = 0
    while True:
        stdscr.erase()
        stdscr.addnstr(0, 0, " choose a device".ljust(w - 1), w - 1, curses.A_REVERSE)
        if not found:
            stdscr.addnstr(2, 0, " nothing removable is mounted."[:w - 1], w - 1)
            stdscr.addnstr(3, 0, " Some players need USB Mode -> MSC to appear."[:w - 1], w - 1)
        for i, d in enumerate(found[:max(1, h - 6)]):
            mark = "*" if app.cfg.get("devicePath") == d["path"] else " "
            note = f"  {app.cfg.get('subdir', 'AUDIOBOOKS')}/" if d["hasSubdir"] else ""
            line = (f"{mark} {d['name'][:20]:<21} {human(d['free']):>8} free  "
                    f"{d['path']}{note}")
            attr = curses.A_REVERSE if i == cursor else curses.A_NORMAL
            stdscr.addnstr(i + 2, 0, line.ljust(w - 1), w - 1, attr)
        stdscr.addnstr(h - 2, 0,
                       " enter choose   t type a path   q cancel".ljust(w - 1),
                       w - 1, curses.A_REVERSE)
        stdscr.refresh()

        ch = stdscr.getch()
        if ch in (ord("q"), 27):
            return
        if ch in (curses.KEY_DOWN, ord("j")):
            cursor = min(cursor + 1, max(0, len(found) - 1))
        elif ch in (curses.KEY_UP, ord("k")):
            cursor = max(cursor - 1, 0)
        elif ch == ord("t"):
            v = _prompt(stdscr, "device path: ", app.cfg.get("devicePath") or "")
            resolved = devices_mod.resolve(v, app.cfg.get("subdir") or "AUDIOBOOKS")
            if resolved:
                app.cfg["devicePath"] = resolved
                _save(app, "devicePath", f"device set to {resolved}")
                return
            app.message = f"no volume called {v!r} - is it plugged in?"
            return
        elif ch in (10, 13, curses.KEY_ENTER) and found:
            app.cfg["devicePath"] = found[cursor]["path"]
            _save(app, "devicePath", f"device set to {found[cursor]['path']}")
            return


def _confirm(stdscr, app):
    """Deleting from the device is the one irreversible key, so it asks."""
    n = len([r for r in app.rows if _key(r) in app.selected and r["kind"] == BOTH])
    if not n:
        app.message = "select books that are on the device to delete"
        return False
    return _prompt(stdscr, f"delete {n} book(s) from the device? [y/N] ").lower() in ("y", "yes")


def run(cfg, path=None):
    # The server is required to show anything at all; the device is not,
    # because pressing "s" is how you set it.
    gaps = config_mod.missing(cfg, need_device=False)
    if gaps:
        print("not configured yet - missing " + ", ".join(gaps))
        print("run:  absh config --url ... --key ...")
        return 1
    if curses is None:
        print("the full-screen picker needs curses, which Python does not ship "
              "on Windows.")
        print("run:  pip install windows-curses")
        print("everything else works without it - try:  absh status")
        return 1
    app = App(cfg, config_path=path)
    try:
        curses.wrapper(_loop, app)
    except curses.error as e:
        print(f"the terminal is too small or does not support curses: {e}")
        return 1
    return 0
