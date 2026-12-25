"""Audiobookshelf REST client.

Standard library only, deliberately: this module is imported by the native
messaging host, which may be running on the Python it was installed with
while its own environment (absh/runtime.py) is still being built. A missing
`requests` there is a bug report that reads "the extension does nothing and
says nothing".

The endpoints and fields used here are pinned in tests/fixtures/abs/contract.json
and asserted by the contract tests, so an upstream change fails a build rather
than silently emptying the book list.
"""
import base64
import io
import ipaddress
import json
import mimetypes
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

DEFAULT_TIMEOUT = 60
DOWNLOAD_TIMEOUT = 900  # a whole audiobook over a slow LAN


class AbsError(RuntimeError):
    """Anything the server refused, with enough context to act on."""

    def __init__(self, message, status=None, path=None, detail=None, reason=None):
        super().__init__(message)
        self.status = status
        self.path = path
        # A fixed word for a failure with no status, for the action log,
        # which never takes the message: it can hold the server's address.
        self.reason = reason
        # The body the server sent with a refusal, as it sent it: some
        # statuses mean more than one thing, and only the body says which.
        self.detail = detail


def _disposition_value(value):
    """A name or filename made safe to quote in Content-Disposition.

    A `"` would end the quoted string early and a CR or LF would start a new
    header line inside the part. Browsers percent-encode exactly these three
    (the HTML spec's multipart/form-data encoding algorithm), so a server
    sees the same thing it would from a browser upload.
    """
    return (str(value).replace("\r", "%0D").replace("\n", "%0A")
            .replace('"', "%22"))


class _MultipartBody:
    """A multipart/form-data body, read on demand.

    An audiobook is hundreds of megabytes. Reading each file whole and then
    joining the parts held about twice that in memory at once; this reads
    each file a block at a time as urllib sends it. `length` is known up
    front, so the request carries an exact Content-Length rather than chunked
    encoding, which not every server or proxy in front of one accepts.

    It can be read only once: a redirect or retry that sent it again would
    send an empty or partial body under the same Content-Length, so whatever
    sends it must build a fresh one for each attempt.
    """

    def __init__(self, segments):
        # Each segment is bytes, or a (path, size) to read when it is reached.
        self._segments = segments
        self.length = sum(len(s) if isinstance(s, bytes) else s[1] for s in segments)
        self._i = 0
        self._f = None          # the open file, or BytesIO, being read now
        self._left = 0          # bytes still owed by the current segment

    def _advance(self):
        self.close()
        seg = self._segments[self._i]
        if isinstance(seg, bytes):
            self._f, self._left = io.BytesIO(seg), len(seg)
        else:
            self._f, self._left = open(seg[0], "rb"), seg[1]

    def read(self, size=-1):
        out = []
        want = None if size is None or size < 0 else size
        while self._i < len(self._segments) and want != 0:
            if self._f is None:
                self._advance()
            n = self._left if want is None else min(want, self._left)
            block = self._f.read(n) if n else b""
            if len(block) < n:
                # Content-Length is already promised; sending fewer bytes would
                # leave the server waiting and then reject a truncated book.
                raise AbsError(f"{self._segments[self._i][0]} changed size "
                               "while it was being uploaded", reason="file changed")
            out.append(block)
            self._left -= n
            if want is not None:
                want -= n
            if not self._left:
                self.close()
                self._i += 1
        return b"".join(out)

    def close(self):
        if self._f is not None:
            self._f.close()
            self._f = None


