"""The command line. This is the product; the extension is a front-end for it.

    absh config --url http://media.local:13378 --key --device /Volumes/PLAYER
    absh status                 what is where
    absh ls                     what is on the device
    absh pull redwall           server -> device
    absh push --all             device -> server
    absh rm "Brian Jacques - Redwall.m4a"
    absh tui                    the full-screen picker
"""
import argparse
import getpass
import sys
from pathlib import Path

from . import actionlog
from . import config as config_mod
from . import device as device_mod
from . import devices as devices_mod
from . import sync as sync_mod
from . import tags as tags_mod
from .abs_api import AbsError, Client, key_in_clear
from .naming import human

BOLD, DIM, GREEN, YELLOW, RED, RESET = (
    "\033[1m", "\033[2m", "\033[32m", "\033[33m", "\033[31m", "\033[0m")


def _plain():
    return not sys.stdout.isatty()


def paint(s, colour):
    return s if _plain() else f"{colour}{s}{RESET}"


def die(msg, code=1):
    print(paint("error: ", RED) + msg, file=sys.stderr)
    raise SystemExit(code)


def client_for(cfg):
    gaps = config_mod.missing(cfg, need_device=False)
    if gaps:
        die("not configured yet - missing " + ", ".join(gaps) +
            "\n       run:  absh config --url ... --key ...")
    return Client(cfg["absUrl"], cfg["apiKey"])


def require_device(cfg):
    if not cfg.get("devicePath"):
        die("no device path set - run:  absh config --device <path or volume name>")
    if not Path(cfg["devicePath"]).is_dir():
        die(f"device not mounted at {cfg['devicePath']}")


def pick_library(client, cfg):
    """The configured library, or the only one, or ask."""
    libs = client.libraries()
    if not libs:
        die("the server reports no book libraries")
    if cfg.get("libraryId"):
        for l in libs:
            if l["id"] == cfg["libraryId"]:
                return l
        print(paint(f"warning: configured library {cfg['libraryId']} is gone; "
                    f"using {libs[0]['name']}", YELLOW), file=sys.stderr)
    if len(libs) > 1 and not cfg.get("libraryId"):
        print("several book libraries; using the first. Pin one with "
              "`absh config --library <id>`:", file=sys.stderr)
        for l in libs:
            print(f"  {l['id']}  {l['name']}", file=sys.stderr)
    return libs[0]


def matches(text, needles):
    if not needles:
        return True
    hay = text.lower()
    return any(n.lower() in hay for n in needles)


def progress_printer(quiet=False):
    """Live progress on a terminal, one plain line per book anywhere else.

    Rewriting with \r and \033[K into a pipe or a log just emits the escapes
    as text and runs every book together on one line.
    """
    live = sys.stdout.isatty()
    state = {"line": "", "open": False}

    def emit(ev):
        if quiet:
            return
        if ev.get("event") == "item":
            if state["open"] and live:
                print()
            op = ev.get("op", "sync")
            state["line"] = (f"  {op} {ev.get('index', '?')}/{ev.get('count', '?')}"
                             f"  {ev.get('title', '')}")
            state["open"] = True
            if live:
                sys.stdout.write(state["line"])
                sys.stdout.flush()
            else:
                print(state["line"], flush=True)
                state["open"] = False
        elif ev.get("event") == "progress" and live and state["open"]:
            total, done = ev.get("total") or 0, ev.get("done") or 0
            bar = f" [{done}/{total}]" if total > 1 else ""
            sys.stdout.write("\r" + state["line"] + bar + "\033[K")
            sys.stdout.flush()

    def finish():
        if state["open"] and live and not quiet:
            print()
        state["open"] = False

    emit.finish = finish
    return emit


