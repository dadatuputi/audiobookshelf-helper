/* The player as a folder Chrome can write to - without the helper.
 *
 * Chromium only. build.py copies this into the Chrome bundle and nowhere
 * else: Firefox has no showDirectoryPicker and Mozilla does not intend to
 * ship one, so there the helper stays the only way to reach the device.
 *
 * It is a second implementation of what absh does - pull, push, remove, scan
 * and the three-way match - against a FileSystemDirectoryHandle instead of a
 * path. Two copies of a rule drift, so this one is held to the Python one by
 * tests/fixtures/parity/*.json, which tools/parity_vectors.py generates by
 * running absh itself. Each function below names the Python it mirrors;
 * change both, regenerate, and both test suites have to agree again.
 *
 * Where it runs: the background service worker, which reads the handle the
 * options page stored in this extension's IndexedDB. Measured in Chromium
 * 141: the worker can list, read and write through such a handle, but cannot
 * show a picker or answer a permission prompt. Chrome keeps the grant only
 * while one of the extension's own tabs is open - it withdraws it within a
 * second or two of the last one closing; neither the toolbar popup nor an
 * offscreen document counts - unless the user chose "Allow on every visit",
 * which survives tabs closing and restarts. So access has to be restored
 * from the options page, with a click, and the UI says so.
 *
 * Same classic-script-with-a-CommonJS-tail shape as lib.js, so it loads in
 * the module service worker, in the options page, and in node for tests. */