def _encode_multipart(fields, files):
    """Build a multipart/form-data body. Returns (body, content_type), where
    body is a file-like _MultipartBody with a `length`.

    urllib has no multipart support and this is the one place we need it, so a
    small encoder beats a dependency in a module the browser has to be able to
    import: push works before the helper's environment exists (docs/
    DEFICIENCIES.md, K3). The standard library's email package can write a
    multipart message, but only one held whole in memory.

    fields: {name: str}
    files:  [(field_name, filename, bytes_or_path)]
    """
    boundary = "----abshelper" + uuid.uuid4().hex
    crlf = b"\r\n"
    out = []
    for name, value in fields.items():
        if value is None:
            continue
        out.append(b"--" + boundary.encode())
        out.append(('Content-Disposition: form-data; name="%s"'
                    % _disposition_value(name)).encode("utf-8"))
        out.append(b"")
        out.append(str(value).encode("utf-8"))
    for field, filename, payload in files:
        if isinstance(payload, (bytes, bytearray)):
            payload = bytes(payload)
        else:
            payload = (Path(payload), os.stat(payload).st_size)
        ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        out.append(b"--" + boundary.encode())
        out.append(('Content-Disposition: form-data; name="%s"; filename="%s"'
                    % (_disposition_value(field), _disposition_value(filename))
                    ).encode("utf-8"))
        out.append(("Content-Type: %s" % ctype).encode())
        out.append(b"")
        out.append(payload)
    out.append(b"--" + boundary.encode() + b"--")
    out.append(b"")

    # The same CRLF-joined layout as one big join, except that a file stays a
    # (path, size) to be read when the body is sent.
    segments, text = [], []
    for item in out:
        if isinstance(item, bytes):
            text.append(item)
        else:
            segments.append(crlf.join(text) + crlf)
            segments.append(item)
            text = [b""]        # the CRLF between the file and what follows
    segments.append(crlf.join(text))
    return _MultipartBody(segments), "multipart/form-data; boundary=" + boundary


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url):
    u = urllib.parse.urlsplit(url)
    scheme = u.scheme.lower()
    try:
        port = u.port or _DEFAULT_PORTS.get(scheme)
    except ValueError:
        return None
    return scheme, (u.hostname or "").lower(), port


def key_in_clear(url):
    """Whether the API key goes to this server unencrypted: plain http to any
    host but this computer (127.0.0.0/8, ::1, localhost names per RFC 6761).

    Allowed - a server on the home network is often reached over plain http -
    but anyone on that network can read the key, so doctor says so. The
    extension draws the same line (extension/src/lib.js keyInClear)."""
    u = urllib.parse.urlsplit(str(url or "").strip())
    if u.scheme.lower() != "http" or not u.hostname:
        return False
    host = u.hostname.lower()
    if host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


def _keeps_key(old_url, new_url):
    """Whether a redirect from old_url to new_url may carry the API key.

    Only to the same origin - scheme, host and port - as a browser does with
    its own credentials. One exception: http to https on the same host. The
    key has already gone to that host in the clear, and from then on it is
    encrypted; dropping it there would turn a server that upgrades to https
    into a "check the API key" error. The port may change with it (80 to
    443, or 13378 to whatever port serves https there): it is the same host
    either way. Never the other way: https to http would put a key that was
    private on the wire."""
    old, new = _origin(old_url), _origin(new_url)
    if not old or not new or new[0] not in _DEFAULT_PORTS:
        return False
    if old == new:
        return True
    return old[0] == "http" and new[0] == "https" and old[1] == new[1]