def show_report(rep, verb):
    bits = []
    if rep.get("copied"):
        bits.append(f"copied {rep['copied']} file(s)")
    if rep.get("updated"):
        bits.append(f"updated {rep['updated']} file(s) in place")
    if rep.get("written"):
        bits.append(f"wrote {human(rep['written'])}")
    if rep.get("uploaded"):
        bits.append(f"uploaded {rep['uploaded']} book(s)")
    if rep.get("removed"):
        bits.append(f"removed {len(rep['removed'])}")
    if rep.get("skipped"):
        bits.append(f"skipped {rep['skipped']} already present")
    if rep.get("freed"):
        bits.append(f"freed {human(rep['freed'])}")
    print(paint(verb + ": " + (", ".join(bits) or "nothing to do"),
                GREEN if not rep.get("errors") else YELLOW))
    if rep.get("interrupted"):
        n = len(rep["interrupted"])
        print(paint(f"The player went away: {n} book(s) not copied. Plug it back in and "
                    "run the same command again - what is there is skipped.", YELLOW))
    for e in rep.get("notes", []):
        print(paint("  - " + e, YELLOW))
    for e in rep.get("errors", []):
        print(paint("  ! " + e, RED))
    return 1 if rep.get("errors") or rep.get("interrupted") else 0


# A bare --key, with nothing after it: ask for the key instead.
ASK_KEY = object()


def _read_key(value):
    """The API key the way it was given: typed after --key, read from stdin
    for `--key -`, or asked for, unechoed, for a bare --key. A key on the
    command line stays in the shell's history and shows in the process list,
    so the other two are what the help suggests."""
    if value is ASK_KEY:
        key = getpass.getpass("API key: ")
    elif value == "-":
        key = sys.stdin.readline()
    else:
        return value
    key = key.strip()
    if not key:
        die("no API key given - nothing changed")
    return key


# ------------------------------------------------------------- commands
def cmd_config(args, cfg):
    changed = {}
    if getattr(args, "key", None) is not None:
        args.key = _read_key(args.key)
    if getattr(args, "device", None):
        # A volume name is easier to remember than its full path, and on Linux
        # nobody remembers whether it is /media/you or /run/media/you.
        found = devices_mod.resolve(args.device, cfg.get("subdir", "AUDIOBOOKS"))
        if found:
            args.device = found
        elif not Path(args.device).is_absolute():
            die(f"no mounted volume called {args.device!r}. "
                f"Run `absh devices` to see what is plugged in.")

    for flag, key in (("url", "absUrl"), ("key", "apiKey"), ("device", "devicePath"),
                      ("subdir", "subdir"), ("template", "folderTemplate"),
                      ("library", "libraryId"), ("folder", "folderId")):
        v = getattr(args, flag, None)
        if v is not None:
            changed[key] = v
    if args.rename_m4b is not None:
        changed["renameM4b"] = args.rename_m4b
    if args.write_tags is not None:
        changed["writeTags"] = args.write_tags

    if changed:
        cfg.update(changed)
        p = config_mod.update(changed, args.config)
        print(f"wrote {p}")
    for k, v in sorted(config_mod.redacted(cfg).items()):
        print(f"  {k:16s} {v}")
    where, why = config_mod.key_storage(args.config)
    if where != "none":
        print(paint(f"  (the API key is kept in {_KEY_PLACES[where]}"
                    + (f": {why}" if why and where == "file" else "") + ")", DIM))
    if not changed:
        print(f"\n({config_mod.config_path(args.config)})")
    return 0


def cmd_devices(args, cfg):
    """List what is plugged in, so nobody has to guess the path."""
    found = devices_mod.candidates(cfg.get("subdir", "AUDIOBOOKS"))
    if not found:
        print("no removable volumes are mounted.")
        print("Plug the player in. Some players need a setting to mount as a\n"
              "drive at all - look for USB Mode -> MSC.")
        return 1

    current = cfg.get("devicePath")
    print(f"{'':2}{'VOLUME':<22}{'SIZE':>9}{'FREE':>9}  PATH")
    for d in found:
        mark = "*" if current and Path(current) == Path(d["path"]) else " "
        note = ""
        if d["hasSubdir"]:
            note = paint(f"  {cfg.get('subdir', 'AUDIOBOOKS')}/ ({d['books']} items)", GREEN)
        print(f"{mark} {d['name'][:21]:<22}{human(d['total']):>9}{human(d['free']):>9}  "
              f"{d['path']}{note}")

    if not current:
        best = found[0]
        print(f"\nSet one with:  absh config --device {best['name']}")
    return 0


