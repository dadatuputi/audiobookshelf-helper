/* The little that still belongs in JavaScript.
 *
 * Building sync payloads, talking to Audiobookshelf and matching books to the
 * device all moved into the absh Python package, which the CLI, the TUI and
 * the native host share. What is left is what the extension itself needs:
 * turning the configured server URL into the one permission to request,
 * formatting bytes, and deciding when to say the helper is out of date.
 *
 * Written as a classic script that also exports under CommonJS, so it works in
 * three places without a bundler: Firefox's MV3 background "scripts" array,
 * Chrome's module service worker, and node-based unit tests. */
(function (root) {
  "use strict";

  const DEFAULTS = {
    absUrl: "", apiKey: "", devicePath: "", libraryId: "",
    renameM4b: true, folderTemplate: "{author} - {title}",
    subdir: "AUDIOBOOKS",
    // Write Audiobookshelf's own tags into the copies: "ask", "always", "never".
    writeTags: "ask"
  };

  /** Trim a trailing slash so URL joining never doubles up. */
  function baseUrl(u) {
    return String(u || "").replace(/\/+$/, "");
  }

  /** The host permission this install actually needs: the user's own server.
   *
   *  The manifest ships no host permissions at all - asking every user for
   *  every site to reach one self-hosted server is the kind of thing store
   *  reviewers reject, and rightly. This turns the configured server URL into
   *  the single origin pattern to request at runtime. */
  function originPattern(absUrl) {
    const u = new URL(baseUrl(absUrl));
    if (u.protocol !== "http:" && u.protocol !== "https:") {
      throw new Error("server URL must be http or https");
    }
    return `${u.protocol}//${u.host}/*`;
  }

  /** The grants held for the server the URL has just moved away from.
   *
   *  Every origin with the old server's scheme and host, whatever its port:
   *  a grant made for http://a:13378 and one made for http://a are both that
   *  server's, and only giving back the one the current URL names left the
   *  other in place for good. One that also covers the new URL is kept,
   *  since that is what the new server runs on: a pattern with no port
   *  covers every port in Chrome, and a "*" scheme covers http and https.
   *  Patterns for no one host (every host, <all_urls>, a wildcard
   *  subdomain) are never this server's grant and are left alone. */
  function staleGrants(origins, oldUrl, newUrl) {
    const url = (u) => { try { return u ? new URL(baseUrl(u)) : null; } catch { return null; } };
    const was = url(oldUrl);
    const now = url(newUrl);
    if (!was) return [];
    const pattern = (p) => {
      const m = /^(\*|https?):\/\/([^/*]+)\/\*$/i.exec(String(p || ""));
      if (!m) return null;
      const scheme = m[1].toLowerCase();
      try {
        const u = new URL(`${scheme === "*" ? "http" : scheme}://${m[2]}/`);
        return { scheme, hostname: u.hostname, port: u.port };
      } catch { return null; }
    };
    const scheme = (g, u) => g.scheme === "*" ? /^https?:$/.test(u.protocol) : `${g.scheme}:` === u.protocol;
    const covers = (g, u) => scheme(g, u) && g.hostname === u.hostname && (!g.port || g.port === u.port);
    return (origins || []).filter((p) => {
      const g = pattern(p);
      return g && scheme(g, was) && g.hostname === was.hostname && !(now && covers(g, now));
    });
  }

  /** Whether the API key would cross the network unencrypted: plain http to
   *  any host but this computer. Not refused - a server on the home network,
   *  reached as http://media.local, is the usual setup - but worth saying,
   *  since anyone on that network can then read the key. Loopback is
   *  127.0.0.0/8, [::1] and localhost names (RFC 6761). False for anything
   *  that is not an http or https URL at all; other checks say so. */
  function keyInClear(absUrl) {
    let u;
    try { u = new URL(baseUrl(absUrl)); } catch { return false; }
    if (u.protocol !== "http:") return false;
    const h = u.hostname.toLowerCase();
    return !(h === "localhost" || h.endsWith(".localhost") || h === "[::1]" ||
             /^127\.\d+\.\d+\.\d+$/.test(h));
  }

  /** The pages the in-page UI is registered for: everything the server
   *  serves, and only that. Host permissions are per origin (a match
   *  pattern's path is ignored for them), but a content script's matches
   *  keep their path, so a server reverse-proxied under
   *  https://host/audiobookshelf gets https://host/audiobookshelf/* rather
   *  than every page on that host. At the root it is the whole origin. */
  function scriptPattern(absUrl) {
    const origin = originPattern(absUrl).replace(/\/\*$/, "");
    const base = new URL(baseUrl(absUrl)).pathname.replace(/\/+$/, "");
    return `${origin}${base}/*`;
  }

  /** Where the toolbar button belongs: the library pages of that one server.
   *
   *  The path matters. Audiobookshelf is very often reverse-proxied under a
   *  subpath - https://host/audiobookshelf - and dropping it here produced a
   *  pattern for https://host/library/*, which never matches
   *  https://host/audiobookshelf/library/... The content script then simply
   *  never ran, with no error anywhere: no badges, no toolbar button, and a
   *  page that looks untouched. Keep whatever path the server is served
   *  under. */
  function libraryPattern(absUrl) {
    const u = new URL(baseUrl(absUrl));
    const base = u.pathname.replace(/\/+$/, "");
    return `${u.protocol}//${u.host}${base}/library/*`;
  }

  /** A count for the toolbar badge, which shows about four characters:
   *  "10/35" was cut to "10/3". Anything past 999 is "999+". */
  function badgeCount(n) {
    n = Math.max(0, Math.floor(Number(n) || 0));
    return n > 999 ? "999+" : String(n);
  }

  /** How a forced copy ended: every book was read and checked, and only the
   *  ones that differed were written to. Books are items with `wrote`, the
   *  bytes put on the player; a book without it counts as unchanged. */
  function checkSummary(items) {
    const wrote = items.map((i) => Number(i.wrote) || 0);
    const changed = wrote.filter((n) => n > 0).length;
    const bytes = formatBytes(wrote.reduce((a, b) => a + b, 0), true);
    return `${items.length} checked, ${changed} changed, ${bytes} written`;
  }

  /** The room a copy takes on the player. A book that is not there takes its
   *  size. One that is - an update, or a forced copy - is written over where
   *  it lies (sync._diff_write), so it takes only what it grows by. */
  function roomNeeded(serverBytes, onPlayerBytes) {
    const s = Number(serverBytes) || 0;
    if (onPlayerBytes == null) return s;
    return Math.max(0, s - (Number(onPlayerBytes) || 0));
  }

  /** The player's drive as the popup draws it: what is used, what the queue
   *  will still take, and what the books ticked now would take (negative:
   *  give back). Null when nothing says how big the drive is. */
  function storagePlan(free, queued, selected) {
    const total = Number(free && free.total) || 0;
    const avail = Number(free && free.free) || 0;
    if (!total || !avail) return null;
    queued = Math.max(0, Number(queued) || 0);
    selected = Number(selected) || 0;
    const after = avail - queued - selected;
    return { total, free: avail, used: total - avail, queued, selected, after,
             over: Math.max(0, -after) };
  }

  /** "17.6GB", or "17.6 GB" with `spaced`, as a reader expects in a sentence.
   *
   *  The number is the browser's own (Intl.NumberFormat), grouped: "1,023MB"
   *  rather than "1023MB". English, like every word around it, so a sentence
   *  never mixes "1,5" with English text, and tests read the same anywhere.
   *  The units are written here because they are powers of 1024, as the
   *  helper's are (absh.naming.human), and Intl's byte units are powers of
   *  1000. */
  function formatBytes(n, spaced = false) {
    n = Number(n) || 0;
    const u = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    const digits = n < 10 && i > 0 ? 1 : 0;
    const num = new Intl.NumberFormat("en",
      { minimumFractionDigits: digits, maximumFractionDigits: digits }).format(n);
    return `${num}${spaced ? " " : ""}${u[i]}`;
  }

  /** "1 book", "2 books", "1,234 books": the number in the reader's locale,
   *  the word chosen by Intl.PluralRules. The words are English, so the
   *  rules are too. */
  const PLURAL = new Intl.PluralRules("en");
  function countOf(n, one, other) {
    n = Number(n) || 0;
    return `${new Intl.NumberFormat("en").format(n)} ${PLURAL.select(n) === "one" ? one : other}`;
  }

  /** The pattern without its trailing star, for a plain prefix test on a URL. */
  function libraryPrefix(absUrl) {
    return libraryPattern(absUrl).replace(/\*$/, "");
  }

  /* ------------------------------------------------------- helper updates
   *
   * The helper answers what is installed and what the latest release is; the
   * page has to decide, from a cached copy of the second, whether to say an
   * update is waiting and whether it is time to ask again. Same ordering rule
   * as absh/releases.py. */

  const SEMVER = /^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/;

  /** [major, minor, patch, prerelease ids], or null for anything that is not
   *  a version - "dev" and "unknown" are not older or newer than a release. */
  function parseVersion(v) {
    const m = SEMVER.exec(String(v == null ? "" : v).trim());
    if (!m) return null;
    const pre = m[4] ? m[4].split(".").map((p) => (/^\d+$/.test(p) ? Number(p) : p)) : [];
    return [Number(m[1]), Number(m[2]), Number(m[3]), pre];
  }

  /** -1, 0 or 1 as a is older than, the same as, or newer than b; null when
   *  either is not a version. Semver order: alpha.10 after alpha.9, and
   *  1.0.0 after every 1.0.0-something. */
  function compareVersions(a, b) {
    const pa = parseVersion(a);
    const pb = parseVersion(b);
    if (!pa || !pb) return null;
    for (let i = 0; i < 3; i++) {
      if (pa[i] !== pb[i]) return pa[i] < pb[i] ? -1 : 1;
    }
    const x = pa[3];
    const y = pb[3];
    if (!x.length || !y.length) return Math.sign(y.length - x.length) || 0;
    for (let i = 0; i < Math.min(x.length, y.length); i++) {
      if (x[i] === y[i]) continue;
      const xn = typeof x[i] === "number";
      const yn = typeof y[i] === "number";
      if (xn !== yn) return xn ? -1 : 1;     // numeric identifiers sort first
      return x[i] < y[i] ? -1 : 1;
    }
    return Math.sign(x.length - y.length) || 0;
  }

  /* How often to ask. The release feed is GitHub's unauthenticated API: 60
   * requests an hour, shared by everything behind the same address, and a
   * check costs two - four when there is something newer, whose signature
   * it also reads. A helper is released every few weeks at most, so once a
   * day finds a release within a day of it shipping, which is soon enough for
   * something that never updates without being asked. A failed check is tried
   * again sooner - it is usually being offline, and a failure that did reach
   * GitHub still costs at most a couple of dozen requests a day. */
  const UPDATE_CHECK_EVERY = 24 * 60 * 60 * 1000;
  const UPDATE_RETRY_AFTER = 60 * 60 * 1000;

  /** Whether to ask the release feed now, given the last answer.
   *
   *  Always when asked to, when there is no answer, or when the helper is no
   *  longer the one that answer was about - updated from here or from the
   *  command line, the old answer says nothing about the new copy. The same
   *  when this extension is not the one that asked: a new extension came
   *  from a new release, which the old answer cannot know about. A
   *  timestamp from the future means the clock moved; trust nothing. */
  function updateCheckDue(cache, installed, now, force, extension) {
    if (force) return true;
    if (!cache || typeof cache.checkedAt !== "number") return true;
    if (cache.installed !== installed) return true;
    if (extension && cache.extension !== extension) return true;
    const age = now - cache.checkedAt;
    if (!(age >= 0)) return true;
    return age >= (cache.error ? UPDATE_RETRY_AFTER : UPDATE_CHECK_EVERY);
  }

  /** What to tell the user about updating the helper.
   *
   *  `helper` is the ping answer, which is always fresh: the installed release
   *  and whether this copy can replace itself (`refused` - a checkout, a
   *  folder it cannot write, no signing key pinned). `check` is the cached
   *  feed answer, including whether this copy would accept the latest release
   *  (`releaseRefused` - unsigned, or signed by a key it does not trust).
   *  Either one means no button. Whether an update is waiting is worked out
   *  here rather than cached, so it is right the moment the helper changes.
   *
   *  kind: unreachable | unsupported | unversioned | unchecked | failed |
   *        available | current */
  function updateState(helper, check) {
    if (!helper || !helper.ok) {
      return { kind: "unreachable", error: (helper && helper.error) || "" };
    }
    check = check || {};
    const s = {
      installed: helper.release || "unknown",
      refused: helper.updateRefused || "",
      releaseRefused: check.releaseRefused || "",
      latest: check.latest || "",
      prerelease: !!check.prerelease,
      error: check.error || "",
      checkedAt: typeof check.checkedAt === "number" ? check.checkedAt : null,
    };
    if (check.unsupported) return { ...s, kind: "unsupported" };
    if (!parseVersion(s.installed)) return { ...s, kind: "unversioned" };
    const c = s.latest ? compareVersions(s.latest, s.installed) : null;
    if (c === null) return { ...s, kind: s.error ? "failed" : "unchecked" };
    if (c === 1) {
      return { ...s, kind: "available", canUpdate: !s.refused && !s.releaseRefused };
    }
    return { ...s, kind: "current", ahead: c === -1 };
  }

  /** Whether a native-messaging error means the helper was never installed,
   *  as opposed to installed and failing. Firefox: "No such native
   *  application"; Chrome: "Specified native messaging host not found." */
  function helperAbsent(error) {
    return !error || /no such native application|native messaging host not found/i.test(error);
  }

  /** What someone who copied with Chrome's folder mode is told, in the popup
   *  and in Settings, once that mode is gone and until the helper first
   *  answers. background.js sets folderModeEnded when it clears the mode's
   *  leftovers, and the helper's first answer clears it. */
  const FOLDER_MODE_ENDED = "Chrome now needs the helper app, as Firefox does. The extension " +
    "no longer copies to a folder you chose in Settings. Install the helper once; the books " +
    "already on your player stay as they are.";

  /** What Chrome's folder mode left behind, read on the first start of a
   *  version without it: `had` is what storage held (folderMode,
   *  folderActions, jobsSaved) and `chosen` whether its IndexedDB held a
   *  chosen folder's handle.
   *
   *  `used` says whether to tell the person folder mode is gone. Not merely
   *  the database: every ping of the old version opened it, so nearly every
   *  Chrome install has one, empty. A stored folder, the setting to always
   *  use it, a history of what it did, or a queued copy only it could run
   *  are what show it was used.
   *
   *  `jobsSaved` is the saved run with what only folder mode could run taken
   *  out (null when nothing is left; undefined when nothing changes). The old
   *  version stamped every job with the folder once one had been chosen, even
   *  when the helper did the copy, so the stamp alone says little. A job that
   *  also names the helper's player went to that player whenever the helper
   *  answered, and still does; it is kept. One with no player of its own, or
   *  queued while the folder was set to be used always, was for the folder:
   *  sent to the helper's player instead, a removal could delete books from a
   *  player nobody asked about, so it is dropped. */
  function folderLeftovers(had, chosen) {
    had = had || {};
    const saved = had.jobsSaved;
    const queue = saved && Array.isArray(saved.queue) ? saved.queue : [];
    const always = had.folderMode === "always";
    const stamped = (j) => !!(j && j.target && typeof j.target.folder === "string");
    const forFolder = (j) => stamped(j) && (always || !j.target.devicePath);
    const kept = queue.filter((j) => !forFolder(j)).map((j) => {
      if (!stamped(j)) return j;
      const { folder, ...target } = j.target;   // eslint-disable-line no-unused-vars
      return { ...j, target };
    });
    const dropped = kept.length !== queue.length;
    const used = !!chosen || always || dropped ||
      (Array.isArray(had.folderActions) && had.folderActions.length > 0);
    let jobsSaved;
    if (queue.some(stamped) || (saved && saved.paused && saved.paused.why === "folder")) {
      const paused = saved.paused && saved.paused.why === "folder"
        ? { ...saved.paused, why: "player" } : saved.paused;
      jobsSaved = kept.length ? { ...saved, queue: kept, paused } : null;
    }
    return { used, jobsSaved };
  }

  /** `p`'s answer, or `fallback` once `ms` have passed or if it fails:
   *  for work that must not hold everything else up when it hangs. */
  function within(p, ms, fallback) {
    let timer;
    const late = new Promise((res) => { timer = setTimeout(() => res(fallback), ms); });
    return Promise.race([Promise.resolve(p).catch(() => fallback), late])
      .finally(() => clearTimeout(timer));
  }

  /** Whether the helper started but stopped answering (see background.js). */
  function helperStuck(error) {
    return /didn't answer within/.test(error || "");
  }

  /** The helper app's file in a release - tools/package.py names it so. */
  function helperAsset(tag) {
    return `audiobookshelf-helper-app-${String(tag).replace(/^v/, "")}.zip`;
  }

  /** Where to get the helper app. A release build links to the file in its
   *  own release, so what you fetch is the helper it was tested with; a local
   *  build, which is no release, links to the list. `cfg` is ABSH_CONFIG. */
  function helperDownload(cfg) {
    cfg = cfg || {};
    const repo = cfg.repo || "dadatuputi/audiobookshelf-helper";
    const tag = cfg.release;
    if (!tag) return { url: `https://github.com/${repo}/releases`, label: "Download the helper app" };
    return { url: `https://github.com/${repo}/releases/download/${encodeURIComponent(tag)}/` +
                  helperAsset(tag),
             page: `https://github.com/${repo}/releases/tag/${encodeURIComponent(tag)}`,
             label: `Download the helper app ${String(tag).replace(/^v/, "")}` };
  }

  /** What to say when a detected player will not answer. On a Mac that is
   *  most often macOS asking "would like to access files on a removable
   *  volume", which holds the helper's first look until someone clicks Allow.
   *  Elsewhere there is nothing more useful than the row's own "Not answering". */
  function slowPlayerHint(devices, platform) {
    if (!(devices || []).some((d) => d && d.slow)) return "";
    if (!/mac/i.test(String(platform || ""))) return "";
    return "Not answering? Look for a macOS prompt to allow access to a " +
           "removable volume, click Allow, then Detect.";
  }

  /** On Linux, where to read about a Snap or Flatpak browser before
   *  installing the helper - they reach it differently, or not at all. The
   *  README of the release this build is, so the advice matches it. */
  function sandboxHelp(platform, cfg) {
    if (!/linux/i.test(String(platform || "")) || /android/i.test(String(platform || ""))) return null;
    cfg = cfg || {};
    const repo = cfg.repo || "dadatuputi/audiobookshelf-helper";
    const ref = cfg.release ? encodeURIComponent(cfg.release) : "main";
    return { label: "Firefox or Chromium from a Snap or Flatpak? Read this first",
             url: `https://github.com/${repo}/blob/${ref}/README.md#sandboxed-browsers-on-linux` };
  }

  /* Which helper requests reach the Audiobookshelf server, and so need its
   * address and API key. The rest - a ping, the list of drives, a removal,
   * an update - work on this computer alone, and are not handed the key. */
  const SERVER_COMMANDS = new Set(["libraries", "folders", "group", "status", "pull", "push"]);

  /** The saved settings a helper request is given. */
  function helperSettings(cmd, saved) {
    if (SERVER_COMMANDS.has(cmd)) return { ...saved };
    const { absUrl, apiKey, ...rest } = saved || {};
    return rest;
  }

  /** A ping is sent without the server and key, so the helper reports them
   *  missing unless its own config file has them. What the extension holds
   *  counts too, as it did when the ping carried them. */
  function pingConfigured(reply, saved) {
    const have = { absUrl: !!(saved && saved.absUrl), apiKey: !!(saved && saved.apiKey) };
    const missing = (reply.missing || []).filter((m) => !have[String(m).split(" ")[0]]);
    return { ...reply, missing, configured: !!reply.configured || !missing.length };
  }

  /** A reply the helper sent in parts, whole again.
   *
   *  The browsers drop any message from the helper over 1 MB, and a big
   *  library's shelf is bigger, so the helper sends one that size as slices
   *  of its JSON text and then a done that says how many (absh/host.py
   *  write_reply). Anything short of every slice, or slices that do not make
   *  one reply to this same request, is an error rather than half a shelf. */
  function joinParts(parts, done) {
    const want = done && done.parts;
    if (!Array.isArray(parts) || parts.length !== want) {
      throw new Error(`the helper's answer came in ${(parts || []).length} of ${want} parts`);
    }
    const reply = JSON.parse(parts.join(""));
    if (!reply || typeof reply !== "object" || Array.isArray(reply) ||
        reply.rid !== done.rid || reply.event !== "done") {
      throw new Error("the helper's answer in parts is not the reply to this request");
    }
    return reply;
  }

  const lib = { DEFAULTS, helperSettings, pingConfigured, baseUrl, joinParts, helperAbsent, helperStuck, helperAsset, helperDownload, slowPlayerHint, sandboxHelp, originPattern, staleGrants, libraryPattern, libraryPrefix, keyInClear, scriptPattern,
                formatBytes, countOf, badgeCount, checkSummary, roomNeeded, storagePlan, parseVersion, compareVersions, updateCheckDue,
                updateState, UPDATE_CHECK_EVERY, UPDATE_RETRY_AFTER, FOLDER_MODE_ENDED, folderLeftovers, within };
  root.ABSH = lib;
  if (typeof module !== "undefined" && module.exports) module.exports = lib;
})(typeof globalThis !== "undefined" ? globalThis : self);