class _KeySafeRedirect(urllib.request.HTTPRedirectHandler):
    """Follows redirects, carrying the key only where _keeps_key allows.

    The key is sent as an unredirected header, which urllib leaves off the
    request it builds for a redirect; this puts it back when the new place is
    the same server. Left to urllib, every header goes to wherever Location
    points, another server included."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        auth = req.unredirected_hdrs.get("Authorization")
        if new is not None and auth and _keeps_key(req.full_url, new.full_url):
            new.add_unredirected_header("Authorization", auth)
        return new


_open = urllib.request.build_opener(_KeySafeRedirect).open


def _seg(value):
    """`value` as one segment of a URL's path. quote() keeps "/" by default,
    so an id from a library page such as "../../me" added segments of its
    own to a request that carries the key; nothing is kept here, as
    encodeURIComponent keeps nothing."""
    return urllib.parse.quote(str(value), safe="")


class Client:
    """A thin Audiobookshelf client.

    Auth is an API key from Settings -> API Keys, sent only in the
    Authorization header - downloads included. Audiobookshelf would also take
    it as ?token= in a URL, and this used to build such URLs; nothing used
    them, and a key in a URL ends up in server logs and proxies, so it never
    goes in one. store/PRIVACY.md says so, and a test holds the code to it.
    """

    def __init__(self, url, api_key, timeout=DEFAULT_TIMEOUT, opener=None):
        self.base = str(url or "").rstrip("/")
        self.api_key = api_key or ""
        self.timeout = timeout
        # Injectable so tests can drive this without a server.
        self._opener = opener or _open
        if not self.base:
            raise AbsError("Audiobookshelf URL is not set")
        scheme = urllib.parse.urlparse(self.base).scheme.lower()
        if scheme not in ("http", "https"):
            raise AbsError(f"server URL must be http or https, got {scheme or 'nothing'!r}")

    # ------------------------------------------------------------- transport
    def _request(self, path, data=None, content_type=None, method=None, timeout=None,
                 length=None):
        url = self.base + path
        req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"))
        # Unredirected, so a redirect elsewhere does not take it along; see
        # _KeySafeRedirect for the redirects that do.
        req.add_unredirected_header("Authorization", "Bearer " + self.api_key)
        req.add_header("Accept", "application/json")
        if content_type:
            req.add_header("Content-Type", content_type)
        if length is not None:
            # Without it urllib falls back to chunked encoding for a body it
            # cannot measure, which is a file-like one.
            req.add_header("Content-Length", str(length))
        try:
            return self._opener(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:400]
            except Exception:
                pass
            hint = ""
            if e.code in (401, 403):
                hint = " - check the API key"
            elif e.code == 404:
                hint = " - check the server URL"
            raise AbsError(f"Audiobookshelf {path} responded {e.code}{hint}. {detail}".strip(),
                           status=e.code, path=path, detail=detail)
        except urllib.error.URLError as e:
            raise AbsError(f"cannot reach Audiobookshelf at {self.base}: {e.reason}", path=path,
                           reason="unreachable")

    def _json(self, path, **kw):
        with self._request(path, **kw) as r:
            body = r.read().decode("utf-8")
        if not body.strip():
            return {}
        try:
            return json.loads(body)
        except ValueError:
            raise AbsError(f"Audiobookshelf {path} did not return JSON "
                           f"(is the URL the server root?)", path=path)

    # ------------------------------------------------------------------ API
    def ping(self):
        """Confirm the URL and key work, and report the server version."""
        try:
            me = self._json("/api/me")
        except AbsError:
            raise
        return {"ok": True, "user": me.get("username") or me.get("id") or "?"}

    def libraries(self):
        d = self._json("/api/libraries")
        libs = d if isinstance(d, list) else d.get("libraries", [])
        return [{"id": l.get("id"), "name": l.get("name"),
                 "mediaType": l.get("mediaType")}
                for l in libs if l.get("mediaType") == "book"]

    def library_folders(self, library_id):
        """Folders a library watches - upload needs one to put the book in."""
        d = self._json(f"/api/libraries/{_seg(library_id)}")
        lib = d.get("library", d)
        return [{"id": f.get("id"), "fullPath": f.get("fullPath")}
                for f in (lib.get("folders") or [])]

    def items(self, library_id):
        """Every book in a library, flattened to what this tool needs."""
        path = (f"/api/libraries/{_seg(library_id)}"
                f"/items?limit=0&minified=1")
        d = self._json(path)
        return [normalize_item(it) for it in (d.get("results") or [])]

    # What each kind of Audiobookshelf page lists, asked the way that page
    # asks. A series page filters its library; the filter value is base64 of
    # the id, as the app's own $encode makes it. An author page asks for the
    # author with their books, which also finds them in whichever library.
    GROUPS = ("series", "authors", "collection", "playlist")

    def group_ids(self, kind, group_id, library_id=None):
        """The library item ids a series, author, collection or playlist page
        shows, in its order. Podcast episodes in a playlist are left out."""
        if kind == "authors":
            d = self._json(f"/api/authors/{_seg(group_id)}?include=items")
            return [it.get("id") for it in (d.get("libraryItems") or []) if it.get("id")]
        if kind == "series":
            enc = base64.b64encode(str(group_id).encode("utf-8")).decode("ascii")
            d = self._json(f"/api/libraries/{_seg(library_id)}/items?limit=0&minified=1"
                           f"&filter={kind}.{_seg(enc)}")
            return [it.get("id") for it in (d.get("results") or []) if it.get("id")]
        if kind == "collection":
            d = self._json(f"/api/collections/{_seg(group_id)}")
            return [b.get("id") for b in (d.get("books") or []) if b.get("id")]
        if kind == "playlist":
            d = self._json(f"/api/playlists/{_seg(group_id)}")
            return [i.get("libraryItemId") for i in (d.get("items") or [])
                    if i.get("libraryItemId") and not i.get("episodeId")]
        raise AbsError(f"unknown kind of group: {kind}")

    def open_download(self, item_id, timeout=DOWNLOAD_TIMEOUT):
        """Open the download stream for an item. Caller closes it."""
        return self._request(f"/api/items/{_seg(item_id)}/download",
                             timeout=timeout)

    def item(self, item_id):
        """One library item in full: every audio file with its inode, size
        and modification time, and the metadata Audiobookshelf would embed."""
        return self._json(f"/api/items/{_seg(item_id)}?expanded=1")

    def open_file(self, item_id, ino, timeout=DOWNLOAD_TIMEOUT):
        """Open the download stream for one file of an item, by its inode."""
        return self._request(f"/api/items/{_seg(item_id)}/file/{_seg(ino)}/download",
                             timeout=timeout)

    def embed_metadata(self, item_id):
        """Start Audiobookshelf's own Embed Metadata on a book: it writes the
        book's details, cover and chapters into its files in the library.
        Admins only. It runs as a task; see embedding()."""
        with self._request(f"/api/tools/item/{_seg(item_id)}/embed-metadata",
                           data=b"", method="POST"):
            pass

    def embedding(self, item_id):
        """Whether an embed for this book is still queued or running."""
        d = self._json("/api/tasks?include=queue")
        running = any(t.get("action") == "embed-metadata" and not t.get("isFinished")
                      and (t.get("data") or {}).get("libraryItemId") == item_id
                      for t in d.get("tasks") or [])
        queued = any(q.get("libraryItemId") == item_id
                     for q in (d.get("queuedTaskData") or {}).get("embedMetadata") or [])
        return running or queued

    def file_tags(self, item_id, ino):
        """The tags one of a book's audio files holds on the server's disk now,
        {name: value} with the names lower-cased, or None when the server
        could not read the file. Audiobookshelf runs ffprobe on it, by the
        audio entry's inode (admins only, as embedding is): what the files
        hold after an embed, without downloading them."""
        d = self._json(f"/api/items/{_seg(item_id)}/ffprobe/{_seg(ino)}")
        fmt = d.get("format") if isinstance(d, dict) else None
        if not isinstance(fmt, dict):
            return None             # the probe failed: {"error": ...}
        tags = fmt.get("tags") or {}
        if not isinstance(tags, dict):
            return None
        return {str(k).lower(): str(v) for k, v in tags.items()}

    def upload(self, library_id, folder_id, title, author, files, series=None,
               timeout=DOWNLOAD_TIMEOUT):
        """Create a new library item from local files.

        `files` is [(filename, path_or_bytes)]. Audiobookshelf places the book
        under <folder>/<author>/<title>, so title and author decide where it
        lands as well as what it is called.
        """
        if not files:
            raise AbsError("nothing to upload")
        fields = {"library": library_id, "folder": folder_id,
                  "title": title, "author": author or ""}
        if series:
            fields["series"] = series
        payload = [("file%d" % i, name, src) for i, (name, src) in enumerate(files)]
        body, ctype = _encode_multipart(fields, payload)
        try:
            with self._request("/api/upload", data=body, content_type=ctype,
                               method="POST", timeout=timeout,
                               length=body.length) as r:
                raw = r.read().decode("utf-8", "replace")
        finally:
            body.close()
        try:
            return json.loads(raw) if raw.strip() else {"ok": True}
        except ValueError:
            return {"ok": True, "raw": raw[:200]}


def normalize_item(it):
    """Flatten an Audiobookshelf library item into this tool's shape.

    Handles both the minified form (metadata.authorName) and the full form
    (metadata.authors[]), because which one you get depends on the query.
    """
    media = it.get("media") or {}
    meta = media.get("metadata") or {}
    authors = meta.get("authorName")
    if not authors and isinstance(meta.get("authors"), list):
        authors = ", ".join(a.get("name") for a in meta["authors"] if a.get("name"))
    series = meta.get("seriesName")
    if not series and isinstance(meta.get("series"), list):
        series = ", ".join(s.get("name") if isinstance(s, dict) else str(s)
                           for s in meta["series"] if s)
    narrators = meta.get("narratorName")
    if not narrators and isinstance(meta.get("narrators"), list):
        narrators = ", ".join(str(n) for n in meta["narrators"] if n)
    tracks = media.get("numTracks")
    if not tracks and isinstance(media.get("audioFiles"), list):
        tracks = len(media["audioFiles"])
    return {
        "id": it.get("id"),
        "title": meta.get("title") or it.get("relPath") or "(untitled)",
        "author": authors or "",
        "series": series or "",
        "narrator": narrators or "",
        # What tells two versions of one book apart, beyond the narrator.
        "subtitle": meta.get("subtitle") or "",
        # Halves round up, as Math.round does; round() would take 2.5 to 2.
        "duration": int(float(media.get("duration") or 0) + 0.5),
        "publishedYear": str(meta.get("publishedYear") or ""),
        "relPath": it.get("relPath") or "",
        "numTracks": tracks or 0,
        "size": it.get("size") or media.get("size") or 0,
        # Moves when the book's details or files change on the server; the
        # index keeps the value it had when the book was copied.
        "updatedAt": it.get("updatedAt") or 0,
    }