def cmd_status(args, cfg):
    require_device(cfg)
    client = client_for(cfg)
    lib = pick_library(client, cfg)
    items = client.items(lib["id"])
    st = device_mod.status(cfg["devicePath"], cfg["subdir"], items,
                           cfg["folderTemplate"], read_tags=not args.no_tags)

    both, srv, dev = st["both"], st["serverOnly"], st["deviceOnly"]
    print(f"{BOLD if not _plain() else ''}{lib['name']}{RESET if not _plain() else ''}"
          f"  {len(items)} on server, {len(both) + len(dev)} on device"
          f"  ({human(st['onDeviceBytes'])} used"
          + (f", {human(st['free'].get('free', 0))} free)" if st.get("free") else ")"))

    if both and not args.only:
        print(paint(f"\non both ({len(both)})", GREEN))
        for b in sorted(both, key=lambda x: (x.get("author") or "", x.get("title") or "")):
            how = "" if b["matchedBy"] == "id" else paint(f"  [matched by {b['matchedBy']}]", DIM)
            if b.get("stale"):
                how += paint("  [changed on the server -> absh pull]", YELLOW)
            print(f"  {b.get('title','?')}  {paint(human(b['bytes']), DIM)}{how}")

    if srv and args.only in (None, "server"):
        print(paint(f"\non the server only ({len(srv)})  -> absh pull", YELLOW))
        for i in sorted(srv, key=lambda x: (x.get("author") or "", x.get("title") or ""))[:args.limit]:
            print(f"  {i.get('title','?')}  {paint(i.get('author',''), DIM)}")
        if len(srv) > args.limit:
            print(paint(f"  ... and {len(srv) - args.limit} more", DIM))

    if dev and args.only in (None, "device"):
        print(paint(f"\non the device only ({len(dev)})  -> absh push", YELLOW))
        for e in dev:
            who = e.get("author") or "unknown author"
            print(f"  {e.get('title','?')}  {paint(who + ' - ' + human(e['bytes']), DIM)}")

    if not (both or srv or dev):
        print("nothing on either side")
    return 0


def cmd_ls(args, cfg):
    require_device(cfg)
    entries = device_mod.scan(cfg["devicePath"], cfg["subdir"], cfg["folderTemplate"],
                              read_tags=not args.no_tags)
    if not entries:
        print("device is empty")
        return 0
    for e in entries:
        files = f"{e['files']} files" if e["files"] > 1 else "1 file"
        print(f"  {human(e['bytes']):>8}  {files:>9}  {e['name']}")
        if e.get("title") and e["title"] != Path(e["name"]).stem:
            print(paint(f"            {e['title']} - {e.get('author','')}", DIM))
    total = sum(e["bytes"] for e in entries)
    free = device_mod.free_space(cfg["devicePath"]).get("free")
    print(f"\n  {len(entries)} book(s), {human(total)}"
          + (f", {human(free)} free" if free else ""))
    return 0


TAGS_PROMPT = ("Have Audiobookshelf embed each book's details (title, author, series, "
               "narrator, cover) into its files first?\nThis is its Embed Metadata tool: "
               "it changes the files in your library, and only works if your API key belongs to an admin.\n"
               "[y]es, [n]o, [a]lways, ne[v]er: ")


def tags_choice(args, cfg, ask=True):
    """Whether this pull writes tags: the flag, else the setting, else ask -
    and with nobody at the keyboard to ask, no."""
    if getattr(args, "tags", None) is not None:
        return args.tags
    v = str(cfg.get("writeTags") or "ask").strip().lower()
    if v != "ask":
        return config_mod.writes_tags(cfg)
    if not ask or not sys.stdin.isatty():
        return False
    while True:
        try:
            a = input(TAGS_PROMPT).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        if a in ("y", "yes", "n", "no", ""):
            return a in ("y", "yes")
        if a in ("a", "always", "v", "never"):
            keep = "always" if a.startswith("a") else "never"
            print(f"  saved writeTags={keep} in {config_mod.remember('writeTags', keep, args.config)}"
                  f" (change it with: absh config --write-tags ask)")
            return keep == "always"