(function (root) {
  "use strict";

  /* ------------------------------------------------------------- naming
   * absh/naming.py. */

  const AUDIO_EXT = new Set([".m4b", ".m4a", ".mp3", ".flac", ".wav", ".ogg", ".opus"]);
  const RESERVED = /[<>:"/\\|?*\x00-\x1f]/g;

  /* Python's str.strip() and \s cover a different set from String.trim():
   * they include \x1c-\x1f and \x85, and not the BOM. A title read from a
   * tag keeps a BOM in Python, so it has to here too. */
  const PY_WS = "\\t\\n\\x0b\\x0c\\r\\x1c-\\x1f \\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000";
  const PY_WS_RUN = new RegExp(`[${PY_WS}]+`, "g");
  const PY_WS_EDGES = new RegExp(`^[${PY_WS}]+|[${PY_WS}]+$`, "g");

  function pyStrip(s, chars) {
    s = String(s);
    if (chars === undefined) return s.replace(PY_WS_EDGES, "");
    let a = 0;
    let b = s.length;
    while (a < b && chars.includes(s[a])) a++;
    while (b > a && chars.includes(s[b - 1])) b--;
    return s.slice(a, b);
  }

  /** naming.size: how long a name is where the limit is set, in UTF-8
   *  bytes. A lone surrogate counts 3, as Python's surrogatepass does. */
  function size(s) {
    let n = 0;
    for (const c of String(s)) {
      const u = c.codePointAt(0);
      n += u < 0x80 ? 1 : u < 0x800 ? 2 : u < 0x10000 ? 3 : 4;
    }
    return n;
  }

  const MARK = /^\p{M}$/u;
  const LETTER = /^[\p{L}\p{N}]$/u;

  /** naming.letters: accented Latin folded to ASCII, other scripts kept with
   *  their marks, punctuation and symbols outside ASCII dropped. \p{L} is the
   *  browser's Unicode version, newer than the helper's Python may know (13.0
   *  in 3.9): a letter added since is kept here and dropped there. See
   *  naming.letters for why that is left so. */
  function letters(s) {
    let out = "";
    let marks = false;
    for (const c of String(s).normalize("NFKD")) {
      if (c < "\x80") {
        out += c;
        marks = false;
      } else if (MARK.test(c)) {
        if (marks) out += c;
      } else if (LETTER.test(c)) {
        out += c;
        marks = true;
      } else {
        marks = false;
      }
    }
    return out.normalize("NFC");
  }

  /** naming._head: the longest start within `n` bytes, not ending between a
   *  letter and a mark of it. Works in code points, as Python's str does. */
  function head(s, n) {
    const cs = Array.from(s);
    let end = 0;
    let used = 0;
    for (const c of cs) {
      used += size(c);
      if (used > n) break;
      end++;
    }
    while (end > 0 && end < cs.length && MARK.test(cs[end])) end--;
    return cs.slice(0, end).join("");
  }

  /* naming._DEVICE: names Windows keeps for devices, with any extension. */
  const DEVICE = /^(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]) *(?=\.|$)/i;

  function clean(s) {
    s = letters(s || "").replace(RESERVED, "");
    s = pyStrip(s.replace(PY_WS_RUN, " "));
    // Windows drops dots and spaces from the end of a name.
    let end = s.length;
    while (end > 0 && ". ".includes(s[end - 1])) end--;
    s = s.slice(0, end);
    const m = s.match(DEVICE);
    if (m) s = s.slice(0, m[1].length) + "_" + s.slice(m[1].length);
    return s || "Untitled";
  }

  /* naming.MAX_NAME: Rockbox opens nothing whose full path passes 260 bytes of
   * UTF-8, Windows Explorer nothing past 260 characters. Counted in bytes. */
  const MAX_NAME = 80;

  /* naming._TAG: "(Full Cast)" at the end of a name is often all that tells
   * two editions apart. */
  const TAG = / \([^()]{1,18}\)$/;

  /** naming.fit: cut to at most `n` bytes, at a " - " or a space near the
   *  end, never leaving a "(" open, and keeping a short closing tag. */
  function fit(s, n = MAX_NAME) {
    if (size(s) <= n) return s;
    const half = Math.floor(n / 2);
    const tag = s.match(TAG);
    if (tag && size(tag[0]) <= Math.floor(n / 4)) {
      return fit(s.slice(0, tag.index), n - size(tag[0])) + tag[0];
    }
    let cut = head(s, n);
    for (const sep of [" - ", " "]) {
      const at = cut.lastIndexOf(sep);
      if (at >= 0 && size(cut.slice(0, at)) >= half) {
        cut = cut.slice(0, at);
        break;
      }
    }
    const count = (c) => cut.split(c).length - 1;
    if (count("(") > count(")") && size(cut.slice(0, cut.lastIndexOf("("))) >= half) {
      cut = cut.slice(0, cut.lastIndexOf("("));
    }
    let end = cut.length;
    while (end > 0 && " -,.".includes(cut[end - 1])) end--;
    return cut.slice(0, end) || head(s, n);
  }

  /* pathlib, POSIX flavour: the name is the last part once empty and "."
   * parts are gone; the suffix needs a dot that is neither first nor last. */
  function pathName(p) {
    const parts = String(p).split("/").filter((x) => x !== "" && x !== ".");
    return parts.length ? parts[parts.length - 1] : "";
  }
  function suffix(p) {
    const name = pathName(p);
    const i = name.lastIndexOf(".");
    return i > 0 && i < name.length - 1 ? name.slice(i) : "";
  }
  function stem(p) {
    const name = pathName(p);
    const i = name.lastIndexOf(".");
    return i > 0 && i < name.length - 1 ? name.slice(0, i) : name;
  }

  function outExt(path, renameM4b = true) {
    const e = suffix(path).toLowerCase();
    return renameM4b && e === ".m4b" ? ".m4a" : e;
  }

  function sourceExt(name) {
    const e = suffix(name).toLowerCase();
    return e === ".m4a" ? ".m4b" : e;
  }

  /** The books folder as a list of parts. Never empty, never escapes. */
  function safeSubdir(s) {
    const parts = [];
    for (const raw of String(s == null ? "" : s).split(/[\\/]+/)) {
      if (!raw || raw === "." || raw === "..") continue;
      const p = clean(raw);
      if (p && p !== "Untitled") parts.push(p);
    }
    return parts.length ? parts : ["AUDIOBOOKS"];
  }

  /** naming.legacy_subdir: the books folder as names were made before they
   *  kept letters outside ASCII. Only for finding a folder made then. */
  function legacySubdir(s) {
    const parts = [];
    for (const raw of String(s == null ? "" : s).split(/[\\/]+/)) {
      if (!raw || raw === "." || raw === "..") continue;
      const p = pyStrip(String(raw).normalize("NFKD").replace(/[^\x00-\x7f]/g, "")
        .replace(RESERVED, "").replace(PY_WS_RUN, " "));
      if (p && p !== "Untitled") parts.push(p);
    }
    return parts.length ? parts : ["AUDIOBOOKS"];
  }

  function targetName(book, template) {
    const render = (author) => {
      let name = template || "{author} - {title}";
      // In order, like str.replace in a loop: a placeholder that arrives inside
      // a value is itself replaced by the next pass.
      for (const key of ["author", "title", "series", "narrator"]) {
        const v = key === "author" ? author : book[key];
        name = name.split(`{${key}}`).join(v ? String(v) : "");
      }
      // Cleaned again: stripping the separator can leave a trailing dot or
      // a device name.
      return clean(pyStrip(clean(name), " -"));
    };
    const author = book.author ? String(book.author) : "";
    let name = render(author);
    // naming.target_name: a name too long keeps the first author.
    if (size(name) > MAX_NAME && author.includes(",")) name = render(author.split(",")[0]);
    return fit(name);
  }

  /** naming.free_name: `name`, unless another book already holds it - two
   *  editions of one book share a title. `taken` is a Map of name to the item
   *  holding it, or null for something this tool did not put there. */
  function freeName(name, item, taken) {
    const me = item.id === undefined ? null : item.id;
    const held = new Map([...taken].map(([k, v]) => [k.toLowerCase(), v]));
    const owner = held.has(name.toLowerCase()) ? held.get(name.toLowerCase()) : me;
    if (owner === me || owner === null) return name;
    let narrator = item.narrator ? clean(item.narrator) : "";
    if (narrator === "Untitled") narrator = "";        // nothing survived clean()
    // The name is cut to leave room for what tells it apart, so that stays.
    const withTail = (tail) => fit(name, MAX_NAME - size(tail)) + tail;
    const tries = [];
    if (narrator && !name.toLowerCase().includes(narrator.toLowerCase())) {
      tries.push(withTail(` (${fit(narrator, 30)})`));
    }
    for (let n = 2; n < 1000; n++) tries.push(withTail(` (${n})`));
    for (const t of tries.map(clean)) {
      const k = t.toLowerCase();
      if (!held.has(k) || held.get(k) === me) return t;
    }
    throw new Error(`no free name for '${name}' on the device`);
  }

  function fold(s) {
    s = letters(s || "").toLowerCase();
    s = pyStrip(s);
    s = s.replace(new RegExp(`,[${PY_WS}]*(the|a|an)[${PY_WS}]*$`), "");
    // Anything letters() kept beyond ASCII is a letter, a digit or a mark.
    s = s.replace(/[^a-z0-9 \u0080-\u{10ffff}]+/gu, " ");
    s = pyStrip(s.replace(PY_WS_RUN, " "));
    s = s.replace(/^(the|a|an) /, "");
    return s.replace(new RegExp(`[${PY_WS}]+(the|a|an)$`), "");
  }

  /** naming.norm_key: null when nothing of the title is left to match on. */
  function normKey(title, author) {
    const t = fold(title);
    return t ? [t, fold(author).replace(/ /g, "")] : null;
  }

  /** absh/abs_api.py normalize_item. */
  function normalizeItem(it) {
    const media = it.media || {};
    const meta = media.metadata || {};
    let authors = meta.authorName;
    if (!authors && Array.isArray(meta.authors)) {
      authors = meta.authors.filter((a) => a && a.name).map((a) => a.name).join(", ");
    }
    let series = meta.seriesName;
    if (!series && Array.isArray(meta.series)) {
      series = meta.series.filter((s) => s)
        .map((s) => (typeof s === "object" ? s.name : String(s))).join(", ");
    }
    let narrators = meta.narratorName;
    if (!narrators && Array.isArray(meta.narrators)) {
      narrators = meta.narrators.filter((n) => n).map((n) => String(n)).join(", ");
    }
    let tracks = media.numTracks;
    if (!tracks && Array.isArray(media.audioFiles)) tracks = media.audioFiles.length;
    return {
      id: it.id === undefined ? null : it.id,
      title: meta.title || it.relPath || "(untitled)",
      author: authors || "",
      series: series || "",
      narrator: narrators || "",
      subtitle: meta.subtitle || "",
      duration: Math.round(Number(media.duration) || 0),
      publishedYear: meta.publishedYear ? String(meta.publishedYear) : "",
      relPath: it.relPath || "",
      numTracks: tracks || 0,
      size: it.size || media.size || 0,
      updatedAt: it.updatedAt || 0,
    };
  }

  /* Python compares str by code point; JavaScript's < compares UTF-16 code
   * units, which disagree once a name has a character above U+FFFF. */
  function cmpCodePoints(a, b) {
    const x = Array.from(a);
    const y = Array.from(b);
    for (let i = 0; i < Math.min(x.length, y.length); i++) {
      if (x[i] !== y[i]) return x[i].codePointAt(0) < y[i].codePointAt(0) ? -1 : 1;
    }
    return x.length - y.length;
  }

  /** sorted() over pathlib paths: part by part, so "Disc 1/01" comes before
   *  "Disc 1.m4a", where a plain string sort puts it after. */
  function cmpParts(a, b) {
    for (let i = 0; i < Math.min(a.length, b.length); i++) {
      const c = cmpCodePoints(a[i], b[i]);
      if (c) return c;
    }
    return a.length - b.length;
  }

  /* ------------------------------------------------------------- tags
   * absh/tags.py, whose built-in readers are the only ones it has.
   *
   * The helper reads MP4 atoms and ID3v2 frames and nothing else, and that
   * is what this matches - title, artist and album, which is all the
   * matching uses. A book in another format (FLAC, Ogg, Opus) is identified
   * by its folder or file name instead, here and in the helper alike.
   * Falling back to names alone was the other option, and it would offer a
   * hand-copied book the server already has for upload - the one mistake the
   * tag match exists to prevent. */

  const EMPTY_TAGS = () => ({ title: "", author: "", album: "" });

  const UTF8 = () => new TextDecoder("utf-8", { ignoreBOM: true });

  function latin1(bytes) {
    // Not TextDecoder("latin1"): the web maps that label to windows-1252,
    // which turns 0x80-0x9f into curly quotes and the like.
    let s = "";
    for (let i = 0; i < bytes.length; i += 8192) {
      s += String.fromCharCode.apply(null, bytes.subarray(i, i + 8192));
    }
    return s;
  }

  function* mp4Atoms(d, start, end) {
    const view = new DataView(d.buffer, d.byteOffset, d.byteLength);
    let i = start;
    while (i + 8 <= end) {
      let size = view.getUint32(i);
      const name = latin1(d.subarray(i + 4, i + 8));
      let body;
      if (size === 1) {
        if (i + 16 > end) return;
        size = Number(view.getBigUint64(i + 8));
        body = i + 16;
      } else if (size === 0) {
        size = end - i;
        body = i + 8;
      } else {
        body = i + 8;
      }
      if (size < 8 || i + size > end) return;
      yield [name, body, i + size];
      i += size;
    }
  }

  function mp4Find(d, path, start, end) {
    for (const [name, b, stop] of mp4Atoms(d, start, end)) {
      if (name !== path[0]) continue;
      if (path.length === 1) return [b, stop];
      // meta carries 4 bytes of version and flags before its children.
      return mp4Find(d, path.slice(1), name === "meta" ? b + 4 : b, stop);
    }
    return null;
  }

  function mp4Text(d, start, end) {
    for (const [name, b, stop] of mp4Atoms(d, start, end)) {
      if (name === "data" && stop - b > 8) {
        return pyStrip(UTF8().decode(d.subarray(b + 8, stop)));
      }
    }
    return "";
  }

  const MP4_KEYS = { "\xa9nam": "title", "\xa9ART": "author", aART: "albumartist",
                     "\xa9alb": "album", "\xa9wrt": "composer" };

  /* A book can be hundreds of megabytes and its moov atom is often at the
   * end, so this walks the top level reading only headers, then reads moov
   * alone - the same atoms, the same bounds. absh/tags.py does the same. */
  async function readMp4(file) {
    const size = file.size;
    let i = 0;
    let moov = null;
    while (i + 8 <= size) {
      const h = new Uint8Array(await file.slice(i, Math.min(i + 16, size)).arrayBuffer());
      const view = new DataView(h.buffer);
      let n = view.getUint32(0);
      const name = latin1(h.subarray(4, 8));
      let b;
      if (n === 1) {
        if (i + 16 > size) break;
        n = Number(view.getBigUint64(8));
        b = i + 16;
      } else if (n === 0) {
        n = size - i;
        b = i + 8;
      } else {
        b = i + 8;
      }
      if (n < 8 || i + n > size) break;
      if (name === "moov") { moov = [b, i + n]; break; }
      i += n;
    }
    const out = EMPTY_TAGS();
    if (!moov) return out;
    const d = new Uint8Array(await file.slice(moov[0], moov[1]).arrayBuffer());
    const found = mp4Find(d, ["udta", "meta", "ilst"], 0, d.length);
    if (!found) return out;
    const raw = {};
    for (const [name, b, stop] of mp4Atoms(d, found[0], found[1])) {
      const key = MP4_KEYS[name];
      if (key) raw[key] = mp4Text(d, b, stop);
    }
    out.title = raw.title || "";
    out.author = raw.albumartist || raw.author || raw.composer || "";
    out.album = raw.album || "";
    return out;
  }

  const syncsafe = (b, i) => (b[i] << 21) | (b[i + 1] << 14) | (b[i + 2] << 7) | b[i + 3];

  function id3Text(p) {
    if (!p.length) return "";
    const enc = p[0];
    let body = p.subarray(1);
    let s;
    if (enc === 0) {
      s = latin1(body);
    } else if (enc === 1) {
      // Python's "utf-16": a BOM picks the order and is dropped; without
      // one it is little-endian on every machine this runs on.
      let order = "utf-16le";
      if (body.length >= 2 && body[0] === 0xfe && body[1] === 0xff) { order = "utf-16be"; body = body.subarray(2); }
      else if (body.length >= 2 && body[0] === 0xff && body[1] === 0xfe) body = body.subarray(2);
      s = new TextDecoder(order, { ignoreBOM: true }).decode(body);
    } else if (enc === 2) {
      s = new TextDecoder("utf-16be", { ignoreBOM: true }).decode(body);
    } else {
      s = UTF8().decode(body);
    }
    return pyStrip(s.replace(/\x00/g, " "));
  }

  const ID3_KEYS = { TIT2: "title", TPE1: "author", TALB: "album", TPE2: "albumartist" };

  async function readId3(file) {
    const out = EMPTY_TAGS();
    const head = new Uint8Array(await file.slice(0, 10).arrayBuffer());
    if (head.length < 10 || latin1(head.subarray(0, 3)) !== "ID3") return out;
    const major = head[3];
    const end = Math.min(10 + syncsafe(head, 6), file.size);
    const d = new Uint8Array(await file.slice(0, end).arrayBuffer());
    const view = new DataView(d.buffer);
    const raw = {};
    let i = 10;
    while (i + 10 <= end) {
      const fid = d.subarray(i, i + 4);
      if (fid.every((x) => x === 0)) break;
      // v2.4 frame sizes are syncsafe; v2.3 are plain big-endian.
      const fsize = major >= 4 ? syncsafe(d, i + 4) : view.getUint32(i + 4);
      i += 10;
      if (fsize <= 0 || i + fsize > end) break;
      const key = ID3_KEYS[latin1(fid)];
      if (key) raw[key] = id3Text(d.subarray(i, i + fsize));
      i += fsize;
    }
    out.title = raw.title || "";
    out.author = raw.albumartist || raw.author || "";
    out.album = raw.album || "";
    return out;
  }

  /** tags.read: best effort for one file, never throws. */
  async function readTags(file, name) {
    try {
      const ext = suffix(name).toLowerCase();
      if ([".m4a", ".m4b", ".mp4", ".m4p"].includes(ext)) return await readMp4(file);
      if (ext === ".mp3") return await readId3(file);
    } catch { /* a bad file is blank, not an error */ }
    return EMPTY_TAGS();
  }

  /** tags.read_book. `files` is [{name, file}] - file a Blob, or null if
   *  it could not be opened. */
  async function readBook(files) {
    if (!files.length) return EMPTY_TAGS();
    const first = files[0].file ? await readTags(files[0].file, files[0].name) : EMPTY_TAGS();
    const out = { ...first };
    if (files.length > 1 && first.album) out.title = first.album;
    else if (!out.title) out.title = first.album || stem(files[0].name);
    return out;
  }

  /* --------------------------------------------------------- downloads
   * What the server says a book's files are, and the name it gives a
   * download. A book is copied file by file, from
   * /api/items/<id>/file/<ino>/download, as the helper copies it; each file
   * streams to the player as it arrives, so no book is ever held whole in
   * memory. */

  /** email.utils.unquote, which reads a parameter's value. */
  function unquoteParam(s) {
    if (s.length > 1) {
      if (s.startsWith('"') && s.endsWith('"')) {
        return s.slice(1, -1).replaceAll("\\\\", "\\").replaceAll('\\"', '"');
      }
      if (s.startsWith("<") && s.endsWith(">")) return s.slice(1, -1);
    }
    return s;
  }

  /** urllib.parse.unquote(s, encoding="latin-1"): each %XX one character. */
  const percentLatin1 = (s) => s.replace(/%([0-9A-Fa-f]{2})/g, (_, h) => String.fromCharCode(parseInt(h, 16)));

  /** email.utils.collapse_rfc2231_value for the charsets RFC 5987 names:
   *  UTF-8 and ISO-8859-1, and US-ASCII for a value that names none. Bad
   *  bytes are U+FFFD, as Python's errors="replace" makes them. A charset
   *  Python does not know leaves the bytes as Latin-1 characters; one the
   *  browser does not know is taken the same way. */
  function collapseValue(charset, text) {
    const bytes = Uint8Array.from(text, (ch) => ch.charCodeAt(0) & 0xff);
    const cs = (charset === null ? "us-ascii" : charset).toLowerCase().replace(/_/g, "-");
    if (["iso-8859-1", "latin-1", "latin1", "l1"].includes(cs)) return latin1(bytes);
    if (["us-ascii", "ascii"].includes(cs)) {
      return String.fromCharCode(...bytes).replace(/[\x80-\xff]/g, "\ufffd");
    }
    try {
      return new TextDecoder(cs).decode(bytes);
    } catch {
      return text;
    }
  }

  /** sync._download_name: the file name a Content-Disposition header gives,
   *  or null. The helper reads it with Python's email parser; this takes
   *  the same steps (email.message._parseparam, email.utils.decode_params),
   *  for what RFC 6266 allows. So a "filename*=UTF-8''..." value (RFC 5987,
   *  percent-encoded) wins over a plain "filename", as RFC 6266 4.3 says:
   *  Audiobookshelf, through Express, puts a plain ASCII fallback first, with
   *  "?" for whatever ASCII lacks. The browser has no parser for this header
   *  of its own to call. */
  function downloadName(header) {
    const value = String(header || "");
    // Split at each ";" outside a quoted string.
    const parts = [];
    let cur = "";
    let quoted = false;
    for (let i = 0; i < value.length; i++) {
      const ch = value[i];
      if (ch === '"' && value[i - 1] !== "\\") quoted = !quoted;
      if (ch === ";" && !quoted) {
        parts.push(cur);
        cur = "";
      } else {
        cur += ch;
      }
    }
    parts.push(cur);
    const plain = [];
    const split = new Map();      // RFC 2231 name -> [[number, value, encoded]]
    parts.forEach((p, n) => {
      const i = p.indexOf("=");
      const key = i < 0 ? p.trim() : p.slice(0, i).trim().toLowerCase();
      const val = unquoteParam(i < 0 ? "" : p.slice(i + 1).trim());
      // The first part, the type, is never decoded - but Python reads a
      // name=value there as a parameter like any other.
      const m = n > 0 && /^(\w+)\*(?:(\d+)\*?)?$/.exec(key);
      if (m) {
        if (!split.has(m[1])) split.set(m[1], []);
        split.get(m[1]).push([m[2] === undefined ? null : Number(m[2]), val, key.endsWith("*")]);
      } else {
        plain.push([key, val]);
      }
    });
    const names = plain.filter(([k]) => k === "filename").map(([, v]) => v);
    const segs = split.get("filename");
    if (segs) {
      const zero = segs.some(([n]) => n === 0);
      const ordered = (zero ? segs.filter(([n]) => n !== null) : segs.map(([n, v, e]) => [n || 0, v, e]))
        .map((s, i) => [s, i]).sort((a, b) => a[0][0] - b[0][0] || a[1] - b[1]).map(([s]) => s);
      const extended = ordered.some(([, , e]) => e);
      const joined = ordered.map(([, v, e]) => (e ? percentLatin1(v) : v)).join("");
      if (extended) {
        const t = joined.split("'");
        return t.length <= 2 ? collapseValue(null, joined)
          : collapseValue(t[0], t.slice(2).join("'"));
      }
      names.push(joined);
    }
    return names.length && names[0] ? names[0] : null;
  }

  /** embed._library_file_for: the library file each audio entry is
   *  downloaded as, or null. Audiobookshelf serves a file by looking its
   *  inode up among the item's library files, and an audio entry's own
   *  record can be out of date after the file was replaced or renamed on
   *  disk. So each is matched by path, then inode, then relative path, then
   *  file name; what is left is paired in order among the library files
   *  that are audio, when as many are left on each side. */
  function libraryFileFor(afs, lfs) {
    const meta = (x) => (isPlainObject(x.metadata) ? x.metadata : {});
    const isAudio = (lf) => (lf.fileType ? lf.fileType === "audio"
      : AUDIO_EXT.has(suffix(meta(lf).filename || "").toLowerCase()));
    const keys = [(x) => meta(x).path || null,
                  (x) => (x.ino !== undefined && x.ino !== null ? String(x.ino) : null),
                  (x) => meta(x).relPath || null,
                  (x) => meta(x).filename || null];
    const got = afs.map(() => null);
    let free = lfs.filter((lf) => isPlainObject(lf) && lf.ino !== undefined && lf.ino !== null);
    for (const key of keys) {
      afs.forEach((af, i) => {
        if (got[i] !== null || key(af) === null) return;
        const hit = free.find((lf) => key(lf) === key(af));
        if (hit !== undefined) {
          got[i] = hit;
          free = free.filter((lf) => lf !== hit);
        }
      });
    }
    const left = got.map((g, i) => (g === null ? i : -1)).filter((i) => i >= 0);
    free = free.filter(isAudio);
    if (left.length && left.length === free.length) {
      const byName = (x) => meta(x).relPath || meta(x).filename || "";
      const l = [...left].sort((a, b) => cmpCodePoints(byName(afs[a]), byName(afs[b])));
      const f = [...free].sort((a, b) => cmpCodePoints(byName(a), byName(b)));
      l.forEach((i, k) => { got[i] = f[k]; });
    }
    return got;
  }

  /** embed.audio_files: the book's audio files, in the order the helper
   *  copies them, with what identifies each on the server. */
  function audioFiles(full) {
    const media = isPlainObject(full) && isPlainObject(full.media) ? full.media : {};
    const afs = (Array.isArray(media.audioFiles) ? media.audioFiles : []).filter((af) =>
      isPlainObject(af) && !af.exclude && af.ino !== undefined && af.ino !== null
      && isPlainObject(af.metadata) && af.metadata.filename);
    const lfs = libraryFileFor(afs, Array.isArray(full.libraryFiles) ? full.libraryFiles : []);
    const int = (v) => Math.trunc(Number(v || 0)) || 0;
    const out = afs.map((af, i) => {
      const lf = lfs[i];
      // Name, size and time from the library file where there is one: that
      // is the file the download serves, and the audio entry's can be stale.
      const m = { ...af.metadata };
      for (const [k, v] of Object.entries(lf && isPlainObject(lf.metadata) ? lf.metadata : {})) {
        if (v) m[k] = v;
      }
      return {
        ino: String((lf || af).ino),
        listed: lf !== null,           // among the files the server serves
        index: af.index === undefined ? null : af.index,
        filename: m.filename,
        relPath: m.relPath || m.filename,
        size: int(m.size),
        mtimeMs: int(m.mtimeMs),
      };
    });
    return out.sort((a, b) => cmpCodePoints(a.relPath, b.relPath));
  }

  /* --------------------------------------------------- the device folder */

  /** A failure the UI acts on, not just shows: `code` picks the remedy. */
  function coded(code, message) {
    const e = new Error(message);
    e.code = code;
    return e;
  }

  const isNotFound = (e) => e && (e.name === "NotFoundError" || e.name === "TypeMismatchError");

  async function dirAt(base, parts, create = false) {
    let d = base;
    for (const p of parts) {
      try {
        d = await d.getDirectoryHandle(p, { create });
      } catch (e) {
        if (isNotFound(e)) return null;
        throw e;
      }
    }
    return d;
  }

  /** What `name` is inside `dir`: a handle and its kind, or null. */
  async function child(dir, name) {
    if (!dir) return null;
    try {
      return await dir.getFileHandle(name);
    } catch (e) {
      if (e && e.name === "TypeError") return null;          // not a valid name here
      if (!isNotFound(e)) throw e;
    }
    try {
      return await dir.getDirectoryHandle(name);
    } catch (e) {
      if (isNotFound(e) || (e && e.name === "TypeError")) return null;
      throw e;
    }
  }

  async function sortedChildren(dir) {
    const out = [];
    for await (const [name, h] of dir.entries()) out.push([name, h]);
    return out.sort((a, b) => cmpCodePoints(a[0], b[0]));
  }

  /** device._dir_stats: every file under a folder, at any depth. */
  /* Anything hidden inside a book folder - a name, or a folder on its way,
     starting with a dot - is not a track of it: macOS writes an AppleDouble
     "._01.mp3" beside each file it copies to a FAT card, and a stopped copy
     leaves its ".absh-part-" folder. Both end in an audio suffix, and sorting
     first they were read for the book's tags and uploaded on push. The
     helper's device._dir_stats skips the same. */
  async function dirStats(dir, prefix) {
    const all = [];
    const walk = async (d, parts) => {
      for (const [name, h] of await sortedChildren(d)) {
        if (name.startsWith(".")) continue;
        if (h.kind === "directory") await walk(h, parts.concat(name));
        else all.push({ parts: parts.concat(name), handle: h, size: (await h.getFile()).size });
      }
    };
    await walk(dir, prefix);
    all.sort((a, b) => cmpParts(a.parts, b.parts));
    let total = 0;
    for (const f of all) total += f.size;
    const files = all.filter((f) => AUDIO_EXT.has(suffix(f.parts[f.parts.length - 1]).toLowerCase()));
    return { total, count: all.length, files };
  }

  async function writeBlob(fileHandle, data) {
    const w = await fileHandle.createWritable();
    try {
      await w.write(data);
      await w.close();
    } catch (e) {
      await w.abort().catch(() => {});
      throw e;
    }
  }

  /** Create `name` and fill it, or leave no trace of it.
   *
   * Asking for a file handle with create:true makes an empty file at once,
   * before a byte is written. If the write then failed - a download cut
   * off, a full player - that empty file would be taken for the finished one
   * next time, since a part that exists is skipped, and the book would stay
   * one track short for good. The helper writes under a hidden name and
   * renames it (sync._write_whole) for the same reason. */
  async function createWhole(dir, name, fill) {
    const fh = await dir.getFileHandle(name, { create: true });
    try {
      await fill(fh);
    } catch (e) {
      await dir.removeEntry(name).catch(() => {});
      throw e;
    }
  }

  /* -------------------------------------------------------------- index
   * absh/index.py: <device>/.absh/index.json, written the same way, so a
   * player synced from here and from the helper keeps one record. */

  const INDEX_DIR = ".absh";
  const INDEX_NAME = "index.json";

  const isPlainObject = (o) => o !== null && typeof o === "object" && !Array.isArray(o);

  async function loadIndex(dev) {
    const fresh = { version: 1, entries: {} };
    try {
      const d = await dirAt(dev, [INDEX_DIR]);
      const fh = d && (await child(d, INDEX_NAME));
      if (!fh || fh.kind !== "file") return fresh;
      // Strict, and BOM kept: Python's read_text and json.loads refuse what
      // these refuse, and a refused index is an empty one.
      const text = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true })
        .decode(await (await fh.getFile()).arrayBuffer());
      const data = JSON.parse(text);
      if (!isPlainObject(data) || !isPlainObject(data.entries)) return fresh;
      if (!("version" in data)) data.version = 1;
      return data;
    } catch {
      return fresh;
    }
  }

  function sortKeys(v) {
    if (Array.isArray(v)) return v.map(sortKeys);
    if (!isPlainObject(v)) return v;
    const out = {};
    for (const k of Object.keys(v).sort(cmpCodePoints)) out[k] = sortKeys(v[k]);
    return out;
  }

  const utcNow = () => new Date().toISOString().replace(/\.\d+Z$/, "Z");

  /** Never throws: a player that refuses the bookkeeping must not turn a
   *  copy that worked into one reported as failed. createWritable writes to a
   *  scratch file and swaps it in on close, which is the atomic replace the
   *  Python gets from os.replace. */
  async function saveIndex(dev, data) {
    try {
      const d = await dev.getDirectoryHandle(INDEX_DIR, { create: true });
      const fh = await d.getFileHandle(INDEX_NAME, { create: true });
      const body = { version: 1, updatedAt: utcNow(), entries: data.entries || {} };
      const text = JSON.stringify(sortKeys(body), null, 1)
        .replace(/[\u0080-￿]/g, (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"));
      await writeBlob(fh, text);
      return true;
    } catch {
      return false;
    }
  }

  /* index.py _LOCK. A status can run while a copy does, and each changes
   * the index by reading it, changing it and writing it back; between the
   * awaits one would write over the other's change. A lost record makes its
   * book look absent, and it is copied a second time. So each change waits
   * for the one before it. */
  let indexTurn = Promise.resolve();
  function indexChange(fn) {
    const mine = indexTurn.then(fn);
    indexTurn = mine.catch(() => {});
    return mine;
  }

  /** index.py books_folder: the books folder as a record holds it. */
  const booksFolder = (subdir) => safeSubdir(subdir).join("/");
  /** index.py _folder_key: FAT and exFAT take "Audiobooks" for "AUDIOBOOKS".
   *  On a player formatted case-sensitive the two are different folders and
   *  this takes them for one; see the Python for why that is accepted. */
  const folderKey = (subdir) => booksFolder(subdir).normalize("NFC").toLowerCase();
  /** index.py in_folder: whether a record keyed by name alone, as all were
   *  before keys held the folder, is of a book in the books folder `subdir`.
   *  One under a name this folder holds may be of a same-named book in
   *  another folder. One with no folder is from before records held one,
   *  and is this folder's. */
  const inFolder = (r, subdir) => !(isPlainObject(r) && typeof r.subdir === "string")
    || folderKey(r.subdir) === folderKey(subdir);

  /** index.py key: a record of `name` in the books folder `subdir` is kept
   *  under "<folder>/<name>", the name composed, so two folders' books of
   *  one name each keep their own. */
  const indexKey = (subdir, name) => `${booksFolder(subdir)}/${nfc(name)}`;

  /** index.py _split: [folder, name] of a key; folder null for one of the
   *  old shape, the name alone, and "" for one whose folder is no books
   *  folder as booksFolder writes it ("../x", say). */
  function splitKey(k) {
    const i = k.lastIndexOf("/");
    if (i < 0) return [null, k];
    const folder = k.slice(0, i);
    return folder && booksFolder(folder) === folder ? [folder, k.slice(i + 1)] : ["", ""];
  }

  /** index.py _mine: the name of key `k` if its record is of the books
   *  folder `subdir`, else null. */
  function mineOf(k, rec, subdir) {
    const [folder, name] = splitKey(k);
    if (folder === null) return inFolder(rec, subdir) ? name : null;
    return folder && folderKey(folder) === folderKey(subdir) ? name : null;
  }

  /** index.py folder_entries: the records of the books folder `subdir`, by
   *  name, as a Map in the index's order: those keyed with their folder,
   *  then those of the old shape this folder holds under a name none of the
   *  first composes to. */
  function folderEntries(entries, subdir) {
    const fresh = new Map();
    const old = new Map();
    for (const [k, rec] of Object.entries(entries)) {
      const name = mineOf(k, rec, subdir);
      if (name === null) continue;
      const m = splitKey(k)[0] === null ? old : fresh;
      if (!m.has(name)) m.set(name, rec);
    }
    const held = new Set([...fresh.keys()].map(nfc));
    for (const [n, rec] of old) if (!held.has(nfc(n))) fresh.set(n, rec);
    return fresh;
  }

  /** index.py _same: whether key `k` is of the book `name` in the books
   *  folder `subdir`, the folder as the player matches it, the name composed. */
  function sameBook(k, subdir, name) {
    const [folder, n] = splitKey(k);
    return !!folder && folderKey(folder) === folderKey(subdir) && nfc(n) === nfc(name);
  }

  /** index.py _migrate: each record keyed by name alone that holds its
   *  folder goes under that folder's key, unless its book already has a
   *  record so keyed, which is read in its place. One with no folder stays
   *  until a look claims it. */
  function migrateIndex(entries) {
    for (const k of Object.keys(entries)) {
      const rec = entries[k];
      if (splitKey(k)[0] !== null || !isPlainObject(rec) || typeof rec.subdir !== "string") continue;
      delete entries[k];
      if (!Object.keys(entries).some((o) => sameBook(o, rec.subdir, k))) {
        entries[indexKey(rec.subdir, k)] = rec;
      }
    }
  }

  function recordIndex(dev, name, item, files, kind, srcExt, subdir) {
    return indexChange(() => recordIndexNow(dev, name, item, files, kind, srcExt, subdir));
  }

  async function recordIndexNow(dev, name, item, files, kind, srcExt, subdir) {
    const data = await loadIndex(dev);
    // Keyed composed, as names are written: the name may be the player's
    // own, listed decomposed, and the book's record composed.
    name = nfc(name);
    migrateIndex(data.entries);
    // Any other record of this book - keyed with the folder in another case,
    // the name decomposed, or by its name alone with no folder said - is the
    // one written now: it goes.
    for (const k of Object.keys(data.entries)) {
      if (sameBook(k, subdir, name) || (splitKey(k)[0] === null && nfc(k) === name
          && inFolder(data.entries[k], subdir))) delete data.entries[k];
    }
    const key = indexKey(subdir, name);
    data.entries[key] = {
      itemId: item.id === undefined ? null : item.id,
      title: item.title || "", author: item.author || "", series: item.series || "",
      kind, sourceExt: srcExt || "",
      bytes: files.reduce((n, f) => n + (f.size || 0), 0),
      files, itemUpdatedAt: item.updatedAt || 0, syncedAt: utcNow(),
    };
    // No folder given is the default one, where the copy went: safeSubdir
    // says AUDIOBOOKS for nothing, as index.py does.
    data.entries[key].subdir = booksFolder(subdir);
    return saveIndex(dev, data);
  }

  function forgetIndex(dev, names, subdir) {
    return indexChange(() => forgetIndexNow(dev, names, subdir));
  }

  /** index.py forget: only the books folder `subdir`'s records of `names`;
   *  a book of the same name in another folder is still there. */
  async function forgetIndexNow(dev, names, subdir) {
    const data = await loadIndex(dev);
    const dropped = [];
    // The names come as the player lists them, the keys as written.
    const gone = new Set([...names].map(nfc));
    for (const k of Object.keys(data.entries)) {
      const name = mineOf(k, data.entries[k], subdir);
      if (name === null || !gone.has(nfc(name))) continue;
      if (data.entries[k] !== null) dropped.push(k);
      delete data.entries[k];
    }
    if (dropped.length) {
      migrateIndex(data.entries);
      await saveIndex(dev, data);
    }
    return dropped;
  }

  /** naming.nfc: a name as this tool writes and indexes it, composed. macOS
   *  lists names decomposed on a FAT or exFAT card, and Chrome's folder
   *  access may hand them on so; each name read from the player is put in
   *  this form before it is compared with a record's or a new one. */
  const nfc = (name) => String(name).normalize("NFC");

  /** index.py prune: `present` is what the books folder `subdir` holds, so
   *  only that folder's records are judged by it - the index is the whole
   *  player's. A record without a folder is from before records held one,
   *  and is this folder's: it is marked so when found here. `seen` is the
   *  index as the scan found it, and a record that has changed since was
   *  made by a copy the scan could not see. No `subdir` is the default
   *  folder, as everywhere else, not every folder. */
  function pruneIndex(dev, present, seen = null, subdir = null) {
    present = new Set([...present].map(nfc));
    return indexChange(async () => {
      const data = await loadIndex(dev);
      const entries = data.entries;
      const same = (n) => !seen || (Object.prototype.hasOwnProperty.call(seen, n)
        && JSON.stringify(sortKeys(seen[n])) === JSON.stringify(sortKeys(entries[n])));
      // Each key of this folder's, with the name it is of.
      const mine = Object.keys(entries).map((k) => [k, mineOf(k, entries[k], subdir)])
        .filter(([, n]) => n !== null);
      const stale = mine.filter(([k, n]) => !present.has(nfc(n)) && same(k)).map(([k]) => k);
      for (const k of stale) delete entries[k];
      const claimed = mine.filter(([k, n]) => present.has(nfc(n)) && same(k)
        && splitKey(k)[0] === null
        && isPlainObject(entries[k]) && Object.keys(entries[k]).length
        && typeof entries[k].subdir !== "string").map(([k]) => k);
      for (const k of claimed) entries[k].subdir = booksFolder(subdir);
      if (stale.length || claimed.length) {
        migrateIndex(entries);
        await saveIndex(dev, data);
      }
      return stale;
    });
  }

  /* ---------------------------------------------------- scan and diff
   * absh/device.py. Paths are "/"-joined and relative to the device root,
   * which is what the parity fixtures record. */

  /* A folder's records keyed by each name composed: the first of two that
     compose alike wins, as device.scan has it. */
  const byNfc = (recs) => {
    const m = new Map();
    for (const [k, v] of recs) if (!m.has(nfc(k))) m.set(nfc(k), v);
    return m;
  };

  const recOf = (idx, name) => {
    if (!idx.has(nfc(name))) return null;
    const r = idx.get(nfc(name));
    // Python's `if rec:` - an empty record is no record.
    return isPlainObject(r) && Object.keys(r).length ? r : null;
  };

  /* device._item_id and _item_time: the index is the player's own file, so
     only an id that is text and a time that is a finite number are kept. */
  const recItemId = (rec) => (typeof rec.itemId === "string" && rec.itemId ? rec.itemId : null);
  const recItemTime = (rec) => (typeof rec.itemUpdatedAt === "number"
                                && Number.isFinite(rec.itemUpdatedAt) ? rec.itemUpdatedAt : 0);

  /** device.books_subdir: `subdir`, or the folder an earlier version made of
   *  it while that one is there and the one named now is not, so the player
   *  does not look empty and every book get copied again. */
  async function booksSubdir(dev, subdir) {
    const now = safeSubdir(subdir);
    const old = legacySubdir(subdir);
    const same = (a, b) => a.length === b.length && a.every((p, i) => p === b[i]);
    if (same(old, now) || !same(safeSubdir(old.join("/")), old)) return subdir;
    if ((await dirAt(dev, old)) && !(await dirAt(dev, now))) return old.join("/");
    return subdir;
  }

  async function scan(dev, subdir, template, readTagsToo = true) {
    subdir = await booksSubdir(dev, subdir);
    const sub = safeSubdir(subdir);
    const rootDir = await dirAt(dev, sub);
    if (!rootDir) return [];
    const idx = (await loadIndex(dev)).entries;
    const idxNfc = byNfc(folderEntries(idx, subdir));
    const out = [];
    for (const [name, h] of await sortedChildren(rootDir)) {
      if (name.startsWith(".") || name === INDEX_DIR) continue;
      let entry;
      let files;
      if (h.kind === "directory") {
        const st = await dirStats(h, sub.concat(name));
        if (!st.files.length) continue;
        files = st.files;
        entry = { name, kind: "dir", bytes: st.total, files: st.count,
                  paths: files.map((f) => f.parts.join("/")) };
      } else if (AUDIO_EXT.has(suffix(name).toLowerCase())) {
        const size = (await h.getFile()).size;
        files = [{ parts: sub.concat(name), handle: h, size }];
        entry = { name, kind: "file", bytes: size, files: 1, paths: [files[0].parts.join("/")] };
      } else {
        continue;
      }
      Object.defineProperty(entry, "handles", { value: files.map((f) => f.handle) });

      const rec = recOf(idxNfc, name);
      if (rec) {
        Object.assign(entry, {
          itemId: recItemId(rec),
          title: rec.title || stem(name), author: rec.author || "",
          series: rec.series || "", source: "index", itemUpdatedAt: recItemTime(rec),
          tagged: Array.isArray(rec.files) && rec.files.length > 0
            && rec.files.filter(isPlainObject).every((f) => !!f.tags) });
      } else if (readTagsToo) {
        const book = [];
        for (const f of files) {
          let blob = null;
          try { blob = await f.handle.getFile(); } catch { /* blank, like a bad file */ }
          book.push({ name: f.parts[f.parts.length - 1], file: blob });
        }
        const t = await readBook(book);
        // For a folder, the per-file title is usually a chapter; the album is
        // the book, and failing that the folder is a better guess than "Part 1".
        const title = entry.kind === "dir" ? (t.album || name) : t.title;
        Object.assign(entry, {
          itemId: null, title: title || stem(name), author: t.author || "", series: "",
          source: t.title || t.author ? "tags" : "name" });
      } else {
        Object.assign(entry, { itemId: null, title: stem(name), author: "", series: "",
                               source: "name" });
      }
      out.push(entry);
    }
    // Anything the index still claims for this folder but the folder no
    // longer has was deleted outside this tool. Only this folder's records:
    // the index is the whole player's. Only records as they were when this
    // looked: a copy running beside it may have added one since.
    await pruneIndex(dev, new Set(out.map((e) => nfc(e.name))), idx, subdir);
    return out;
  }

  /** absh/device.py stale: changed on the server since it was copied. */
  function stale(entry, item) {
    if (entry.source !== "index") return false;
    const then = entry.itemUpdatedAt || 0;
    const now = item.updatedAt || 0;
    return !!(then && now && now > then);
  }

  function diff(serverItems, entries, template) {
    const byId = new Map();
    const byName = new Map();
    const byKey = new Map();
    for (const i of serverItems) if (i.id) byId.set(i.id, i);
    for (const i of serverItems) {
      const n = nfc(targetName(i, template));
      if (!byName.has(n)) byName.set(n, i);
      const key = normKey(i.title, i.author);
      const k = JSON.stringify(key);
      if (key && !byKey.has(k)) byKey.set(k, i);
    }
    const both = [];
    const deviceOnly = [];
    const matched = new Set();
    for (const e of entries) {
      let item = null;
      let how = null;
      if (e.itemId && byId.has(e.itemId)) { item = byId.get(e.itemId); how = "id"; }
      if (!item) {
        const s = nfc(e.kind === "file" ? stem(e.name) : e.name);
        if (byName.has(s)) { item = byName.get(s); how = "name"; }
      }
      if (!item && (e.title || e.author)) {
        const key = normKey(e.title, e.author);
        const k = JSON.stringify(key);
        if (key && byKey.has(k)) { item = byKey.get(k); how = "tags"; }
      }
      if (item) {
        matched.add(item.id);
        const b = { ...e, item, itemId: item.id, matchedBy: how,
                    stale: stale(e, item) };
        Object.defineProperty(b, "handles", { value: e.handles });
        both.push(b);
      } else {
        deviceOnly.push(e);
      }
    }
    return { both, serverOnly: serverItems.filter((i) => !matched.has(i.id)), deviceOnly };
  }

  /** host._serialisable: what the popup and the page are sent. */
  function serialisable(st) {
    const pick = (o, keys) => Object.fromEntries(keys.map((k) => [k, o[k] === undefined ? null : o[k]]));
    const item = (i) => pick(i, ["id", "title", "author", "series", "narrator", "subtitle",
                                 "duration", "publishedYear", "size", "numTracks"]);
    const entry = (e) => pick(e, ["name", "kind", "bytes", "files", "title", "author",
                                  "series", "itemId", "source", "matchedBy", "stale", "tagged"]);
    return {
      both: st.both.map((b) => ({ ...entry(b), item: item(b.item) })),
      serverOnly: st.serverOnly.map(item),
      deviceOnly: st.deviceOnly.map(entry),
      free: st.free || {},
      onDeviceBytes: st.onDeviceBytes || 0,
    };
  }

  /* ------------------------------------------------------- the server
   * absh/abs_api.py over fetch. Chrome makes these requests itself, so it
   * needs the host permission the options page grants for the one server -
   * the helper never did. */

  /** A refusal from the server, with its HTTP status when it sent one. */
  class AbsError extends Error {
    constructor(message, status = null) {
      super(message);
      this.status = status;
    }
  }

  function client(cfg, fetchImpl) {
    const doFetch = fetchImpl || ((...a) => fetch(...a));
    const base = String(cfg.absUrl || "").replace(/\/+$/, "");
    const key = cfg.apiKey || "";
    if (!base) throw new AbsError("Audiobookshelf URL is not set");
    let scheme = "";
    try { scheme = new URL(base).protocol.replace(/:$/, "").toLowerCase(); } catch { /* below */ }
    if (scheme !== "http" && scheme !== "https") {
      throw new AbsError(`server URL must be http or https, got '${scheme || "nothing"}'`);
    }
    const q = encodeURIComponent;

    async function request(path, init = {}) {
      let r;
      try {
        r = await doFetch(base + path, {
          ...init, cache: "no-store",
          headers: { Authorization: "Bearer " + key, Accept: "application/json" },
        });
      } catch (e) {
        throw new AbsError(`cannot reach Audiobookshelf at ${base}: ${(e && e.message) || e}`);
      }
      if (r.status >= 400) {
        let detail = "";
        try { detail = (await r.text()).slice(0, 400); } catch { /* none */ }
        const hint = r.status === 401 || r.status === 403 ? " - check the API key"
          : r.status === 404 ? " - check the server URL" : "";
        throw new AbsError(`Audiobookshelf ${path} responded ${r.status}${hint}. ${detail}`.trim(),
                           r.status);
      }
      return r;
    }

    const body = (r) => r.body || new Blob([]).stream();

    async function json(path) {
      const body = await (await request(path)).text();
      if (!body.trim()) return {};
      try {
        return JSON.parse(body);
      } catch {
        throw new AbsError(`Audiobookshelf ${path} did not return JSON (is the URL the server root?)`);
      }
    }

    return {
      async libraries() {
        const d = await json("/api/libraries");
        const libs = Array.isArray(d) ? d : d.libraries || [];
        return libs.filter((l) => l.mediaType === "book")
          .map((l) => ({ id: l.id, name: l.name, mediaType: l.mediaType }));
      },
      async libraryFolders(id) {
        const d = await json(`/api/libraries/${q(id)}`);
        const lib = d.library !== undefined ? d.library : d;
        return (lib.folders || []).map((f) => ({ id: f.id, fullPath: f.fullPath }));
      },
      async items(id) {
        const d = await json(`/api/libraries/${q(id)}/items?limit=0&minified=1`);
        return (d.results || []).map(normalizeItem);
      },
      /** absh/abs_api.py group_ids: what a series, author, collection or
       *  playlist page lists, asked as that page asks. */
      async groupIds(kind, id, libraryId) {
        if (kind === "authors") {
          const d = await json(`/api/authors/${q(id)}?include=items`);
          return (d.libraryItems || []).map((i) => i.id).filter(Boolean);
        }
        if (kind === "series") {
          const enc = q(btoa(String.fromCharCode(...new TextEncoder().encode(String(id)))));
          const d = await json(`/api/libraries/${q(libraryId)}/items?limit=0&minified=1` +
                               `&filter=series.${enc}`);
          return (d.results || []).map((i) => i.id).filter(Boolean);
        }
        if (kind === "collection") {
          const d = await json(`/api/collections/${q(id)}`);
          return (d.books || []).map((b) => b.id).filter(Boolean);
        }
        if (kind === "playlist") {
          const d = await json(`/api/playlists/${q(id)}`);
          return (d.items || []).filter((i) => i.libraryItemId && !i.episodeId)
            .map((i) => i.libraryItemId);
        }
        throw new AbsError(`unknown kind of group: ${kind}`);
      },
      /** abs_api.item: one library item in full, every audio file with its
       *  inode, size and modification time. */
      async item(id) {
        return json(`/api/items/${q(id)}?expanded=1`);
      },
      /** abs_api.open_file: one file of an item, by its inode, as a stream. */
      async file(id, ino) {
        return body(await request(`/api/items/${q(id)}/file/${q(ino)}/download`));
      },
      /** abs_api.open_download: the whole book, as a stream. */
      async download(id) {
        const r = await request(`/api/items/${q(id)}/download`);
        return { contentType: r.headers.get("Content-Type") || "",
                 disposition: r.headers.get("Content-Disposition") || "",
                 body: body(r) };
      },
      async upload(libraryId, folderId, title, author, files, series) {
        if (!files.length) throw new AbsError("nothing to upload");
        const form = new FormData();
        form.append("library", libraryId);
        form.append("folder", folderId);
        form.append("title", title);
        form.append("author", author || "");
        if (series) form.append("series", series);
        files.forEach(([name, blob], i) => form.append(`file${i}`, blob, name));
        const raw = await (await request("/api/upload", { method: "POST", body: form })).text();
        try { return raw.trim() ? JSON.parse(raw) : { ok: true }; } catch { return { ok: true, raw: raw.slice(0, 200) }; }
      },
    };
  }

  /* --------------------------------------------------------------- sync
   * absh/sync.py. None of these throws for one book: a batch of 200 must
   * not stop because one book is odd. */

  function report() {
    const r = { copied: 0, skipped: 0, updated: 0, written: 0, wrote: {}, failed: {}, noted: {}, uploaded: 0,
                removed: [], freed: 0, errors: [], notes: [], books: 0, interrupted: [] };
    // The book being copied, as absh/sync.py's Report.book: what is said
    // about it is kept by its id too, since two editions can share a title
    // and "<title>: why" cannot say which of them it means.
    Object.defineProperty(r, "book", { value: null, writable: true });
    const byBook = (key, said) => {
      if (r.book != null) r[key][r.book] = r[key][r.book] ? `${r[key][r.book]}; ${said}` : String(said);
    };
    Object.defineProperty(r, "fail", { value: (title, why) => {
      r.errors.push(`${title}: ${why}`);
      byBook("failed", why);
    } });
    // Worth saying, but the book is fine: not an error.
    Object.defineProperty(r, "note", { value: (title, what) => {
      r.notes.push(`${title}: ${what}`);
      byBook("noted", what);
    } });
    return r;
  }

  function explain(e) {
    if (e && e.name === "NotAllowedError") {
      return "Chrome withdrew access to the player's folder part-way through. Open the " +
             "extension's Settings and allow access again";
    }
    if (e && e.name === "QuotaExceededError") return "the player is full";
    return String((e && e.message) || e);
  }

  /** sync._listed: each name in the books folder by its composed form.
   *  Where two names compose alike, the one already composed is kept. */
  async function listed(root) {
    const m = new Map();
    if (root) {
      for (const [name] of await sortedChildren(root)) {
        if (!m.has(nfc(name)) || name === nfc(name)) m.set(nfc(name), name);
      }
    }
    return m;
  }

  /** index.find: a record of folderEntries by the name as given or composed. */
  function findRec(recs, name) {
    if (recs.has(name)) return recs.get(name);
    const k = [...recs.keys()].find((n) => nfc(n) === nfc(name));
    return k === undefined ? null : recs.get(k);
  }

  /** sync._folder_records: the index's records of the books folder `subdir`. */
  const folderRecords = async (dev, subdir) => folderEntries((await loadIndex(dev)).entries, subdir);

  async function alreadyOnDevice(dev, root, item, subdir) {
    const there = await listed(root);
    // A record of another books folder is of a book there, not here.
    for (const [name, rec] of await folderRecords(dev, subdir)) {
      // The key is the player's own, and the name found here is written to
      // and deleted in: one that leads out of the books folder is no place
      // of this book's.
      if (!validName(name)) continue;
      // The player's own name is the one the book is reached by: it may
      // list the name decomposed where the record has it composed. Read
      // from the listing, not asked for: on a Mac getFileHandle opens either
      // form by the other, so it named the book one way there and the
      // other on Linux.
      if (rec && rec.itemId && rec.itemId === item.id && there.has(nfc(name))) {
        return there.get(nfc(name));
      }
    }
    return null;
  }

  /** sync.taken_names: each name in the books folder, and the item holding it. */
  async function takenNames(dev, root, subdir) {
    const taken = new Map();
    if (!root) return taken;
    const there = new Set();
    for (const [name, h] of await sortedChildren(root)) {
      there.add(nfc(name));
      taken.set(nfc(h.kind === "file" ? stem(name) : name), null);
    }
    for (const [name, rec] of await folderRecords(dev, subdir)) {
      if (validName(name) && rec && rec.itemId
          && there.has(nfc(name))) {
        taken.set(nfc(rec.kind === "file" ? stem(name) : name), rec.itemId);
      }
    }
    return taken;
  }

  async function pullBook(c, dev, item, opts, rep, emit) {
    const name = targetName(item, opts.folderTemplate);
    const rename = opts.renameM4b !== false;
    const title = item.title || name;
    const step = (done, total, label) =>
      emit({ event: "progress", id: item.id, title, file: label, done, total });
    const { full, why } = await fullItem(c, item);
    if (full) return pullFiles(c, dev, item, full, opts, rep, step, name, rename);
    return pullWhole(c, dev, item, opts, rep, step, name, rename, why);
  }

  /** sync._full_item: the item with its files, or null when the server (or
   *  a test double) cannot say - then the whole-book download is used, as
   *  the helper uses it. The server's refusal is kept, to say if that
   *  download cannot be used either. */
  async function fullItem(c, item) {
    if (typeof c.item !== "function" || typeof c.file !== "function") return { full: null, why: null };
    let full;
    try {
      full = await c.item(item.id);
    } catch (e) {
      if (e instanceof AbsError) return { full: null, why: e };
      throw e;
    }
    return { full: isPlainObject(full) && audioFiles(full).length ? full : null, why: null };
  }

  /** sync._split_on_server: a book that is one file on the player and in
   *  parts on the server now. A note, not a failure: nothing here can put it
   *  right, so it would turn every copy of all books red. */
  function splitOnServer(rep, title, n) {
    rep.note(title, `the book is now ${n} file(s) on the server but not on the player; `
                    + "remove it from the player and copy it again");
    rep.skipped += 1;
  }

  /** sync._record: the book is there, but without its record the next copy
   *  downloads it again in full, so say so. */
  async function recordBook(rep, title, dev, entry, item, files, kind, srcExt, subdir) {
    if (!(await recordIndex(dev, entry, item, files, kind, srcExt, subdir))) {
      rep.note(title, "copied, but the player's index (.absh/index.json) could not be " +
                      "written, so the next copy will download it again");
    }
  }

  const sameBytes = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);

  const drop = (body) => (body ? body.cancel().catch(() => {}) : null);

  /** One download into file handle `fh`, as it arrives. Nothing shows under
   *  the file's name until it is all in: createWritable fills a hidden copy
   *  beside the file and swaps it in on close, the browser's own form of
   *  sync._write_whole, and an abort leaves the file as it was. Given `old`
   *  (the file there now), it is compared as it goes; `keep(size, same)`
   *  then says whether to swap the new bytes in. Its answer, and the size. */
  async function streamInto(fh, body, old = null, keep = null) {
    let w;
    try {
      w = await fh.createWritable();
    } catch (e) {
      // Not read, so cancelled here: left open, it holds its connection to
      // the server until it is collected.
      await drop(body);
      throw e;
    }
    const reader = body.getReader();
    let size = 0;
    let same = !!old;
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        if (same) {
          const end = size + value.length;
          same = end <= old.size
            && sameBytes(value, new Uint8Array(await old.slice(size, end).arrayBuffer()));
        }
        await w.write(value);
        size += value.length;
      }
      same = same && size === old.size;
      if (keep && !keep(size, same)) {
        await w.abort();
        return { put: false, size };
      }
      await w.close();
      return { put: true, size };
    } catch (e) {
      await w.abort().catch(() => {});
      await reader.cancel().catch(() => {});
      throw e;
    }
  }

  /** A new file, filled from `body`: there whole or not at all. */
  async function streamNew(dir, name, body) {
    let got;
    try {
      await createWhole(dir, name, async (fh) => { got = await streamInto(fh, body); });
    } catch (e) {
      // The file may not have been made at all; a body streamInto has
      // already cancelled is locked, and this does nothing.
      await drop(body);
      throw e;
    }
    return got.size;
  }

  /** sync._put: one file of a book onto the player. Whole when it is not
   *  there; when forced, compared as it arrives and put in place only if
   *  its bytes differ; else left be. */
  async function putStream(dir, name, body, force, rep) {
    const there = await child(dir, name);
    if (there && force) {
      const old = there.kind === "file" ? await there.getFile() : null;
      const got = await streamInto(there, body, old, (_, same) => !same);
      if (got.put) {
        rep.written += got.size;
        rep.copied += 1;
      } else {
        rep.skipped += 1;
      }
    } else if (there) {
      await drop(body);
      rep.skipped += 1;
    } else {
      rep.written += await streamNew(dir, name, body);
      rep.copied += 1;
    }
  }

  /** sync._layout: the name each server file has on the player. `haveNames`
   *  are the names the book's files have there now, in order: kept when
   *  there is one for each, so a book renamed on the player is written
   *  over, not copied a second time. */
  function layout(entry, files, rename, kind, haveNames = []) {
    if (kind === "file") {
      return [haveNames.length ? haveNames[0] : `${entry}${outExt(files[0].filename, rename)}`];
    }
    if (haveNames.length && haveNames.length === files.length) return [...haveNames];
    return files.map((f, i) => {
      const ext = outExt(f.filename, rename);
      return `${String(i + 1).padStart(3, "0")} - ${fit(clean(stem(f.relPath)), MAX_NAME - 6 - size(ext))}${ext}`;
    });
  }

  /** sync._rec_files: a record's files, as far as they can be read. */
  const recFiles = (rec) => (isPlainObject(rec) && Array.isArray(rec.files)
    ? rec.files.filter(isPlainObject) : []);

  /** sync._names_there: the names the server's files have on the player
   *  now, in their order, or none to keep: from the book's record, or else
   *  the files in its folder that carry the very names `expected` (the
   *  layout this would give it now). Not any file there that looks like
   *  one of this tool's: one someone added would be written over with a
   *  part of the book, recorded as this tool's, and later deleted. */
  async function namesThere(root, have, rec, files, expected) {
    if (rec.kind === "file") return [have];
    const folder = root ? await dirAt(root, [have]) : null;
    if (!folder) return [];
    const recs = recFiles(rec).filter((r) => validName(r.name));
    // Each recorded name as the player lists it, matched by its composed
    // form: the record may have it composed where the player lists it
    // decomposed. Read from the listing, not opened by name: on a Mac
    // getFileHandle opens either form by the other, so the record would
    // keep one form there and the other on Linux.
    // One listed in another case only is the recorded one on a case-blind
    // disk (oneFolded). Two recorded names that land on one file are not
    // the book's parts.
    const there = await listed(folder);
    const names = recs.map((r) => there.get(nfc(r.name)) || oneFolded([...there.values()], r.name));
    let all = recs.length > 0 && new Set(names.map((n) => n && foldName(n))).size === names.length;
    for (const n of names) {
      const h = all && n ? await child(folder, n) : null;
      all = all && !!h && h.kind === "file";
    }
    if (all) return inServerOrder(recs.map((r, i) => ({ ...r, name: names[i] })), files);
    const want = new Map(expected.map((n, i) => [foldName(n), i]));
    const found = new Map();
    for (const [n, h] of await sortedChildren(folder)) {
      const i = want.get(foldName(n));
      if (h.kind === "file" && i !== undefined && !found.has(i)) found.set(i, n);
    }
    return [...found.keys()].sort((a, b) => a - b).map((i) => found.get(i));
  }

  /** sync._in_server_order: the recorded names lined up with the server's
   *  files, or none. A record written file by file names each file's inode,
   *  so each name goes back to its own file whatever the server's order. A
   *  record without (from a whole-book download) lists the parts sorted by
   *  name; it lines up only when the server lists them in that order too. */
  function inServerOrder(recs, files) {
    const names = recs.map((r) => r.name);
    if (names.length === 1 && files.length === 1) return names;
    const inos = recs.map((r) => r.ino);
    if (inos.every((i) => typeof i === "string" && i) && new Set(inos).size === inos.length) {
      const byIno = new Map(inos.map((i, k) => [i, names[k]]));
      const out = files.map((f) => byIno.get(f.ino));
      return out.every(Boolean) ? out : [];
    }
    const paths = files.map((f) => f.relPath);
    const sorted = [...paths].sort(cmpCodePoints);
    if (!recs.some((r) => "ino" in r) && paths.every((p, i) => p === sorted[i])) return names;
    return [];
  }

  /** sync._record_differs: whether the index has to be written again
   *  although no file changed - its files' names or tags, or the book's
   *  own details, differ from what is recorded. A record left with the old
   *  time would keep the book marked as changed on the server for good. */
  function recordDiffers(rec, item, outFiles) {
    if (!rec || !Object.keys(rec).length) return true;
    const was = rec.files || [];
    if (!Array.isArray(was) || !was.every(isPlainObject)) return true;
    const list = (xs, k) => JSON.stringify(xs.map((x) => (x[k] === undefined ? null : x[k])));
    return list(was, "name") !== list(outFiles, "name")
      || was.some((x) => !("ino" in x))
      || list(was, "tags") !== list(outFiles, "tags")
      || (rec.itemUpdatedAt || 0) !== (item.updatedAt || 0)
      || ["title", "author", "series"].some((k) => (rec[k] || "") !== (item[k] || ""));
  }

  /** sync._pull_files: the book file by file, each compared with what the
   *  index says is on the player - the server's inode, size and time for
   *  it. A file the server has not changed is not downloaded at all. One
   *  that did change, or a forced copy, streams over the player's copy.
   *
   *  Tags are the one part of the helper's copy left out: Audiobookshelf
   *  writes them only when the helper asks it to, which Chrome's folder
   *  mode never does. A file kept from the server's same file keeps the
   *  fingerprint of the tags its record says were embedded in it, since its
   *  bytes are those; any other file records none. */
  async function pullFiles(c, dev, item, full, opts, rep, step, name, rename) {
    const title = item.title || name;
    const force = !!opts.force;
    const files = audioFiles(full);
    const sub = safeSubdir(opts.subdir);
    const root = await dirAt(dev, sub);

    const have = await alreadyOnDevice(dev, root, item, opts.subdir);
    const got = have ? findRec(await folderRecords(dev, opts.subdir), have) : null;
    const rec = isPlainObject(got) ? got : null;
    let kind = files.length === 1 ? "file" : "dir";
    // A one-file book in a folder of its own: how Audiobookshelf's download
    // hands over a book whose folder holds more than its audio, so older
    // copies made it that way. It stays so.
    if (have && rec && rec.kind === "dir" && kind === "file") kind = "dir";
    if (have && rec && rec.kind !== kind) {
      splitOnServer(rep, title, files.length);
      return null;
    }

    let entry;
    if (have) {
      entry = have;
    } else {
      try {
        entry = freeName(name, item, await takenNames(dev, root, opts.subdir));
      } catch (e) {
        rep.fail(title, explain(e));
        return null;
      }
    }
    let names = layout(entry, files, rename, kind);
    if (have) {
      names = layout(entry, files, rename, kind,
                     await namesThere(root, have, rec || { kind }, files, names));
    }
    if (kind === "file") entry = names[0];
    const where = kind === "file" ? sub : sub.concat(entry);

    // By the name composed: the player may list a file decomposed that its
    // record has composed.
    const old = new Map(recFiles(rec).map((r) => [typeof r.name === "string" ? nfc(r.name) : r.name, r]));
    // A recorded name the player lists only in another case is the file it
    // opens on a case-blind disk (oneFolded), and is taken for it here too.
    // Not while a file of the recorded name is listed beside it, as a disk
    // that tells case apart can hold: that one is the recorded file.
    const listedHere = await listed(await dirAt(dev, where).catch(() => null));
    const oldRecord = (name) => {
      let r = old.get(nfc(name));
      if (r === undefined) {
        const k = oneFolded([...old.keys()], name);
        r = k !== null && !listedHere.has(k) ? old.get(k) : undefined;
      }
      return r;
    };
    const outFiles = [];
    let srcExt = "";
    let changed = false;
    let asking = null;
    try {
      for (let n = 1; n <= files.length; n++) {
        const f = files[n - 1];
        const dst = names[n - 1];
        srcExt = srcExt || suffix(f.filename).toLowerCase();
        const r = oldRecord(dst);
        const sameSrc = !!r && r.ino === f.ino && r.srcSize === f.size && r.srcMtime === f.mtimeMs;
        const folder = await dirAt(dev, where);
        const there = folder ? await child(folder, dst) : null;
        const here = !!there && there.kind === "file";
        const size = here ? (await there.getFile()).size : null;
        const intact = here && r !== undefined && size === r.size;
        // A book copied before per-file records were kept: the same size as
        // the server's file means it is the server's file.
        const legacy = here && r !== undefined && !("ino" in r) && size === f.size;
        const record = { name: dst, ino: f.ino, srcSize: f.size, srcMtime: f.mtimeMs,
                         tags: sameSrc && r.tags !== undefined ? r.tags : null };

        if (!force && ((sameSrc && intact) || legacy)) {
          record.size = size;
          outFiles.push(record);
          continue;
        }

        asking = f;
        step(n - 1, files.length, dst);
        // Gone since the last file: stop, rather than fail the book.
        if (!(await present(dev))) throw new DeviceGone();
        const target = await dirAt(dev, where, true);
        const body = await c.file(item.id, f.ino);
        if (here) {
          // Compared as it arrives, and put in place only if it differs: a
          // forced copy of a book that is already right writes nothing.
          const got = await streamInto(there, body, await there.getFile(), (_, same) => !same);
          record.size = got.size;
          rep.written += got.put ? got.size : 0;
          rep.updated += 1;
        } else {
          record.size = await streamNew(target, dst, body);
          rep.written += record.size;
          rep.copied += 1;
        }
        changed = true;
        outFiles.push(record);
      }
    } catch (e) {
      if (e instanceof DeviceGone) throw e;
      if (e instanceof AbsError) {
        let why = `download failed - ${e.message}`;
        if (e.status === 404 && asking && asking.listed) {
          // The inode asked for came from the server's own list of the
          // book's files, so what it lists is not on its disk.
          why += "; Audiobookshelf lists a file for this book that it cannot find - " +
                 "open the book there and choose Re-Scan";
        }
        rep.fail(title, why);
        return null;
      }
      if (!(await present(dev))) throw new DeviceGone();
      rep.fail(title, `copy failed - ${explain(e)}`);
      return null;
    }

    step(files.length, files.length, entry);
    if (kind === "dir" && rec) await dropLeftovers(await dirAt(dev, where), rec, new Set(names));
    if (changed || recordDiffers(rec, item, outFiles)) {
      await recordBook(rep, title, dev, entry, item, outFiles, kind, srcExt, opts.subdir);
    }
    if (changed || !have) rep.books += 1;
    else rep.skipped += 1;
    return entry;
  }

  /** sync.pull_book without the item's files: the whole-book download, as
   *  the helper falls back to it. A book of one file streams to the player
   *  as _download_one writes it. A zip is the one thing the helper opens
   *  that this does not: it means a book of many files that the server
   *  lists none of, and that is said instead. */
  async function pullWhole(c, dev, item, opts, rep, step, name, rename, why) {
    const sub = safeSubdir(opts.subdir);
    const title = item.title || name;
    const have = await alreadyOnDevice(dev, await dirAt(dev, sub), item, opts.subdir);
    const was = have ? (findRec(await folderRecords(dev, opts.subdir), have) || {}) : null;
    // Changed on the server since it was copied: fetched again and compared,
    // and only what differs is written, as a forced copy does. Skipping it
    // would leave "Update on player" doing nothing, for good.
    const changed = !!have && stale({ source: "index", itemUpdatedAt: was.itemUpdatedAt }, item);
    const force = !!opts.force || changed;
    if (have && !force) {
      rep.skipped += 1;
      step(1, 1, have);
      return have;
    }
    let haveNames = [];
    if (have) {
      // Into the place it already has, so it is not made twice, under the
      // names its files have there now.
      name = was.kind === "file" ? stem(have) : have;
      haveNames = was.kind === "file" ? [have] : zipNames(was);
    } else {
      try {
        name = freeName(name, item, await takenNames(dev, await dirAt(dev, sub), opts.subdir));
      } catch (e) {
        rep.fail(title, explain(e));
        return null;
      }
    }
    let got;
    try {
      step(0, 1, "downloading");
      const r = await c.download(item.id);
      const srcname = downloadName(r.disposition) || "";
      if (r.contentType.toLowerCase().includes("zip") || srcname.toLowerCase().endsWith(".zip")) {
        await drop(r.body);
        rep.fail(title, why ? `download failed - ${why.message}`
          : "Audiobookshelf lists no audio files for this book");
        return null;
      }
      got = await downloadOne(dev, r, srcname, sub, name, rename, rep, step, force, have,
                              was && was.kind, haveNames, title);
    } catch (e) {
      if (e instanceof DeviceGone) throw e;
      // Written whole or not at all (createWritable), so all a vanished
      // player costs is this book's place in the run.
      if (!(await present(dev))) throw new DeviceGone();
      rep.fail(title, `download failed - ${explain(e)}`);
      return null;
    }
    if (!got) return null;
    if (got.kind === "dir" && was && was.kind === "dir") {
      await dropLeftovers(got.written.length ? got.written[0][0] : null, was,
                          new Set(got.written.map(([, n]) => n)));
    }
    const files = [];
    for (const [d, n] of got.written) {
      const h = await child(d, n);
      if (h && h.kind === "file") files.push({ name: n, size: (await h.getFile()).size });
    }
    await recordBook(rep, title, dev, got.entry, item, files, got.kind, got.srcExt, opts.subdir);
    rep.books += 1;
    return got.entry;
  }

  /** sync._download_one: a book that downloads as one file, straight from
   *  the response to the player. */
  async function downloadOne(dev, r, srcname, sub, name, rename, rep, step, force, have, haveKind,
                             haveNames, title) {
    const srcExt = suffix(srcname).toLowerCase();
    if (!AUDIO_EXT.has(srcExt)) {
      // One file that is not a book: a sign-in page from a proxy, say. Put
      // on the player under the book's name it would be taken for the book,
      // and never copied again.
      await drop(r.body);
      rep.fail(title, `the download is not an audio file (${srcname || "no name given"})`);
      return null;
    }
    if (!(await present(dev))) throw new DeviceGone();
    const ext = outExt(srcname, rename);
    if (haveKind === "dir") {
      // One file now, in a folder of its own on the player: it stays there,
      // as pullFiles keeps it, rather than land beside it.
      const target = await dirAt(dev, sub.concat(name), true);
      const dst = haveNames.length === 1 && validName(haveNames[0]) ? haveNames[0]
        : `001 - ${fit(clean(stem(srcname)), MAX_NAME - 6 - size(ext))}${ext}`;
      step(1, 1, dst);
      await putStream(target, dst, r.body, force, rep);
      return { written: [[target, dst]], entry: name, kind: "dir", srcExt };
    }
    const dst = have && haveNames.length === 1 && haveNames[0] === have ? have : `${name}${ext}`;
    const root = await dirAt(dev, sub, true);
    step(1, 1, dst);
    const there = await child(root, dst);
    if (there && !force) {
      // A file this tool did not record, under the name this book gets: the
      // same size is taken for the book and left be; any other is replaced
      // once the download is whole.
      const was = there.kind === "file" ? (await there.getFile()).size : -1;
      const got = await streamInto(there, r.body, null, (size) => size !== was);
      if (got.put) {
        rep.written += got.size;
        rep.copied += 1;
      } else {
        rep.skipped += 1;
      }
    } else {
      // Forced, it is compared with what is there, and put in place only if
      // its bytes differ - a same-size file with the wrong bytes is put right.
      await putStream(root, dst, r.body, force, rep);
    }
    return { written: [[root, dst]], entry: dst, kind: "file", srcExt };
  }

  /** sync._zip_names: the names a book's parts have on the player, for
   *  pairing in order with the parts of a whole-book download, or none when
   *  that order is not the record's. A record written file by file records
   *  the server's track order (its files carry an inode), and paired by
   *  place one part's audio could go under another's name. */
  function zipNames(rec) {
    const files = recFiles(rec);
    const names = files.map((f) => f.name).filter(Boolean);
    if (names.length > 1 && files.some((f) => "ino" in f)) return [];
    return names;
  }

  /** sync._drop_leftovers: the files the book's old record lists that its
   *  new layout does not. A book that gained or lost files on the server is
   *  written under new names, and the old ones left beside them would be
   *  played as well. Only files the record says were written here go. */
  async function dropLeftovers(folder, rec, kept) {
    if (!folder) return;
    // FAT and exFAT on the player take "Part 1" and "part 1" for one file:
    // a recorded name that differs from a kept one only so is the file
    // just written. The same rule as sync._fold, NFC then a plain lowercase.
    const keptFolded = new Set([...kept].map(foldName));
    for (const f of Array.isArray(rec.files) ? rec.files : []) {
      const n = isPlainObject(f) ? f.name : null;
      if (!validName(n) || keptFolded.has(foldName(n))) continue;
      const h = await child(folder, n);
      if (h && h.kind === "file") await folder.removeEntry(n).catch(() => {});
    }
  }

  /** sync._fold: a name as a case-blind filesystem sees it, near enough. */
  function foldName(n) {
    return n.normalize("NFC").toLowerCase();
  }

  /** sync._one_folded: the one of `names` that a case-blind disk takes for
   *  `name`, or null. Never one of two that fold alike: a disk that tells
   *  case apart can hold both, and either may be someone else's. */
  function oneFolded(names, name) {
    const hits = names.filter((n) => typeof n === "string" && foldName(n) === foldName(name));
    return hits.length === 1 ? hits[0] : null;
  }

  /** A plain file name, as the index should hold: nothing that leads out of
   *  the book's folder. */
  function validName(n) {
    return typeof n === "string" && n !== "" && n !== "." && n !== ".." && !/[/\\]/.test(n);
  }

  /* absh/sync.py DeviceGone: the player went away. Not a failure of the
   * book; the run stops, and what is left is reported to carry on with. */
  class DeviceGone extends Error {}

  /** Whether the player's folder is still there to write to. Once the drive
   *  is unplugged, every handle into it throws NotFoundError. */
  async function present(dev) {
    try {
      for await (const _ of dev.keys()) break;   // eslint-disable-line no-unused-vars
      return true;
    } catch {
      return false;
    }
  }

  async function pull(c, dev, items, opts, emit = () => {}) {
    opts = { ...opts, subdir: await booksSubdir(dev, opts.subdir) };
    const rep = report();
    for (let n = 0; n < items.length; n++) {
      const item = items[n];
      if (!(await present(dev))) {
        rep.interrupted = items.slice(n).map((i) => i.id);
        break;
      }
      emit({ event: "item", id: item.id, title: item.title, index: n + 1, count: items.length, op: "pull" });
      const before = rep.written;
      rep.book = item.id;
      try {
        await pullBook(c, dev, item, opts, rep, emit);
        // What this book put on the player, so a forced copy can say how
        // many books it changed and not only how many it checked.
        rep.wrote[item.id] = rep.written - before;
      } catch (e) {
        if (e instanceof DeviceGone) {
          rep.interrupted = items.slice(n).map((i) => i.id);
          break;
        }
        rep.fail(item.title || "?", explain(e));
      }
      rep.book = null;
    }
    return rep;
  }

  /* ------------------------------------------------------ the record
   * absh/actionlog.py keeps absh.log of what the helper changed. Chrome has
   * no file of its own to write, so folder mode keeps the same lines in the
   * extension's storage, where pages can read them (storage.local is held
   * to the extension's own pages: background.js TRUSTED_CONTEXTS). The same
   * actions and fields, key="value" with JSON-string values; only names -
   * the player's folder name, book and file names, server ids - and never
   * a path, the key or the server's address. The last ACTIONS_KEPT lines. */
  const ACTIONS_KEY = "folderActions";
  const ACTIONS_KEPT = 200;

  /* Python's json.dumps, as actionlog writes a value: a list with ", "
     between its items. Only strings, numbers and lists of them are logged. */
  const jsonText = (v) => (Array.isArray(v) ? `[${v.map(jsonText).join(", ")}]` : JSON.stringify(v));

  /** actionlog.record. Never throws: the record of an action going wrong
   *  must not stop the action. */
  async function recordActions(lines) {
    const store = root.browser && root.browser.storage && root.browser.storage.local;
    if (!store || !lines.length) return;
    const at = utcNow();
    const text = lines.map(([action, details]) => `${at} ${action} ` +
      Object.entries(details).filter(([, v]) => v !== null && v !== undefined)
        .map(([k, v]) => `${k}=${jsonText(v)}`).join(" "));
    try {
      // One change at a time, as the index's: two at once would each keep
      // only its own lines.
      await indexChange(async () => {
        const { [ACTIONS_KEY]: had } = await store.get({ [ACTIONS_KEY]: [] });
        const all = (Array.isArray(had) ? had : []).concat(text);
        await store.set({ [ACTIONS_KEY]: all.slice(-ACTIONS_KEPT) });
      });
    } catch { /* not kept, as absh.log lets a line go */ }
  }

  async function loadActions() {
    const store = root.browser && root.browser.storage && root.browser.storage.local;
    if (!store) return [];
    const { [ACTIONS_KEY]: had } = await store.get({ [ACTIONS_KEY]: [] });
    return Array.isArray(had) ? had.filter((l) => typeof l === "string") : [];
  }

  async function pushEntry(c, entry, opts, rep, emit) {
    const title = entry.title || stem(entry.name);
    const author = entry.author || "";
    if (!opts.libraryId || !opts.folderId) {
      rep.fail(title, "no target library/folder chosen for upload");
      return null;
    }
    const files = [];
    for (const h of entry.handles || []) {
      try { files.push([h.name, await h.getFile()]); } catch { /* gone since the scan */ }
    }
    if (!files.length) {
      rep.fail(title, "no audio files found on the device");
      return null;
    }
    // Undo the rename on the way back: it was .m4b on the server, and only
    // called .m4a so the player would touch it.
    const upload = files.map(([name, blob], i) => {
      let uploadName = name;
      if (opts.restoreM4b !== false) {
        const ext = sourceExt(name);
        if (ext !== suffix(name).toLowerCase()) uploadName = stem(name) + ext;
      }
      emit({ event: "progress", title, file: uploadName, done: i + 1, total: files.length });
      return [uploadName, blob];
    });
    try {
      await c.upload(opts.libraryId, opts.folderId, title, author, upload, entry.series || null);
    } catch (e) {
      if (!(e instanceof AbsError)) throw e;
      rep.fail(title, `upload failed - ${e.message}`);
      // The status alone: the error's words can carry the server's address.
      await recordActions([["push failed", { title, library: opts.libraryId, status: e.status }]]);
      return null;
    }
    await recordActions([["push", { title, files: upload.map(([n]) => n), library: opts.libraryId,
                                    folder: opts.folderId }]]);
    rep.uploaded += 1;
    rep.books += 1;
    return title;
  }

  async function push(c, entries, opts, emit = () => {}) {
    const rep = report();
    for (let n = 0; n < entries.length; n++) {
      const e = entries[n];
      emit({ event: "item", title: e.title, name: e.name, index: n + 1, count: entries.length, op: "push" });
      try {
        await pushEntry(c, e, opts, rep, emit);
      } catch (err) {
        rep.fail(e.title || "?", explain(err));
      }
    }
    return rep;
  }

  async function treeSize(h) {
    if (h.kind === "file") return (await h.getFile()).size;
    let n = 0;
    for await (const [, k] of h.entries()) n += await treeSize(k);
    return n;
  }

  /* sync.remove. The only destructive path. The handle API cannot name
   * anything outside the folder it was given, and a name with a separator in
   * it is refused before it is looked up - which is also why a backslash is
   * refused here on every OS, where the helper refuses it only on Windows. */
  async function remove(dev, names, opts, emit = () => {}) {
    opts = { ...opts, subdir: await booksSubdir(dev, opts.subdir) };
    const root = await dirAt(dev, safeSubdir(opts.subdir));
    const rep = report();
    for (let name of names) {
      name = String(name);
      // Failures kept by the name asked for too, as sync.remove keeps them:
      // the extension knows a removal by its name.
      rep.book = name;
      if (!name || name === "." || name === ".." || pathName(name) !== name || name.includes("\\")) {
        rep.fail(name, "refusing a name that is not a single entry");
        continue;
      }
      const h = await child(root, name);
      if (!h) {
        rep.fail(name, "not on the device");
        continue;
      }
      try {
        emit({ event: "item", title: name, op: "remove" });
        const size = await treeSize(h);
        await root.removeEntry(name, { recursive: true });
        rep.freed += size;
        rep.removed.push(name);
      } catch (e) {
        rep.fail(name, explain(e));
      }
    }
    rep.book = null;
    // Named as the player shows them, under the player's folder name, as
    // sync.remove logs them.
    const where = String(opts.subdir || "").replace(/^[/\\]+|[/\\]+$/g, "");
    await recordActions([
      ...rep.removed.map((n) => ["remove", { player: dev.name, name: where ? `${where}/${n}` : n }]),
      ...Object.entries(rep.failed).map(([n, why]) => ["remove refused", { player: dev.name, name: n, why }]),
    ]);
    if (rep.removed.length) await forgetIndex(dev, rep.removed, opts.subdir);
    return rep;
  }

  /* -------------------------------------------------- the stored handle
   *
   * IndexedDB of this extension's origin: the options page writes it, the
   * service worker reads it. A FileSystemDirectoryHandle survives a restart
   * there; the permission to use it does not. */

  const DB = "absh-folder";
  const STORE = "handles";
  const KEY = "device";

  function db() {
    return new Promise((res, rej) => {
      const r = indexedDB.open(DB, 1);
      r.onupgradeneeded = () => r.result.createObjectStore(STORE);
      r.onsuccess = () => res(r.result);
      r.onerror = () => rej(r.error);
    });
  }

  async function tx(mode, fn) {
    const d = await db();
    try {
      return await new Promise((res, rej) => {
        const t = d.transaction(STORE, mode);
        const out = fn(t.objectStore(STORE));
        t.oncomplete = () => res(out && "result" in out ? out.result : undefined);
        t.onerror = () => rej(t.error);
      });
    } finally {
      d.close();
    }
  }

  const STAMP = "stamp";
  const loadHandle = () => tx("readonly", (s) => s.get(KEY)).then((h) => h || null);
  // Remembered before it goes, so choosing it again gives back its stamp.
  const forgetHandle = async () => {
    await seenNow().catch(() => {});
    return tx("readwrite", (s) => { s.delete(STAMP); return s.delete(KEY); });
  };

  /** Which folder is chosen, as a string a queued copy can keep: a handle
   *  does not survive being saved with the queue, and only one is stored, so
   *  a copy queued for one player could not otherwise tell that another was
   *  chosen since. A folder chosen again - after another, too - gets back the
   *  stamp it had, so a run waiting for it carries on; the last few folders
   *  are remembered for that. "" for a folder chosen before stamps were kept. */
  const SEEN = "seen";
  const SEEN_KEEP = 8;
  const loadStamp = () => tx("readonly", (s) => s.get(STAMP)).then((v) => v || "");

  /** The folders remembered, the one chosen before stamps were kept among
   *  them with its "" - stored, so forgetting it does not lose that. */
  async function seenNow() {
    const seen = await tx("readonly", (s) => s.get(SEEN)).then((v) => (Array.isArray(v) ? v : []))
      .catch(() => []);
    if (!seen.length) {
      const old = await loadHandle().catch(() => null);
      if (old) {
        seen.push({ handle: old, stamp: await loadStamp().catch(() => "") });
        await tx("readwrite", (s) => s.put(seen, SEEN));
      }
    }
    return seen;
  }

  async function saveHandle(h) {
    const seen = await seenNow().catch(() => []);
    let hit = null;
    for (const e of seen) {
      try {
        if (await e.handle.isSameEntry(h)) { hit = e; break; }
      } catch { /* gone: not this one */ }
    }
    const stamp = hit ? hit.stamp
      : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
    const keep = [{ handle: h, stamp }, ...seen.filter((e) => e !== hit)].slice(0, SEEN_KEEP);
    return tx("readwrite", (s) => {
      s.put(keep, SEEN);
      s.put(stamp, STAMP);
      return s.put(h, KEY);
    });
  }

  /** Where the folder stands, without asking for anything:
   *  none | granted | prompt | missing. "prompt" is the state Chrome leaves
   *  a grant in after a restart, or once the extension's last tab closes. */
  async function handleState(h) {
    h = h === undefined ? await loadHandle() : h;
    if (!h) return { state: "none", name: "" };
    let perm;
    try { perm = await h.queryPermission({ mode: "readwrite" }); } catch { perm = "prompt"; }
    if (perm !== "granted") return { state: "prompt", name: h.name };
    try {
      for await (const _ of h.keys()) break;   // eslint-disable-line no-unused-vars
    } catch (e) {
      if (e && e.name === "NotAllowedError") return { state: "prompt", name: h.name };
      return { state: "missing", name: h.name };
    }
    return { state: "granted", name: h.name };
  }

  /** host.require_device: the folder, usable, or the reason it is not. */
  async function openDevice() {
    const h = await loadHandle();
    const st = await handleState(h);
    if (st.state === "none") {
      throw coded("folder-none", "No folder is chosen for your player. Open the extension's " +
                                 "Settings and choose the player's folder.");
    }
    if (st.state === "prompt") {
      throw coded("folder-access", `Chrome needs your OK again to use the folder “${st.name}”. ` +
                                   "Open the extension's Settings and click Allow access.");
    }
    if (st.state === "missing") {
      throw coded("folder-missing", `The folder “${st.name}” isn't there. Plug the player in ` +
                                    "and try again - Chrome can't tell when it arrives.");
    }
    return h;
  }

  /* ----------------------------------------------------------- commands
   * host.py's cmd_*: the same names, settings and answers, so the popup
   * and the page cannot tell which one answered except where they ask. */

  const DEFAULTS = { absUrl: "", apiKey: "", libraryId: "", folderId: "",
                     subdir: "AUDIOBOOKS", folderTemplate: "{author} - {title}",
                     renameM4b: true, restoreM4b: true };

  /** host.settings: what the request says, unless it says nothing. */
  function settings(msg) {
    const cfg = { ...DEFAULTS };
    for (const k of Object.keys(DEFAULTS)) {
      if (msg[k] !== undefined && msg[k] !== null && msg[k] !== "") cfg[k] = msg[k];
    }
    return cfg;
  }

  function missing(cfg) {
    const gaps = [];
    if (!cfg.absUrl) gaps.push("absUrl (your Audiobookshelf URL)");
    if (!cfg.apiKey) gaps.push("apiKey (Settings -> API Keys)");
    return gaps;
  }

  /* The helper reaches the server from outside the browser. Here it is
   * Chrome making the request, so the one-origin grant has to exist. */
  async function serverAccess(cfg) {
    const perms = root.browser && root.browser.permissions;
    if (!perms || !cfg.absUrl) return true;
    let origin;
    try {
      const u = new URL(String(cfg.absUrl).replace(/\/+$/, ""));
      origin = `${u.protocol}//${u.host}/*`;
    } catch {
      return true;   // client() reports a bad URL in its own words
    }
    if (await perms.contains({ origins: [origin] })) return true;
    throw coded("folder-server", `Without the helper, Chrome itself has to reach ${origin.slice(0, -2)}. ` +
                                 "Grant access to your server in the extension's Settings.");
  }

  async function clientFor(cfg, fetchImpl) {
    const gaps = missing(cfg);
    if (gaps.length) throw new Error("not configured: missing " + gaps.join(", "));
    await serverAccess(cfg);
    return client(cfg, fetchImpl);
  }

  async function libraryId(c, cfg, msg) {
    if (msg.libraryId) return msg.libraryId;
    if (cfg.libraryId) return cfg.libraryId;
    const libs = await c.libraries();
    if (!libs.length) throw new Error("the server reports no book libraries");
    return libs[0].id;
  }

  /** host.cmd_pull: the books asked for by id, from one library - all of
   *  it when none is named. An id the library does not have - deleted since
   *  the page was drawn, or in another library - fails by its id. Left out,
   *  the extension heard nothing about it and counted it as copied. */
  async function pullIds(c, dev, lib, ids, cfg, emit = () => {}) {
    ids = ids.map(String);
    const wanted = new Set(ids);
    const items = (await c.items(lib)).filter((i) => !wanted.size || wanted.has(i.id));
    if (!items.length && !wanted.size) throw new Error("no matching books to pull");
    const rep = items.length ? await pull(c, dev, items, cfg, emit) : report();
    const found = new Set(items.map((i) => i.id));
    for (const id of wanted) {
      if (found.has(id)) continue;
      rep.book = id;
      rep.fail(id, "not in this library");
      rep.book = null;
    }
    return rep;
  }

  async function ping(msg) {
    const cfg = settings(msg);
    const st = await handleState();
    const gaps = missing(cfg);
    return { ok: true, backend: "folder", tags: "builtin", folder: st.name, access: st.state,
             configured: !gaps.length, missing: gaps };
  }

  /** host.cmd_push's upload folder. The saved folder belongs to the saved
   *  library, and a page on another library sends its own, so the folder is
   *  kept only when that library has it; otherwise the book goes into the
   *  library's first folder rather than into the saved library. A folder
   *  with no id is no place to upload to, so it does not count as one. */
  async function uploadFolder(c, lib, folder) {
    const folders = (await c.libraryFolders(lib)).map((f) => f && f.id).filter(Boolean);
    if (!folders.length) throw new Error("that library has no folder to upload into");
    return folders.includes(folder) ? folder : folders[0];
  }

  /** Every command the helper answers that the folder can, by name.
   *  `fetchImpl` is for node tests only; the extension never passes one. */
  async function run(cmd, msg, emit = () => {}, fetchImpl) {
    const cfg = settings(msg);
    switch (cmd) {
      case "ping": return ping(msg);
      case "libraries": return { libraries: await (await clientFor(cfg, fetchImpl)).libraries() };
      case "folders": {
        const c = await clientFor(cfg, fetchImpl);
        return { folders: await c.libraryFolders(await libraryId(c, cfg, msg)) };
      }
      case "group": {
        const c = await clientFor(cfg, fetchImpl);
        return { ids: await c.groupIds(msg.kind, msg.id, await libraryId(c, cfg, msg)) };
      }
      case "status": {
        const dev = await openDevice();
        const c = await clientFor(cfg, fetchImpl);
        const lib = await libraryId(c, cfg, msg);
        const items = await c.items(lib);
        const entries = await scan(dev, cfg.subdir, cfg.folderTemplate, msg.readTags !== false);
        const d = diff(items, entries, cfg.folderTemplate);
        // Chrome does not say how much room a folder's drive has left.
        d.free = {};
        d.onDeviceBytes = entries.reduce((n, e) => n + e.bytes, 0);
        return { ...serialisable(d), backend: "folder", folder: dev.name, libraryId: lib };
      }
      case "pull": {
        const dev = await openDevice();
        const c = await clientFor(cfg, fetchImpl);
        return pullIds(c, dev, await libraryId(c, cfg, msg), msg.ids || [], cfg, emit);
      }
      case "push": {
        const dev = await openDevice();
        const c = await clientFor(cfg, fetchImpl);
        const lib = await libraryId(c, cfg, msg);
        const folder = await uploadFolder(c, lib, msg.folderId || cfg.folderId);
        const entries = await scan(dev, cfg.subdir, cfg.folderTemplate);
        const names = new Set(msg.names || []);
        const chosen = entries.filter((e) => !names.size || names.has(e.name));
        if (!chosen.length) throw new Error("no matching books on the device to push");
        return push(c, chosen, { ...cfg, libraryId: lib, folderId: folder }, emit);
      }
      case "remove": {
        const dev = await openDevice();
        const names = msg.names || [];
        if (!names.length) throw new Error("nothing to remove");
        return remove(dev, names, cfg, emit);
      }
      default:
        throw new Error(`unknown cmd '${cmd}'`);
    }
  }

  const api = {
    // naming
    AUDIO_EXT, MAX_NAME, size, letters, clean, fit, pathName, suffix, stem, outExt, sourceExt, safeSubdir, legacySubdir, booksSubdir, targetName, freeName,
    normKey, normalizeItem, pyStrip, cmpCodePoints, cmpParts,
    // tags and downloads
    readTags, readBook, downloadName, audioFiles,
    // the device
    scan, diff, serialisable, pull, pullIds, uploadFolder, push, remove, loadIndex, loadActions,
    client, settings, run, AbsError,
    // the stored handle
    loadHandle, saveHandle, forgetHandle, loadStamp, handleState,
  };
  root.ABSH_FOLDER = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : self);
