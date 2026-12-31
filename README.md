# Audiobookshelf Helper

Copy books between [Audiobookshelf](https://audiobookshelf.org) and any USB
player that shows up as a drive — and copy side-loaded books back the other way.

<p align="center"><img src="docs/flow.svg" alt="Audiobookshelf on the left, absh in the middle, your player on the right. Books move both ways." width="880"></p>

No app on the device, no account, no SMB or NFS mount. Everything goes through
the Audiobookshelf API: if you can open your server in a browser, `absh` can
use it.

## `absh` is the whole tool

A Python program with a command line and a full-screen picker. It needs no
browser at all.

```bash
absh status          # what is where
absh pull redwall    # server -> device
absh push --all      # device -> server
absh tui             # pick interactively
```

The browser extension is a front-end for that same engine, not a second
implementation. It puts badges on the book cards in Audiobookshelf
itself and adds buttons to copy, upload or delete without leaving the page.

Firefox and Chrome both work, through the helper app (below). The Python side runs on macOS, Linux and Windows.

Audiobookshelf **v2.26.0 or newer** — the release that added API keys, which is
how this connects. Settings says so if your server is older. See
[Which Audiobookshelf](#which-audiobookshelf).

## Every book is in one of three states

<p align="center"><img src="docs/states.svg" alt="Three states: on both, server only, device only — with the absh command for each." width="880"></p>

A book that is only on the device (ripped, side-loaded, inherited from an older
player) is identified from the tags inside the file and can be uploaded into
your library.

## Install

### Just the command line

Python 3.9+ and the repository are enough to copy books:

```bash
git clone https://github.com/dadatuputi/audiobookshelf-helper.git
cd audiobookshelf-helper

python3 -m absh.cli devices     # what is plugged in, and where
python3 -m absh.cli config --url http://media.local:13378 --key \
                           --device PLAYER    # asks for the API key
python3 -m absh.cli doctor      # checks every moving part
python3 -m absh.cli status
```

A bare `--key` asks for the key without showing it, and `--key -` reads it
from stdin:

```
absh config --key - < keyfile
```

`--key <api key>` still works, but leaves the key in your shell history and in
the process list.

`--device` takes a full path *or* just the volume name, so `--device PLAYER`
works whether this OS mounts it under `/Volumes`, `/media/you` or
`/run/media/you`.

On Windows, `absh tui` needs `pip install windows-curses`, because Python does
not ship curses there. Every other command works without it.

Two things need the helper's own dependencies (`absh/requirements.txt`, every
version and file pinned by sha256): keeping the API key in the system keychain
(`keyring`), and checking a release's signature with `PyNaCl` where the system
has no `ssh-keygen` that can (below). `install.py` sets them up in an
environment of the helper's own (below). In a checkout, install them into your
own virtual environment:

```bash
python3 -m venv .venv && . .venv/bin/activate
python -m pip install --require-hashes --no-deps --only-binary=:all: -r absh/requirements.txt
```

### Plus the extension

From the [latest
release](https://github.com/dadatuputi/audiobookshelf-helper/releases) you need
two files. Firefox and Chrome both need both files: the extension cannot write
to a player by itself (see [Why there is a native helper](#design-notes)).

- `audiobookshelf-helper-app-<version>.zip` — **the helper app, for your
  computer**, required in Firefox and in Chrome. Unzip it, run `python3 install.py` in that folder, restart the
  browser. It copies itself to a folder of its own — `~/Library/Application
  Support/Audiobookshelf Helper` on a Mac, `~/.local/share/audiobookshelf-helper`
  on Linux, `%LOCALAPPDATA%\Audiobookshelf Helper` on Windows — so the
  download can be deleted afterwards. Updates go there too.
- `audiobookshelf-helper-firefox-extension-<version>.xpi` (open it in Firefox),
  or `audiobookshelf-helper-chrome-extension-<version>.zip` (unzip it, then
  Load unpacked).

Or [build it yourself](#building-locally), and register the helper so the
browser knows where to find it:

```bash
python3 native/install.py
```

Then load the extension:

- **Firefox** — `about:debugging#/runtime/this-firefox` → Load Temporary Add-on
  → `extension/dist/firefox/manifest.json`. Temporary add-ons unload on
  restart; a signed `.xpi` from the releases page installs permanently.
- **Chrome** — `chrome://extensions` → Developer mode → Load unpacked →
  `extension/dist/chrome`

`install.py` takes `--dry-run` and `--uninstall` (which removes the installed
copy too). A checkout is registered where it is, so what you edit is what runs.
The browser is pointed at a generated launcher: a `.bat` on Windows, which
cannot execute a `.py` directly, and a shell script elsewhere. The launcher
runs the helper's own Python environment. If that one goes, it falls back to
the Python you installed with, and then to `/usr/bin/python3`. If the helper's
files are missing, it says so on stderr (Firefox's Browser Console).

**The helper's Python environment.** `install.py` makes a virtual environment
in the helper's folder (`absh-venv/`, from the Python you run it with) and
installs `absh/requirements.txt` into it with `pip install --require-hashes
--only-binary=:all:`: only the versions and files the repository pinned, no
compiling. It first installs the pip pinned in `absh/requirements-pip.txt`, the
same way, since the pip a new environment starts with can be too old for the
pinned wheels. Each step runs isolated (`python -I`, `pip --isolated`), so
neither the folder it runs from nor `PIP_*` settings or `pip.conf` change what
is installed; a proxy in `HTTPS_PROXY` still applies.

That needs the network (`pypi.org` and `files.pythonhosted.org`) at install. It
needs it again whenever the environment is rebuilt (below), which the helper
may do in the background when it starts. [store/PRIVACY.md](store/PRIVACY.md)
says what those requests carry, which is nothing of yours.

On Debian and Ubuntu it needs the `python3-venv` package:

```
sudo apt install python3-venv
```

If it cannot be built, `install.py` says why and the helper still works,
without the keychain and without updating itself. The helper tries again by
itself (at most every six hours). `python3 -m absh.cli doctor` in its folder
says how it stands.

The environment is made from your Python's versioned name (`python3.13` rather
than the `python3` beside it), so when Homebrew or your distribution moves
`python3` to a newer Python, the helper keeps using the one it was built with,
and keeps updating itself, until that one is uninstalled. It is rebuilt beside
the old one whenever the requirements change or the Python it was made from is
uninstalled or changes version, and kept across a reinstall.

Each release is signed twice with the same key: `SHA256SUMS.sig`, and
`SHA256SUMS.sshsig` in OpenSSH's standard SSHSIG format.

The helper checks the second with the system's own `ssh-keygen -Y verify`
(OpenSSH 8.1 or later: macOS, current Linux distributions, and recent Windows
10/11 builds with the OpenSSH Client feature, which is optional there), so
updating needs nothing from this environment.

It checks the first with PyNaCl from this environment:

- where there is no such `ssh-keygen` (RHEL 8 and its clones ship 8.0; Windows
  without the feature);
- for releases up to v1.0.0-beta.9, which carry no `SHA256SUMS.sshsig`;
- when the SSHSIG check fails.

That last case covers a change of signing key: for one release `SHA256SUMS.sig`
carries both keys but `SHA256SUMS.sshsig` only the new one, so a copy that pins
only the old key updates only if its environment is working.

Where neither check is available, the helper keeps working but cannot update
itself:

- on Debian and Ubuntu without `python3-venv`, install that package;
- on platforms PyNaCl publishes no wheels for (32-bit ARM, ppc64le), install
  the OpenSSH client or update by hand — download the new helper app and run
  its `install.py` again.

`absh doctor` says which check this copy uses.

### Sandboxed browsers on Linux

A browser installed as a Snap or a Flatpak cannot start a program outside its
sandbox by itself, and the helper is one. `install.py` says which of these it
finds.

- **Firefox as a Snap** (Ubuntu's default) works. It asks Ubuntu's desktop
  portal to start the helper. The portal reads the manifest `install.py` writes
  to `~/.mozilla/native-messaging-hosts` and starts the helper outside the
  sandbox, where it can reach your player. The first time the extension
  connects, Ubuntu asks whether to allow it: choose **Allow**. If you chose
  *Don't allow*, run the command `install.py` printed (a `gdbus call …
  SetPermission webextensions … snap.firefox "['yes']"`), then restart
  Firefox. The portal needs Ubuntu 22.04 or later; `install.py` says if yours
  lacks it. A weekly CI job installs the Snap and checks this end to end.
- **Firefox as a Flatpak** works only where the same portal exists, which most
  distributions do not have yet — and even there, Flathub's Firefox does not
  use it until told to. Where the portal exists (Ubuntu), open `about:config`,
  set `widget.use-xdg-desktop-portal.native-messaging` to `1`, restart Firefox,
  and choose **Allow** when asked; this opens nothing else in Firefox's
  sandbox. `install.py` says so, with the Flatpak's own "undo Don't allow"
  command. Without the portal, Settings will say the helper is not installed.
  Use Firefox from your distribution or from Mozilla instead. The weekly job
  checks all three: as installed, with the setting, and with no portal. There
  is a workaround — give the Flatpak permission to run programs on the host
  (`flatpak override --user --talk-name=org.freedesktop.Flatpak
  org.mozilla.firefox`) and point a manifest at a `flatpak-spawn --host`
  wrapper — but that lets anything in Firefox run anything on your computer,
  which is the protection a Flatpak exists to give. This project does not set
  it up for you.
- **Chromium or Chrome as a Snap or Flatpak** cannot start the helper, and
  the extension needs it. Install Google Chrome from its `.deb` or `.rpm`
  (<https://www.google.com/chrome/>) instead. On Ubuntu, `apt install
  chromium-browser` installs the Snap, so Ubuntu's own Chromium is no way
  out. Firefox's Snap works too, through the desktop portal on Ubuntu 22.04
  or later (see above).

### Chrome used to work without the helper

Earlier versions could copy in Chrome without the helper, to a folder chosen in
Settings. That mode is gone. It was a second copy of the helper in JavaScript,
and it could only do less. Chrome now needs the helper, as Firefox always has.
If you used it, the popup and Settings say so and show how to install the
helper. The first time the new version starts, the extension clears what that
mode stored: its settings, the chosen folder, and any copy still queued for
that folder. Books already on the player stay as they are, and the helper
recognises them.

### Updating the helper

In the extension: Options → **Helper** shows which version is installed and
whether a newer release is out, and installs it with **Update** — no terminal,
and no browser restart, because the old helper exits once it has replaced
itself and the next request starts the new one. The popup shows one line when
an update is waiting. The helper asks GitHub at most once a day on its own (or
when you press **Check for updates**); the extension itself has no access to
GitHub, and nothing is installed without the click. When this copy cannot
update itself — a git checkout, a folder you cannot write to, or a build that
pins no signing key — the page says which, in the helper's own words, and shows
no button.

Or on the command line, in the installed copy - the folder `install.py` copied
the helper into, not the one you unzipped. An update replaces the files of the
copy it runs from, and the browser starts the installed one, so run from the
download, it would update a folder nothing uses:

```bash
cd ~/Library/"Application Support/Audiobookshelf Helper"            # Mac
cd "${XDG_DATA_HOME:-$HOME/.local/share}/audiobookshelf-helper"     # Linux
cd /d "%LOCALAPPDATA%\Audiobookshelf Helper"                        # Windows (Command Prompt)

python3 -m absh.cli update --check   # what is available, and whether it is signed
python3 -m absh.cli update           # install it, then restart the browser
python3 -m absh.cli update --tag v1.0.0-beta.8    # go back to a specific release
```

On Windows, where there is no `python3`, use `py` (or `python`) in its place:
`py -m absh.cli update`.

Downloading the new release's helper app zip and running `python3 install.py`
in it again also works: it replaces the installed copy. That skips the
signature check below, so it is the same trust decision as your first install.

Both choose the release the same way. A copy of a prerelease is offered the
next prerelease; a copy of a stable release only stable ones. Neither will touch
a git checkout — update that with git.

Either way, it installs only a release whose `SHA256SUMS` is signed by a key
your installed copy already trusts (`absh/release_keys.py`), whose signed
manifest names the release you asked for, and whose archive matches that
manifest. The maintainer chose to have CI hold the signing key, as the
`RELEASE_SIGNING_KEY` Actions secret, so that releasing needs no manual step.
That means a signature proves a release came out of this repository's release
workflow: an archive swapped in afterwards, or a build from anywhere else, is
refused. It does not hold against someone who can run workflows in this
repository or controls the maintainer's GitHub account; they can sign too (see
D1 in `docs/DEFICIENCIES.md`). It will not quietly downgrade you either: an
older release is installed only when named with `--tag` on the command line,
and only if it too is signed; the Update button only ever goes forward. After
swapping the files it starts the new helper and has it list a test device; if
that fails, the previous version is put back.

Updating from v1.0.0-beta.8 or earlier: those releases' updater knows
nothing of the helper's Python environment, so the new helper builds it
itself, in the background, the first time it starts (its log is
`absh-venv/build.log`). Until it is ready the helper runs on the Python it
was installed with: the API key stays in the config file, and **Update**
says it cannot check signatures yet. The launcher those releases wrote stays
as it is; the helper moves into its environment by itself once it is ready.
Each later update sets up the new version's environment before its
self-check, and puts the previous version back if that fails.

There is no switch to skip the signature check. Releases from before signing
began (`v1.0.0-alpha.3` and earlier) are not signed, so `absh update` refuses
them; to install one, download its helper app zip and run `python3 install.py`,
which is the same trust decision as your first install.

## Configure

Toolbar icon → the **Library** card, or `absh config`, or <kbd>s</kbd> in the TUI. All three write
the same file.

| Setting | Notes |
|---|---|
| Audiobookshelf URL | e.g. `http://media.local:13378` |
| **Grant access** | Extension only. Required — [see below](#the-permission-grant) |
| API key | Audiobookshelf → Settings → API Keys (v2.26.0 or newer) |
| Device path | Absolute, e.g. `/Volumes/PLAYER` or `E:\`. In the extension it is set from the toolbar popup's **Player** strip, not Options — it changes more often than anything else here. **Detect** lists what is plugged in, and the popup opens the strip by itself when the saved player isn't connected |
| Folder on device | `AUDIOBOOKS` by default, set beside the player in the popup. Some players give a named folder resume and bookmarks — check your manual |
| Folder template | `{author}` `{title}` `{series}` `{narrator}`. Also how a book is recognised on the device, so changing it makes synced books look absent. Two editions of one book (a full-cast recording and a single narrator) never share a name: the second gets its narrator added, or a number. Names are cut to 80 characters, at a word, so that no path on the player passes the 260 that Rockbox and Windows can open. A cut keeps an ending like "(Full Cast)", and a long list of authors gives way to the first |
| Rename m4b → m4a | Leave on unless your player handles `.m4b` |

### Which API key to use

The helper keeps the key in your system's credential store through `keyring`:
the macOS Keychain, Windows Credential Manager, or the Secret Service on Linux
(GNOME Keyring, or KDE's wallet where it offers the Secret Service).
`~/.config/absh/config.json` then says `"apiKeyStore": "keychain"` in its
place.

A key already in that file is moved to the store the next time `absh` runs on
the command line with a store that works, and only once the store has given the
same key back. The browser's requests leave the key where it is, and only the
requests that talk to your server read the key at all, so opening a page never
sets off a keychain prompt. Until then, and wherever no store answers (no
Secret Service on a headless Linux machine, a session without a desktop, the
helper's environment not built yet), the key stays in the file, readable only
by you, as before.

A key in the file wins over one in the store, so setting it where the store
cannot be reached (`absh config --key`) always takes. A file named with
`--config` or `$ABSH_CONFIG` keeps its own key. `ABSH_KEYRING=off` keeps the
key in the file. `absh config` and `absh doctor` say where the key is.

Going back to v1.0.0-beta.8 or earlier with `absh update --tag` moves the key
back into the file first, since those read it only there.

`install.py --uninstall` removes the key from the store, along with the config
file's `apiKeyStore` line; the rest of the file stays. If the store does not
answer within its time limit, it says so, and the entry named
`audiobookshelf-helper` can be removed by hand.

The extension keeps its own copy in its storage, as plain text. Anything
running as you can read one or the other, so give the key as little as it
needs and an end date:

- **Make it for a regular user, not an admin.** An admin creates the key in
  Settings → API Keys and picks the user it acts as. A regular user who can
  see the library you sync and may download (Audiobookshelf's default for a
  new user) is enough to list, copy and match books. Two of that user's
  defaults are off: tick **Can Upload** if you put books from the player
  back on the server (push), and **Can Access Explicit Content** if your
  library has books marked explicit, or Audiobookshelf leaves them out.
- **Set it to expire.** Audiobookshelf v2.26.0 and newer let a key expire; a
  key with no expiry works until someone deletes it. When it runs out,
  Audiobookshelf answers 401 and the helper says to check the API key; make
  a new one and paste it in.
- **An admin's key only for Embed Metadata.** The optional server-side
  embed ([Tags](#tags), below) runs a tool only an admin may run.
  If you want it, use an admin's key with an expiry; if not, a regular user's
  key with the two permissions above loses nothing else.

Sources: the v2.26.0 release notes
(https://github.com/advplyr/audiobookshelf/releases/tag/v2.26.0, "API Keys
that act on behalf of users") and `server/controllers/ApiKeyController.js` in
Audiobookshelf, where `expiresIn` (seconds) sets the expiry and the key is
stored against the chosen `userId`.

### What the helper changed

The helper keeps a record of what it changes: each book removed from the player
(or refused), each book uploaded to the server, each folder marked as the
player, each update of the helper itself, and each build of its Python
environment (when it started, and whether it was built or why it failed). For
the last few builds, pip's own output is in `absh-venv/build.log` and
`build.log.1` to `.3` in the helper's folder.

The record is `absh.log` beside the config file (or beside `$ABSH_CONFIG` or
`--config`), by default:

```
~/.config/absh/absh.log
```

It is kept to 1 MB with three older files (`absh.log.1` to `.3`). Both the
extension's helper and `absh` on the command line write to it.

A line is a time, the action, and its details:

```
2026-12-24T10:15:02+0000 remove player="PLAYER" name="AUDIOBOOKS/Brian Jacques - Redwall.m4a"
2026-12-24T10:16:40+0000 push title="Mossflower" files=["Mossflower.m4b"] library="lib_1" folder="fol_1"
```

It holds book and file names, the player's folder name, library and folder
ids, and HTTP statuses and system error messages for what failed. Marking a
folder as the player logs that folder's full path, on purpose: it is what the
action changed. Never the API key or the server's address.

### The permission grant

The extension ships with **no host permissions and no content script**. On a
fresh install it can reach no site at all. Check `chrome://extensions`: site
access is empty.

Because Audiobookshelf is self-hosted, its address isn't knowable at build time.
So *Grant access* computes the single origin pattern for the URL you typed
(`http://media.local:13378/*`) and requests only that. The toolbar button is
then registered at runtime for every page on that origin. Audiobookshelf is a
single-page app: you open the server and it routes to the library or a book
without loading a page, so a script matched against `/library/*` would never run
for most people.

This is why the manifest lists `*://*/*` under `optional_host_permissions` and
never requests it as written.

## Use

### From the command line

```bash
absh devices             # find the device
absh status              # the three-way picture
absh ls                  # what is on the device
absh pull redwall holes  # match on title, author or series
absh pull --all
absh push --all          # upload everything the server does not have
absh rm redwall          # asks first; -y to skip
absh tui                 # full-screen picker
absh doctor              # why isn't it working
```

`pull`, `push` and `rm` take `--dry-run`. `pull` copies what the device does not have,
and updates what it copied before when Audiobookshelf has changed it since. It
goes file by file and writes only what differs: a file the server has not
touched is not downloaded at all, and a file that did change is compared in
blocks against the copy, so only the changed sectors are written. `absh pull
--all` is cheap to re-run. `--force` goes over every matching book, for when
you do not trust what is there, and still writes only what differs.

#### Tags

Audiobookshelf keeps a book's details (title, author, series, narrator) in its
database, and writes them into the files only when you run its **Embed
Metadata** tool. A pull can run that tool for you, through the server's API,
before it copies a book, so the copy on the player carries the same title,
author, series, narrator, cover and chapters, and the player's own library
shows books the way Audiobookshelf does.

Before you say yes, know what that means:

- **It changes the files in your library**, not just the copies. It is the same
  thing the button on the book's page does.
- **Your API key must belong to an admin.** It is the key you already set.
  Whether it counts as an admin's key depends on the user it acts as (Settings
  → API Keys). With a regular user's key the book is copied as it is, and the
  pull says why.
- **A book's files are fetched again after an embed**, because the server has
  rewritten them. Only the sectors that differ are written to the player, but
  the download is the whole book. A book is embedded again only when its
  details change.
- **If the embed fails, the book is not copied.** Afterwards the helper asks
  the server what the book's files now hold, and a book whose files lack the
  details is left off the player, with the reason. Most often Audiobookshelf
  cannot write to the book's folder; fix that, or copy that book without tags.

`pull` asks the first time (`[y]es, [n]o, [a]lways, ne[v]er`; always and never
are saved). `--tags` and `--no-tags` answer for one run, and `absh config
--write-tags ask|always|never` sets it. With nobody at the keyboard it does not
embed. The TUI asks the same way, and <kbd>w</kbd> in its settings changes it.

In the TUI: <kbd>space</kbd> selects, <kbd>a</kbd> selects everything shown,
<kbd>/</kbd> filters, <kbd>p</kbd> pulls,
<kbd>u</kbd> pushes, <kbd>d</kbd> deletes, <kbd>r</kbd> refreshes,
<kbd>s</kbd> opens settings, <kbd>q</kbd> quits. Settings is also where you pick
the device from a list of what is mounted, so the TUI is usable before anything
is configured beyond the server.

### In Audiobookshelf

Every cover gets a strip along its foot: **✓ On <player>**, **Copying…** with a
bar, **Waiting to copy**, or **Copy to player**, where the whole strip is the
button.

A book's own page gets **Copy to <player>** under Play, or **Remove from
<player>** when it is already there, with a line saying how it stands. Remove
asks once more, in place, before it deletes anything.

A series, author, collection or playlist page gets one button beside the page's
own: **Copy series to <player> · 4 books, 2.1GB**. It copies everything that
page lists that the player lacks. When that is more than ten books, it asks
once more, in place. When they would not fit, it says so instead.

The button in Audiobookshelf's toolbar says which player is connected and how
much of the library is on it ("SANSA · 3 of 28 on it"), and opens the book
picker. Copies started here run in the extension's background, so the popup
shows them too.

Books on the device but *not* in your library appear in a panel with an
**Upload** button. Each also has a **✕** that deletes it from the player once
you confirm it in the row: the player's copy may be the only one.

### In the popup

Your library on the left, your player on the right, and three directions
between them: **To player**, **Both**, **To library**, each with its count.
Tick and press the button, which names what it will do and where ("Copy 2 to
AGPTEK A02", with the size against the free space). Each row's second line is
narrator and length, which is what tells two versions of a book apart; the
chevron opens the rest, with the cover. While a filter is on, each tab counts
"7 of 345". **Remove** on Both asks once more, in place, before it deletes
anything from the player.

A copy belongs to the extension, not the popup: close it and reopen it and the
copy is still there, row by row, with the overall progress under the shelf.
Books queued one after another - cover after cover - count as one run. Unplug
the player mid-run and it pauses ("Paused · SANSA disconnected"), leaving no
half-written book behind; plug it back in and it carries on, with a book cut
off partway picking up from its next file. Quitting the browser mid-run loses
nothing either: the queue is kept and resumes next time. **Cancel the rest**
drops a paused run.

**Force copy.** On **Both**, tick the box at the top to select every
book on the player, then **Force copy** (<kbd>F</kbd>). A book's own page has a
**Force copy** button beside Remove. Each book is checked against
Audiobookshelf file by file and only the 4 KB pieces that differ are written,
so a copy that is already right costs a download and no writes. When it is done
the popup says what it found, such as "35 checked, 2 changed, 1.2 MB written". With tags on,
a book whose details were never embedded, or have changed, is embedded first.
A book keeps its
place and its file names on the player, even ones you have renamed there. From
the command line it is `absh pull --all --force`.

While copying, the toolbar icon shows how many books are left (point at it for
"copying 10 of 35"), then a check when it is done,
and a notification says so if the popup is closed.
Click the **Player** card to change player: the one that looks most like yours
is offered in purple, and nothing is saved until you press **Use**. Every action
has a key, printed on it: <kbd>/</kbd> filter, <kbd>⏎</kbd> the main button
(except Remove, which takes a click, and not from the filter),
<kbd>R</kbd> re-read, <kbd>F</kbd> force copy, <kbd>D</kbd> detect, <kbd>,</kbd>
settings, <kbd>Y</kbd> / <kbd>N</kbd> to answer the tags question, <kbd>Esc</kbd>
cancel. Light or dark
follows your system. A line under the status says when a helper
update is waiting — see [Updating the helper](#updating-the-helper).

## Finding the device

There is no reliable, dependency-free way to ask an OS "which of these is a USB
audio player", so it doesn't try. It lists the removable
volumes that *are* mounted and ranks them by how player-like they look — a
volume that already has your books folder wins outright, one this tool has
synced to before is next, and a small volume beats a large one. You pick.

```
  VOLUME                     SIZE     FREE  PATH
* PLAYER                    7.4GB    2.1GB  /Volumes/PLAYER  AUDIOBOOKS/ (12 items)
  Time Machine              2.0TB    412GB  /Volumes/Time Machine
```

All three front-ends offer it: `absh devices`, <kbd>s</kbd> in the TUI, and the
**Detect** button in the extension's toolbar popup, under **Player**.

If your player mounts somewhere the desktop conventions do not cover — by hand
under `~/mnt`, or from an idiosyncratic fstab entry — set `ABSH_DEVICE_ROOTS`
to the mount point (several separated like `PATH`) and that replaces the search
entirely.

The extension names the player in each request, so the helper checks it before
copying to it, deleting from it or uploading from it. It trusts only these
folders, and refuses any other, so a request cannot point it at, say, your
home folder:

- a volume from that search: each folder in `/media`, `/media/$USER`,
  `/run/media`, `/run/media/$USER` and `/mnt` on Linux, every volume in
  `/Volumes` but the boot volume on macOS (so an internal second disk too), and
  removable drives on Windows, network mounts aside — or, when it is set, each
  folder in `ABSH_DEVICE_ROOTS` instead;
- the device set with `absh config --device`;
- a folder holding a real `.absh/` folder (not a link to one): the index this
  helper writes on every copy, or the empty one written when you say a folder
  is your player.

A player that mounts somewhere else — an fstab line such as `/srv/player`, or a
USB SSD that Windows reports as a fixed disk — is refused at the first copy,
and the popup offers **Use *folder* as the player**. That writes the empty
`.absh/` into it, and the copy carries on. It will not mark your home folder or
any folder above it, the system disk's root, a link, or anything that is not a
folder. On the command line, `absh config --device` does the same job.

On macOS the boot volume is deliberately skipped: it appears under `/Volumes` as
a symlink to `/`, and offering it as a "device" would point `remove` at your
whole filesystem.

## How books are matched

The hard part of two-way sync is deciding that a folder on a USB stick *is* a
given library item. Three steps, in order:

1. **The sidecar index.** Whenever this tool puts a book on a device it records
   the item id in `<device>/.absh/index.json`. Exact and instant.
2. **The expected name.** A folder matching what the template would have
   produced.
3. **Embedded tags.** Title and author read from the file itself, normalised so
   "The Hobbit"/"J.R.R. Tolkien" and "Hobbit, The"/"JRR Tolkien" agree.

A book is only reported as *device only* — and offered for upload — once all
three have failed to find it on the server. That is what stops a hand-copied
file with a scruffy name being uploaded when your library already has it.

Deleting the index is harmless; matching just falls back to tags.

## Building locally

**From a fresh clone, in the repo root:**

```bash
python3 extension/build.py     # -> extension/dist/firefox, extension/dist/chrome
python3 native/install.py      # register the helper, then restart the browser
```

No `npm install`, no bundler — the extension builds with **Python alone**. Node
is only for the tests and linters.

> **Where did it go?** `extension/dist/`, not `dist/`. It is gitignored, so it
> will not appear in `ls` at the repo root. The build prints the full path and
> the load instructions when it finishes.

`--target firefox` or `--target chrome` builds just one. Re-run after any change
under `extension/src/` and press reload in the browser; there is no watch mode
because the build is a file copy plus a generated manifest and takes about a
tenth of a second.

### The release artefacts, byte-for-byte

`tools/package.py` is the same script the release workflow runs:

```bash
python3 tools/package.py                       # stamped v0.0.0, into release/
python3 tools/package.py --tag v1.0.0-alpha.1  # exactly what that tag ships
```

Four archives, plus `SHA256SUMS` and a `release-info.json`: a Firefox bundle
(`manifest.json` at the root, as AMO wants), a Chrome bundle, the helper app
(`absh_host.py`, `install.py`, `identity.py`, `identity.json` and the `absh/`
package — unzip and run `python3 install.py`), and a source archive for AMO's
source-code review.

### npm scripts, if you prefer them

```bash
npm install                    # only needed for tests and linters
npm run build                  # python3 extension/build.py
npm run package                # python3 tools/package.py  (add -- --tag vX.Y.Z)
npm run icons                  # regenerate the PNG set
npm test                       # python + unit + e2e
npm run test:py                # no node needed
npm run lint:ext               # web-ext lint, the check AMO runs
```

## Design notes

<details>
<summary><b>Why there is a native helper</b></summary>

A browser extension **cannot** write to a USB device. Two hard limits, both
verified. The architecture collapses without them, so don't "simplify" them
away:

1. **`downloads.download({filename})`** — per MDN: *"Absolute paths, empty
   paths, path components that start and/or end with a dot (.), and paths
   containing back-references (`../`) will cause an error."* Everything lands
   under the browser's Downloads folder.
2. **`showDirectoryPicker()`** — the File System Access API that would grant
   write access to a chosen folder — is not implemented in Firefox, and
   Mozilla's position is that it should not be.

So the extension is a UI and the Python engine does the work. The engine can
destroy data, so it carries the heavier tests. With the helper,
the extension never talks to Audiobookshelf directly — it asks the helper,
which uses the same client the command line does, so the two can never disagree
about what is on your device.

Chrome does have the picker, but it keeps an extension's grant only while one
of the extension's own tabs is open, and asks again after a restart. Chrome
once carried a second backend on it: a JavaScript port of the helper for people
who would not install one. It was removed so that there is one implementation,
and both browsers use the helper.
</details>

<details>
<summary><b>Why the m4b → m4a rename works</b></summary>

An `.m4b` *is* an MP4/AAC container. Players that reject `.m4b` are refusing the
extension, not the codec — their decoder handles the AAC-LC inside perfectly
well. Renaming is lossless and instant: no transcoding, no quality change.

The trade-off is chapters. One long `.m4a` gives no chapter navigation on a
simple player; keep a book as multiple files if you want to skip around.
</details>

<details>
<summary><b>Why the API key never goes in a URL</b></summary>

Audiobookshelf accepts a key as `?token=` as well as a Bearer header, and an
early version of this built such URLs for downloads. A key in a URL ends up in
server logs, proxy logs and browser history, so every request — downloads
included — sends it only in the `Authorization` header. `store/PRIVACY.md`
says so, and a test holds the code to it.
</details>

<details>
<summary><b>How the extension knows which card is which book</b></summary>

From the API responses Audiobookshelf itself fetched, captured by a small
page-world script. The DOM never carries the id — cards render as
`#book-card-{index}` and the id lives in Vue component state, so scraping it
would break on any upstream release. If the mapping is unavailable the page is
left alone rather than showing badges that might be wrong.
</details>

<details>
<summary><b>Other things worth knowing</b></summary>

- Multi-file books copy as `001 - …`, `002 - …` so they sort correctly; disc
  subfolders are flattened in order.
- Names keep their letters: accents come off Latin letters (Chödrön is
  Chodron), other scripts such as Cyrillic, Greek or Japanese stay as they are,
  and `<>:"/\|?*` and punctuation outside ASCII are dropped. Names Windows
  reserves for devices get a `_` (`CON` is `CON_`), and dots ending a name are
  dropped, so a card Windows writes can hold every book. A name is cut at 80
  bytes of UTF-8, the unit Rockbox's 260-byte path limit counts in.
- Some older players (SanDisk Clip+ and Clip Zip among them) need
  **Settings → USB Mode → MSC** before they mount as a drive at all.
- Firefox and Chrome disagree on exactly two manifest keys, so `build.py` emits
  both rather than shipping a lowest-common-denominator manifest: background is
  `{"scripts": [...]}` vs `{"service_worker": ..., "type": "module"}`, and the
  add-on id is `browser_specific_settings.gecko.id` vs one derived from `key`.
- `lib.js` is a classic script with a CommonJS tail: it has to load three ways
  without a bundler — Firefox's MV3 `background.scripts`, Chrome's module
  service worker, and node for tests.
- `playwright-webextext` is gone. It crashes on any MV3 add-on with no
  `content_scripts`, because `overridePermissions()` short-circuits into
  `manifest.optional_permissions.length` when that key is absent. Firefox
  manifest validation is covered by `web-ext lint` — Mozilla's own
  addons-linter, the same check AMO runs on submission.
</details>

<details>
<summary><b>Layout</b></summary>

```
absh/             THE ENGINE - standard library, plus requirements.txt where noted
  abs_api.py      Audiobookshelf client: libraries, items, download, upload
  embed.py        the tags Audiobookshelf's "Embed Metadata" would write
  device.py       scans the device; produces the three-way diff
  devices.py      finds mounted volumes and ranks them
  mounts.py       waits for a volume to be plugged in or removed
  tags.py         embedded metadata: MP4 and ID3 readers, stdlib only
  index.py        the sidecar .absh/index.json written on the device
  naming.py       on-device naming, shared by every operation
  sync.py         pull, push, remove
  atomic.py       swaps a finished file into place
  actionlog.py    the record of removals, uploads, adopted folders, updates
  config.py       defaults < file < environment < arguments; the key in the keychain
  cli.py          absh status/ls/pull/push/rm/doctor/config/devices/tui
  tui.py          curses picker
  host.py         the native-messaging protocol
  layout.py       what a helper release is made of, file by file
  version.py      which release this copy came from
  update.py       absh update: verify the signature, swap, self-check, roll back
  releases.py     which release is latest, by semver, prereleases included
  signing.py      the signed-release format; SSHSIG by ssh-keygen, Ed25519 by PyNaCl
  runtime.py      the helper's own Python environment: build, find, move into
  requirements.txt  PyNaCl and keyring, every file pinned by sha256
  requirements-pip.txt  the pip that installs them, pinned the same way
  release_keys.py the signing keys an installed copy trusts
extension/
  identity.json   the add-on id, host name and Chrome key - one source of truth
  identity.py     reads it
  icons/          make_icons.py generates the PNG set with no dependencies
  src/            manifest.base.json, background, page-hook, content, popup, options
  build.py        emits dist/firefox and dist/chrome
native/
  absh_host.py    thin shim: finds the absh package and runs absh.host
  install.py      registers the helper (6 OS x browser combinations)
tools/            package.py, sign_release.py, release_version.py,
                  verify_release.py, check_upstream.py
store/            privacy policy and store listing copy
tests/            python (engine, protocol, build, packaging) | js | e2e |
                  real (a real Audiobookshelf) | sandbox (Snap, Flatpak)
docs/             the diagrams above, screenshots, and DEFICIENCIES.md
```
</details>

## Tests

```bash
python3 -m pip install --require-hashes --no-deps --only-binary=:all: -r absh/requirements.txt
python3 -m unittest discover -s tests/python -p 'test_*.py' -v
ABSH_UPGRADE_TEST=1 python3 -m unittest tests/python/test_update_from_release.py -v
npm install && npx vitest run                                    # unit
npx playwright install --with-deps chromium firefox
npx playwright test                                              # e2e
```

`tests/e2e/extension.spec.js` covers the full loop: a real Chromium loads the
built extension, spawns the real native helper, lists a stand-in Audiobookshelf,
pulls a book to a temp "device", sees it move between tabs, side-loads a tagged
file the server has never heard of, uploads it, and deletes — all asserted
against files on disk and the bytes the server received.

`tests/python/absh_cases.py` runs a few hundred naming, pull, push, remove,
scan and tag-reading cases through absh itself. Their output is committed under
`tests/python/fixtures/absh_cases/`, and `test_absh_cases.py` compares a fresh
run with it byte for byte. Any change to what absh does shows up as a diff.
After a deliberate one, `python3 tests/python/absh_cases.py --write`
regenerates the files. The same test runs every pull again on a disk that folds
Unicode forms and one that folds case, as macOS and FAT player cards do.

Headless Chromium draws no permission bubble, so `permissions.request()` never
resolves there. The granted state is seeded into the test profile instead, and
the *un*-granted first-run experience gets its own context. Set
`ABSH_CHROMIUM_PATH` / `ABSH_FIREFOX_PATH` if your environment ships a browser
at a fixed path rather than the revision Playwright downloads.

| CI job | Coverage |
|---|---|
| `workflow-lint` | `zizmor` on the workflows |
| `native` | ubuntu × macos × windows: the bundles, the helper's pinned wheels (so a pin with no wheel for the newest Python fails), the Python suite, the installer dry-run, and `tests/host_smoke.py` (the engine's pull → status → remove, then the host protocol). Python 3.9 / 3.11 / 3.13 / 3.15; on a pull request, macOS (Intel, `macos-26-intel`) and Windows run only 3.9 and 3.15 |
| `update-from-release` | ubuntu × macos × windows on Python 3.12, and ubuntu and windows on 3.15: installs the newest published release, has its own updater install a release built from this commit (signed with a test key it is given to trust), waits for the helper to build its environment, checks the config, the key (moved to a stand-in keychain by the command line) and a player's index survive, then updates once more with the new updater |
| `extension-lint` | `web-ext lint` (zero errors, warnings and notices) + `addons-linter` |
| `firefox-review-check` | posts what AMO's validator says about the Firefox bundle as its own check; informational |
| `extension-unit` | vitest on node 22 / 24 |
| `e2e` | Playwright, chromium (full loop) + firefox (DOM contract) |
| `real-server` | a real Audiobookshelf at both ends of the supported range ([Which Audiobookshelf](#which-audiobookshelf)) |
| `package` | the real release packaging, so a tag can't fail on it |

## Releasing

```bash
git tag v1.0.0-alpha.1 && git push --tags     # prerelease
git tag v1.0.0         && git push --tags     # stable
```

`.github/workflows/release.yml` runs the whole CI suite, then builds, packages
and publishes. A prerelease is **never** submitted to a public store — it gets
signed through AMO's unlisted channel instead, which needs no review and
installs permanently. Stable tags go to both stores. Every publishing step skips
cleanly when its credentials are missing, so the pipeline is safe to run before
any store account exists.

The release notes are generated, with one exception: what a release changes,
and anything its users have to do, goes in `docs/release-notes/<tag>.md`
(for example `docs/release-notes/v1.0.0-beta.10.md`). Commit it before cutting
the tag; the workflow puts it at the top of that release's notes, and keeps it
there when the tag is re-cut.

| Secret | For |
|---|---|
| `AMO_JWT_ISSUER`, `AMO_JWT_SECRET` | Firefox signing and submission |
| `CWS_CLIENT_ID`, `CWS_CLIENT_SECRET`, `CWS_REFRESH_TOKEN`, `CWS_ITEM_ID`, `CWS_PUBLISHER_ID` | Chrome Web Store, through [`chrome-webstore-upload-cli`](https://github.com/fregante/chrome-webstore-upload-cli); its [key guide](https://github.com/fregante/chrome-webstore-upload-keys) covers the client and refresh token |
| `RELEASE_SIGNING_KEY` | Signs every release, so `absh update` will install it |

Versions are derived from the tag, because neither store accepts a semver
prerelease such as `1.0.0-alpha.1`: both take only 1–4 integers. So the
prerelease is folded into a fourth number — `alpha.N` becomes `1.0.0.N`,
`beta.N` `1.0.0.(100+N)` and `rc.N` `1.0.0.(200+N)` — and N must be 1 to 99.
See `tools/release_version.py`.

### Signing the helper

The release workflow signs every release itself. It writes a `SHA256SUMS`
beside the archives and signs it with the key in the `RELEASE_SIGNING_KEY`
secret, as `SHA256SUMS.sig` and as `SHA256SUMS.sshsig` (the same key, made by
the runner's `ssh-keygen -Y sign`). `absh update` installs nothing without a
valid signature from a key the installed copy pins.

Once, before the first signed release:

1. Make a key: `openssl rand -base64 32`.
2. Add it as a repository secret named `RELEASE_SIGNING_KEY` (Settings →
   Secrets and variables → Actions → New repository secret).
3. Run the **Pin release-signing key** workflow from the Actions tab. It
   opens a pull request adding the key's public half to
   `absh/release_keys.py`; review and merge it. (If Actions may not open
   pull requests in this repository, the run pushes the branch and links to
   where to open it.)

The jobs that read the key, and the store-publishing jobs, run in the `release`
environment. That means the key and the AMO/CWS credentials can be kept there
(Settings → Environments → release) rather than as repository secrets, with a
deployment rule allowing only `v*` tags and `main` (the pin workflow and dry
runs run from `main`). A required reviewer is optional; it asks for an approval
for each of those jobs in a release run.

A tag build stops before building anything if the secret is missing or its key
is not pinned, because a helper released without a trusted key can never
update itself.

What the signature proves: that a release came out of this repository's
release workflow, so an asset swapped in afterwards, or a build from anywhere
else, is refused. What it does not: a key held as an Actions secret can be
read by anyone who can run workflows here or controls the maintainer's
account. That was a deliberate trade for a release process with no manual
steps. The stronger arrangement keeps a key off GitHub —
`python3 tools/sign_release.py keygen`, then `sign vX` after CI publishes — and
it can be pinned beside the CI key. Rotation is described in
`absh/release_keys.py`.

## Which Audiobookshelf

`extension/abs-versions.json` names the supported range: the oldest and the
newest release. On every push, CI runs the real-server suite — a real
Audiobookshelf built from source, driven in Chromium and Firefox — against
both ends. Breaks happen at the ends, not in the middle: at the oldest when
this starts relying on something newer, at the newest when upstream changes
something.

- **The oldest** moves only by decision, with the reason in its commit. It is
  v2.26.0 because that release added API keys. The extension builds it in, and
  Settings names it when a server is older.
- **The newest** moves by itself. `.github/workflows/upstream.yml` checks daily
  for a newer release and runs the full suite against it. If it passes, it
  becomes the newest supported and CI tests it from then on; each of those
  commits records the run it passed. If it fails, it opens an issue labelled
  `upstream` with the failing run and the changelog lines that touch what this
  depends on, and the range stays where it was.

`tests/fixtures/abs/contract.json` lists exactly what this uses: the API, and
the parts of Audiobookshelf's pages the cover strips and book-page buttons rely
on. `TestContract` in `tests/python/test_absh.py` asserts the API shapes against
recorded fixtures on every push; the real-server suite covers the pages. If an
upgrade does break something, re-record the fixtures from the new server and
fix the code until they pass — don't loosen the assertions.

## Licence

MIT.