def cmd_pull(args, cfg):
    require_device(cfg)
    if not args.query and not args.all:
        die("name something to pull, or pass --all")
    client = client_for(cfg)
    lib = pick_library(client, cfg)
    items = client.items(lib["id"])
    st = device_mod.status(cfg["devicePath"], cfg["subdir"], items,
                           cfg["folderTemplate"], read_tags=False)
    want = lambda i: matches(f"{i.get('title')} {i.get('author')} {i.get('series')}", args.query)
    # --force goes over every book; otherwise the missing ones, and the ones
    # this tool copied that the server has changed since. Either way only the
    # files and bytes that differ are written.
    if args.force:
        chosen = [i for i in items if want(i)]
    else:
        chosen = [i for i in st["serverOnly"] if want(i)]
        chosen += [b["item"] for b in st["both"] if b.get("stale") and want(b["item"])]
    # Books copied without tags get them now, for a few bytes each - but only
    # ask about that if there is something to ask about.
    untagged = [] if args.force else [b["item"] for b in st["both"]
                                      if b.get("source") == "index" and not b.get("tagged")
                                      and not b.get("stale") and want(b["item"])]
    write_tags = tags_choice(args, cfg, ask=bool(chosen or untagged) and not args.dry_run)
    if write_tags:
        chosen += untagged
    if not chosen:
        print("nothing matches" if args.query else "device is already up to date")
        return 0

    print(f"pulling {len(chosen)} book(s) to {cfg['devicePath']}"
          + (", with Audiobookshelf's tags" if write_tags else ""))
    if args.dry_run:
        on = {b["item"]["id"] for b in st["both"]}
        for i in chosen:
            print(f"  would {'update' if i['id'] in on else 'pull'}  {i.get('title')}")
        return 0
    emit = progress_printer(args.quiet)
    rep = sync_mod.pull(client, chosen, dict(cfg, force=args.force, writeTags=write_tags), emit)
    emit.finish()
    return show_report(rep, "pull")


def cmd_push(args, cfg):
    require_device(cfg)
    client = client_for(cfg)
    lib = pick_library(client, cfg)
    items = client.items(lib["id"])
    st = device_mod.status(cfg["devicePath"], cfg["subdir"], items, cfg["folderTemplate"])
    chosen = [e for e in st["deviceOnly"]
              if matches(f"{e.get('title')} {e.get('author')} {e['name']}", args.query)]
    if not args.query and not args.all:
        die("name something to push, or pass --all")
    if not chosen:
        print("nothing on the device that the server does not already have")
        return 0

    folder_id = cfg.get("folderId")
    if not folder_id:
        folders = client.library_folders(lib["id"])
        if not folders:
            die(f"library {lib['name']} has no folders to upload into")
        folder_id = folders[0]["id"]
        if len(folders) > 1:
            print(paint(f"note: uploading into {folders[0]['fullPath']}; pin another "
                        f"with `absh config --folder <id>`", DIM))

    opts = dict(cfg, libraryId=lib["id"], folderId=folder_id)
    print(f"pushing {len(chosen)} book(s) to {lib['name']}")
    if args.dry_run:
        for e in chosen:
            print(f"  would push  {e.get('title')}  ({e['files']} file(s), {human(e['bytes'])})")
        return 0
    emit = progress_printer(args.quiet)
    rep = sync_mod.push(client, chosen, opts, emit)
    emit.finish()
    return show_report(rep, "push")


def cmd_rm(args, cfg):
    require_device(cfg)
    entries = device_mod.scan(cfg["devicePath"], cfg["subdir"], cfg["folderTemplate"])
    chosen = [e for e in entries
              if matches(f"{e['name']} {e.get('title')} {e.get('author')}", args.query)]
    if not args.query and not args.all:
        die("name something to remove, or pass --all")
    if not chosen:
        print("nothing matches")
        return 0

    print(f"removing {len(chosen)} book(s) from {cfg['devicePath']}:")
    for e in chosen:
        print(f"  {e['name']}  ({human(e['bytes'])})")
    if args.dry_run:
        return 0
    if not args.yes:
        try:
            if input("proceed? [y/N] ").strip().lower() not in ("y", "yes"):
                print("cancelled")
                return 0
        except (EOFError, KeyboardInterrupt):
            print("\ncancelled")
            return 0
    rep = sync_mod.remove([e["name"] for e in chosen], cfg)
    return show_report(rep, "remove")


_KEY_PLACES = {"keychain": "the system keychain", "file": "the config file"}


