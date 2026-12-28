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
   * The helper answers what is installed, what the latest release is, and
   * how the two compare (absh/releases.py); the page decides, from a cached
   * copy of that answer, whether to say an update is waiting and whether it
   * is time to ask again. The ordering stays in the helper, so there is one
   * semver implementation, not one per language. */

  // Numeric collation, built into every browser: "2.9" sorts before "2.26".
  const NUMERIC = new Intl.Collator("en", { numeric: true });

  /** Whether an Audiobookshelf server is older than the oldest this
   *  extension supports. Audiobookshelf releases are plain major.minor.patch,
   *  which numeric collation orders correctly without a semver library -
   *  the extension has no bundler to bring one in. Anything missing is not
   *  "too old": wrongly refusing a server would stop setup at its first
   *  step, while a server that really is too old fails its next check. */
  function serverTooOld(version, oldest) {
    if (!version || !oldest) return false;
    const plain = (v) => String(v).trim().replace(/^v/, "");
    return NUMERIC.compare(plain(version), plain(oldest)) < 0;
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
   *  update-check answer, including whether this copy would accept the
   *  latest release (`releaseRefused` - unsigned, or signed by a key it does
   *  not trust). Either one means no button. Whether an update is waiting is
   *  the helper's `newer`, which is about the copy that was asked: once the
   *  helper changes, the cached answer says nothing until it is asked again,
   *  which updateCheckDue makes happen at once.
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
    const aboutThisCopy = check.installed === helper.release;
    // A helper from before `versioned` does not say. Its own refusal does:
    // a copy that reports "dev" or "unknown" refuses to update because it
    // has no version (absh/update.py refuse_reason), and those two names are
    // the helper's markers for that, not versions to order. A copy refused
    // for another reason - a folder it cannot write - still has a version.
    const versioned = typeof check.versioned === "boolean" ? check.versioned
      : !(s.refused && (helper.release === "dev" || helper.release === "unknown"));
    if (aboutThisCopy && !versioned) return { ...s, kind: "unversioned" };
    // An answer cached by the previous extension has `latest` but no
    // `newer`: that version worked the ordering out itself. Read as "not
    // newer" it would say "Up to date." with an update waiting, so it counts
    // as no answer until the helper is asked again.
    if (!aboutThisCopy || !s.latest || typeof check.newer !== "boolean") {
      return { ...s, kind: s.error ? "failed" : "unchecked" };
    }
    if (check.newer) {
      return { ...s, kind: "available", canUpdate: !s.refused && !s.releaseRefused };
    }
    return { ...s, kind: "current", ahead: !!check.ahead };
  }

  /** What the page says about the helper's own Python environment
   *  (absh/runtime.py), from the ping answer's `env`, or null when there is
   *  nothing to say: a helper too old to report one, a checkout (release
   *  "dev", whose packages are the developer's business), or one running in
   *  its ready environment.
   *
   *  Without it the helper still copies books, but nothing can check a
   *  release's signature, so it will not update, and the API key stays in
   *  the config file. So a failed environment is an error on the Helper
   *  row - not "ready" - and one being built, or built but not in use yet,
   *  a warning.
   *
   *  level: warn | err; short: for the row's summary; detail: a sentence;
   *  ready: whether the page counts the helper as ready meanwhile - only
   *  while the environment is being set up, which takes a minute or two. */
  function envState(helper) {
    const env = helper && helper.ok && helper.env;
    if (!env || typeof env !== "object") return null;
    if (helper.release === "dev") return null;
    // Whether the helper can check signatures anyway (a Python that has
    // PyNaCl of its own) is its own to say, in updateRefused.
    const why = /check a release's signature/.test(helper.updateRefused || "")
      ? "Until then, the helper can't check a release's signature, so it won't install updates."
      : "";
    const join = (...parts) => parts.filter(Boolean).join(" ");
    switch (env.state) {
      case "ready":
        if (env.active) return null;
        return { level: "warn", short: "restart the browser", ready: !why,
                 detail: join("Restart the browser to finish setting up the helper: its",
                              "Python environment is ready, but the helper that is",
                              "running started before it was.", why) };
      case "building":
        return { level: "warn", short: "setting up", ready: true,
                 detail: join("The helper is setting up its Python environment. This takes",
                              "a minute or two.", why) };
      case "failed":
        return { level: why ? "err" : "warn", short: "setup failed", ready: !why,
                 detail: join("The helper's Python environment couldn't be set up" +
                              (env.reason ? `: ${env.reason}.` : "."),
                              why.replace(/^Until then,/, "Without it,"),
                              "Run install.py from the latest release again to set it up.") };
      default:
        // "missing" with a reason is a copy with no requirements file, which
        // has no environment to set up.
        if (env.reason) return null;
        return { level: "warn", short: "not set up", ready: !why,
                 detail: join("The helper's Python environment isn't set up yet.", why,
                              "It is set up when the helper starts, or by running",
                              "install.py from the latest release again.") };
    }
  }

  // The shape of a release the helper reports, as absh/releases.py's
  // _SEMVER matches it. Only the shape: which release is newer is the
  // helper's to say.
  const RELEASE_SHAPE = /^v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$/;

  /** Whether an update took, from the release a fresh helper reports
   *  afterwards (`now`) and the one the update replaced (`from`). A
   *  different release is the new one, so no ordering is needed; but it has
   *  to be a release - "unknown", when the new files' stamp could not be
   *  read, differs from `from` without saying what is running. */
  function updateLanded(now, from) {
    const v = String(now == null ? "" : now).trim();
    return RELEASE_SHAPE.test(v) && v !== from;
  }

  /** What a failed update check keeps of the answer before it. A failed
   *  check is no evidence that an update found yesterday has gone away, so
   *  the last answer stays - but only one about the same copy, since the
   *  helper's `newer` was about the copy it was asked from, and only one
   *  that has a `newer` at all: an answer cached by the previous extension
   *  has none, and carried forward it would read as "Up to date." */
  function keptCheck(previous, installed) {
    if (!previous || previous.installed !== installed) return {};
    if (typeof previous.newer !== "boolean") return {};
    return previous;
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
                formatBytes, countOf, badgeCount, checkSummary, roomNeeded, storagePlan, serverTooOld, updateCheckDue,
                updateState, envState, keptCheck, updateLanded, UPDATE_CHECK_EVERY, UPDATE_RETRY_AFTER, FOLDER_MODE_ENDED, folderLeftovers, within };
  root.ABSH = lib;
  if (typeof module !== "undefined" && module.exports) module.exports = lib;
})(typeof globalThis !== "undefined" ? globalThis : self);
