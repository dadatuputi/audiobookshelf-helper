# Privacy Policy — Audiobookshelf Helper

Last updated: 2026-12-25

## The short version

This add-on collects nothing, sends nothing to us, and has no servers. There is
no analytics, no telemetry, no crash reporting, no advertising, and nothing
about you or your library goes to anyone but your own server. The add-on
itself talks only to your server and to the helper on your computer; the
helper also downloads its own updates from GitHub and its own libraries from
PyPI, as described below.

## What it stores, and where

Everything is kept in the browser's own extension storage, on your machine:

| Stored | Why |
|---|---|
| Your Audiobookshelf server URL | To know which server to talk to |
| Your Audiobookshelf API key | To authenticate to *your* server |
| The path your player mounts at | To know where to copy books |
| Folder name, folder template, rename and source preferences | Your settings |
| The last library you picked | So the picker opens where you left it |

None of it leaves your computer. It is removed when you uninstall the add-on.

## What it talks to

Two things, both yours:

1. **Your Audiobookshelf server**, at the address you enter. The add-on reads
   your libraries and book list, and downloads books you select. The only
   thing it ever writes to the server is a book you explicitly ask it to
   upload from your player.
2. **A native helper program on your own computer**, installed by you, which
   copies files onto your USB player. It receives your server address, your
   API key and which books you selected, downloads them from your server
   itself, and reports back what it copied, what is already on the device, and
   what it deleted or uploaded when you ask it to.

The add-on has no ability to reach any server you have not configured: it
ships with no host permissions at all and asks for access to exactly one
origin — yours — which you grant explicitly.

## What the helper contacts besides your server

The helper reaches two public services on its own. Neither request carries
your API key, your server's address, your settings, or anything about your
library or your player. They are ordinary HTTPS requests, so, like any
request, they show the service your IP address.

1. **GitHub's release feed** (`api.github.com`), to see whether a newer
   helper has been released. The add-on asks the helper to check at most
   once a day, when its popup or settings page is open (an hour later if a
   check fails), and whenever you press *Check for updates*. Each check is a
   couple of requests for the public list of this project's releases, and
   for the signature files of a newer one. The request says only which
   version of the helper is asking (its `User-Agent`, `absh/<version>`).
   When you press *Update helper*, the helper downloads the release and its
   signature from `github.com`, which hands the download to GitHub's file
   servers, checks the signature, and installs it.
2. **The Python Package Index** (`pypi.org` and `files.pythonhosted.org`),
   to download the libraries the helper runs with (for checking release
   signatures and for the system keychain) into a Python environment of its
   own. Every package and version is fixed, with its checksum, in a file that
   is part of the signed release, and nothing else is installed. This
   happens when you install the helper, when an update needs different
   libraries, and in the background the first time the helper starts
   without a usable environment: after an update from an older release, or
   after the Python it was built with is removed or changes version. While
   that keeps failing it is tried again at most every six hours. The
   requests are pip's, with pip's standard `User-Agent`, which names the
   versions of pip and Python and the operating system.

Each environment build is recorded, without any paths, in the helper's log
(`absh.log`, beside its config file).

## Your API key

Your API key is stored in extension storage and sent only to your own server,
only as an `Authorization: Bearer` header - for API requests and downloads
alike. It is never put in a URL, so it does not
end up in your server's access log or any proxy's. The helper receives it over
the browser's local connection to it and keeps it in memory only. Treat it as
you would any credential: if your server is exposed to the internet, prefer a
scoped key.

## Permissions, and why each is needed

| Permission | Why |
|---|---|
| `storage` | To keep the settings listed above |
| `nativeMessaging` | To talk to the local helper, which is the only component able to write to a USB device |
| `scripting` | To add the "Sync to device" button to your Audiobookshelf pages, registered only for your server |
| Host access to your server | To read your library and download the books you pick |

Host access is **not** requested in the manifest. It is requested at runtime,
for your server's origin only, when you press *Grant access*.

## Data deletion

Uninstalling the add-on removes everything it stored. The helper can be removed
with `python3 install.py --uninstall`. Books already copied to your player are
files on your player; delete them there, or from the add-on's *Both* shelf.

## Contact

Issues and questions: https://github.com/dadatuputi/audiobookshelf-helper/issues