def cmd_doctor(args, cfg):
    """Check every moving part and say which one is broken."""
    from . import runtime, signing
    ok = True
    print(f"config      {config_mod.config_path(args.config)}")
    where, why = config_mod.key_storage(args.config)
    if where == "keychain" and why:
        print(f"api key     {paint('in the system keychain, NOT READABLE here', RED)}"
              f"\n            {why}")
        ok = False
    elif where != "none":
        print(f"api key     in {_KEY_PLACES[where]}"
              + (paint(f" ({why})", DIM) if why else ""))
    print(f"tags        {tags_mod.available()}")
    env = runtime.status()
    line = {"ready": paint("ready", GREEN), "building": paint("being built", YELLOW),
            "failed": paint("COULD NOT BE BUILT", RED),
            "missing": paint("not built", YELLOW)}[env["state"]]
    print(f"python env  {line}  {env.get('env') or ''}".rstrip())
    if env.get("reason"):
        print(paint(f"            {env['reason']}", DIM))
    tool = signing.ssh_keygen()
    if tool is not None:
        print(f"signatures  checked with {tool}")
    elif signing.available():
        print("signatures  checked with PyNaCl (no ssh-keygen with SSHSIG support)")
    else:
        print(paint("signatures  CANNOT BE CHECKED: no ssh-keygen with SSHSIG support "
                    "(OpenSSH 8.1 or later) and no PyNaCl, so `absh update` will not "
                    "install anything", YELLOW))

    if cfg.get("devicePath"):
        mounted = Path(cfg["devicePath"]).is_dir()
        print(f"device      {cfg['devicePath']}  "
              f"{paint('mounted', GREEN) if mounted else paint('NOT MOUNTED', RED)}")
        if not mounted:
            print(paint("            run `absh devices` to see what is plugged in", DIM))
        ok = ok and mounted
    else:
        print(paint("device      not set - run `absh devices`, then "
                    "`absh config --device <name>`", YELLOW))
        ok = False

    if cfg.get("absUrl") and cfg.get("apiKey"):
        try:
            who = Client(cfg["absUrl"], cfg["apiKey"]).ping()
            print(f"server      {cfg['absUrl']}  {paint('ok', GREEN)} (as {who['user']})")
        except AbsError as e:
            print(f"server      {cfg['absUrl']}  {paint('FAILED', RED)}\n            {e}")
            ok = False
        if key_in_clear(cfg["absUrl"]):
            # A warning, not a failure: home servers on plain http are common.
            print(paint("            plain http: the API key travels unencrypted on the "
                        "network; use https if the server has it", YELLOW))
    else:
        print(paint("server      not configured", YELLOW))
        ok = False
    return 0 if ok else 1


def cmd_tui(args, cfg):
    from . import tui
    return tui.run(cfg, path=args.config)


def cmd_update(args, cfg):
    """Replace this installed copy with a release from GitHub."""
    from . import releases as releases_mod
    from . import update as update_mod

    if args.check:
        try:
            # With no --tag, the same choice the extension's Update button
            # makes - see releases.py for why it is not GitHub's "latest".
            rel = update_mod.find_release(args.tag)
        except update_mod.UpdateError as e:
            die(str(e))
        here = update_mod.installed_release()
        newer = releases_mod.newer(rel["tag"], here)
        print(f"installed   {here}")
        print(f"available   {rel['tag']}"
              + ("  (prerelease)" if rel["prerelease"] else "")
              + ("" if newer else paint("  - nothing newer", GREEN)))
        # Checked here too, so "available" is never shown for a release that
        # `absh update` would then refuse.
        try:
            signed = update_mod.verify_release(rel)
        except update_mod.UpdateError as e:
            print(paint(f"signature   not accepted: {e}", RED))
            return 1
        print(f"signature   good, key {signed['key']}")
        if newer:
            print(paint("            run `absh update` to install it", DIM))
        return 0

    try:
        out = update_mod.apply(args.tag, on_step=lambda m: print(paint(f"  {m}", DIM)))
    except update_mod.UpdateError as e:
        die(str(e))
    if not out["updated"]:
        print(f"{out['current']} is {out['reason']}")
        return 0
    print(paint(f"updated {out['current']} -> {out['latest']}", GREEN))
    # The browser holds the old code in a running helper until the port is
    # reopened, which is what a restart guarantees.
    print(paint("restart your browser to pick it up", DIM))
    return 0


# ---------------------------------------------------------------- parser
def build_parser():
    ap = argparse.ArgumentParser(prog="absh", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="use a different config file")
    ap.add_argument("--device", dest="o_devicePath", help="override the device path")
    ap.add_argument("--url", dest="o_absUrl", help="override the server URL")
    sub = ap.add_subparsers(dest="cmd")

    def common(p, query=True):
        if query:
            p.add_argument("query", nargs="*", help="substrings to match (title, author, series)")
            p.add_argument("--all", action="store_true", help="everything, no filter")
        p.add_argument("-n", "--dry-run", action="store_true")
        p.add_argument("-q", "--quiet", action="store_true")

    c = sub.add_parser("config", help="show or change settings")
    c.add_argument("--key", nargs="?", const=ASK_KEY,
                   help="API key; '-' reads it from stdin, and with no value it is asked for")
    for flag, helptext in (("--url", "Audiobookshelf URL"),
                           ("--device", "player mount path"), ("--subdir", "folder on the device"),
                           ("--template", "folder template"),
                           ("--library", "library id to pin"),
                           ("--folder", "upload folder id to pin")):
        c.add_argument(flag, help=helptext)
    c.add_argument("--rename-m4b", dest="rename_m4b", action="store_true", default=None,
                   help="rename .m4b to .m4a on the device (default)")
    c.add_argument("--no-rename-m4b", dest="rename_m4b", action="store_false",
                   help="keep .m4b as-is")
    c.add_argument("--write-tags", choices=["ask", "always", "never"],
                   help="write Audiobookshelf's tags into copies (default: ask)")
    c.set_defaults(fn=cmd_config)

    s = sub.add_parser("status", help="what is on the server, the device, or both")
    s.add_argument("--only", choices=["server", "device"], help="just one side")
    s.add_argument("--limit", type=int, default=25, help="cap the server-only list")
    s.add_argument("--no-tags", action="store_true", help="skip reading tags (faster)")
    s.set_defaults(fn=cmd_status)

    l = sub.add_parser("ls", help="list what is on the device")
    l.add_argument("--no-tags", action="store_true")
    l.set_defaults(fn=cmd_ls)

    p = sub.add_parser("pull", help="copy books from the server to the device")
    common(p)
    p.add_argument("--force", action="store_true",
                   help="go over books already on the device too (still writes only what differs)")
    p.add_argument("--tags", dest="tags", action="store_true", default=None,
                   help="write Audiobookshelf's tags into the copies, without asking")
    p.add_argument("--no-tags", dest="tags", action="store_false",
                   help="leave the files' tags as they are on the server")
    p.set_defaults(fn=cmd_pull)

    u = sub.add_parser("push", help="upload device-only books to the server")
    common(u)
    u.set_defaults(fn=cmd_push)

    r = sub.add_parser("rm", help="delete books from the device")
    common(r)
    r.add_argument("-y", "--yes", action="store_true", help="do not ask")
    r.set_defaults(fn=cmd_rm)

    dv = sub.add_parser("devices", help="list plugged-in volumes and their paths")
    dv.set_defaults(fn=cmd_devices)

    d = sub.add_parser("doctor", help="check the configuration and connections")
    d.set_defaults(fn=cmd_doctor)

    up = sub.add_parser("update", help="install the latest release of this helper")
    up.add_argument("--check", action="store_true",
                    help="say what is available, change nothing")
    up.add_argument("--tag", help="a specific release, e.g. v1.0.0-alpha.1")
    up.set_defaults(fn=cmd_update)

    t = sub.add_parser("tui", help="full-screen picker")
    t.set_defaults(fn=cmd_tui)
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "fn", None):
        ap.print_help()
        return 0
    overrides = {k[2:]: v for k, v in vars(args).items()
                 if k.startswith("o_") and v is not None}
    # The command line is where a key still in the file moves to the
    # keychain (config.load); the browser's requests leave it.
    cfg = config_mod.load(overrides, path=args.config, migrate=True)
    try:
        with actionlog.to(args.config):
            return args.fn(args, cfg)
    except AbsError as e:
        die(str(e))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    # Into the helper's own environment, if it has one ready: `python3 -m
    # absh.cli` in the installed copy, as the README says, starts on the
    # system's Python. See absh/runtime.py.
    from absh import runtime
    runtime.activate(argv=["-m", "absh.cli", *sys.argv[1:]])
    sys.exit(main())
