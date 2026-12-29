import { describe, it, expect, beforeAll } from "vitest";
import { readFileSync } from "node:fs";
import { resolve, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const here = dirname(fileURLToPath(import.meta.url));
let ABSH;

beforeAll(() => {
  // lib.js is a classic script; run it in a sandbox and grab the export.
  const code = readFileSync(resolve(here, "../../extension/src/lib.js"), "utf8");
  // A bare vm context has the JS builtins but no web APIs; originPattern
  // parses with URL, so hand it in.
  const sandbox = { module: { exports: {} }, globalThis: {}, URL, Intl, setTimeout, clearTimeout };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox);
  ABSH = sandbox.module.exports;
});

describe("helperAbsent", () => {
  it("reads either browser's words for a helper never installed", () => {
    expect(ABSH.helperAbsent("No such native application io.github.abshelper")).toBe(true);
    expect(ABSH.helperAbsent("Specified native messaging host not found.")).toBe(true);
    expect(ABSH.helperAbsent("")).toBe(true);
  });
  it("tells an installed helper that fails apart from a missing one", () => {
    expect(ABSH.helperAbsent("An unexpected error occurred")).toBe(false);
    expect(ABSH.helperAbsent("Native host has exited.")).toBe(false);
  });
});

describe("helperDownload", () => {
  it("links a release build to the helper app in its own release", () => {
    const d = ABSH.helperDownload({ repo: "o/r", release: "v1.0.0-alpha.6" });
    expect(d.url).toBe("https://github.com/o/r/releases/download/v1.0.0-alpha.6/" +
                       "audiobookshelf-helper-app-1.0.0-alpha.6.zip");
    expect(d.page).toBe("https://github.com/o/r/releases/tag/v1.0.0-alpha.6");
    expect(d.label).toBe("Download the helper app 1.0.0-alpha.6");
  });
  it("links a local build, which is no release, to the list", () => {
    expect(ABSH.helperDownload({ repo: "o/r", release: null }))
      .toEqual({ url: "https://github.com/o/r/releases", label: "Download the helper app" });
    expect(ABSH.helperDownload(undefined).url)
      .toBe("https://github.com/dadatuputi/audiobookshelf-helper/releases");
  });
});

describe("baseUrl", () => {
  it("strips trailing slashes", () => {
    expect(ABSH.baseUrl("http://x:13378/")).toBe("http://x:13378");
    expect(ABSH.baseUrl("http://x:13378///")).toBe("http://x:13378");
  });
  it("leaves a clean url alone", () => {
    expect(ABSH.baseUrl("http://x:13378")).toBe("http://x:13378");
  });
  it("tolerates empty input", () => {
    expect(ABSH.baseUrl(undefined)).toBe("");
  });
});

describe("originPattern", () => {
  it("narrows to the configured origin, not every site", () => {
    expect(ABSH.originPattern("http://media.local:13378")).toBe("http://media.local:13378/*");
  });
  it("keeps https and the port", () => {
    expect(ABSH.originPattern("https://abs.example.com:8443/")).toBe("https://abs.example.com:8443/*");
  });
  it("drops any path", () => {
    expect(ABSH.originPattern("http://x:1/library/main")).toBe("http://x:1/*");
  });
  it("rejects a non-http scheme", () => {
    expect(() => ABSH.originPattern("file:///etc")).toThrow(/http/);
  });
  it("rejects junk", () => {
    expect(() => ABSH.originPattern("not a url")).toThrow();
  });
});

describe("staleGrants", () => {
  const held = ["http://a/*", "http://a:13378/*", "https://a/*", "*://a/*",
                "http://b/*", "*://*/*", "<all_urls>", "http://*.a/*"];
  it("gives back every grant for the old host, whatever its port", () => {
    expect(ABSH.staleGrants(held, "http://a:13378/abs", "https://b.example"))
      .toEqual(["http://a/*", "http://a:13378/*", "*://a/*"]);
  });
  it("keeps one the new server is covered by", () => {
    // http to https on the same host: *://a/* is what https://a runs on.
    expect(ABSH.staleGrants(held, "http://a", "https://a:8443"))
      .toEqual(["http://a/*", "http://a:13378/*"]);
    // A grant for one port does not cover another.
    expect(ABSH.staleGrants(["http://a:1/*", "http://a/*"], "http://a:1", "http://a:2"))
      .toEqual(["http://a:1/*"]);
  });
  it("matches hosts exactly, with IPv6 and case alike", () => {
    expect(ABSH.staleGrants(["http://[::1]/*", "http://[::1]:9/*", "http://aa/*"],
                            "http://[::1]:9", "http://x")).toEqual(["http://[::1]/*", "http://[::1]:9/*"]);
    expect(ABSH.staleGrants(["http://media.local/*"], "http://MEDIA.local", "")).toEqual(["http://media.local/*"]);
  });
  it("gives back nothing for an old URL that was never usable", () => {
    expect(ABSH.staleGrants(held, "", "http://a")).toEqual([]);
    expect(ABSH.staleGrants(held, "not a url", "http://a")).toEqual([]);
    expect(ABSH.staleGrants(undefined, "http://a", "http://b")).toEqual([]);
  });
});

describe("libraryPattern", () => {
  // Audiobookshelf is commonly reached through a reverse proxy that puts it
  // under a path. The browser URL then carries that prefix whether or not the
  // server itself is configured with a base path - and dropping it here
  // registered the content script for a URL that never matches, so the whole
  // in-page UI was silently absent with no error anywhere.
  it("keeps the path the server is reached under", () => {
    expect(ABSH.libraryPattern("https://h/audiobookshelf"))
      .toBe("https://h/audiobookshelf/library/*");
  });

  it("keeps it with a trailing slash too", () => {
    expect(ABSH.libraryPattern("https://h/audiobookshelf/"))
      .toBe("https://h/audiobookshelf/library/*");
  });

  it("handles more than one path segment", () => {
    expect(ABSH.libraryPattern("https://h/media/abs")).toBe("https://h/media/abs/library/*");
  });

  it("adds nothing when the server is at the root", () => {
    expect(ABSH.libraryPattern("http://h:13378")).toBe("http://h:13378/library/*");
  });


  it("scopes the content script to that server's library pages", () => {
    expect(ABSH.libraryPattern("http://media.local:13378/")).toBe("http://media.local:13378/library/*");
  });
});

describe("formatBytes", () => {
  it("keeps small numbers whole", () => expect(ABSH.formatBytes(512)).toBe("512B"));
  it("uses one decimal below ten units", () => expect(ABSH.formatBytes(1536)).toBe("1.5KB"));
  it("rounds larger values", () => expect(ABSH.formatBytes(120 * 1048576)).toBe("120MB"));
  it("handles zero and junk", () => {
    expect(ABSH.formatBytes(0)).toBe("0B");
    expect(ABSH.formatBytes(undefined)).toBe("0B");
  });
});

describe("serverTooOld", () => {
  // Audiobookshelf releases are plain major.minor.patch. The ordering is the
  // browser's own numeric collation, not a semver copy kept here.
  it("orders the numbers as numbers, not as text", () => {
    expect(ABSH.serverTooOld("2.25.1", "v2.26.0")).toBe(true);
    expect(ABSH.serverTooOld("2.9.0", "v2.26.0")).toBe(true);
    expect(ABSH.serverTooOld("2.26.0", "v2.26.0")).toBe(false);
    expect(ABSH.serverTooOld("2.100.0", "v2.26.0")).toBe(false);
    expect(ABSH.serverTooOld("10.0.0", "v2.26.0")).toBe(false);
    expect(ABSH.serverTooOld("v3.0.1", "v2.26.0")).toBe(false);
  });

  it("blocks nothing it cannot read", () => {
    // Saying "too old" wrongly would stop someone at the first step; saying
    // nothing only leaves the next check to fail.
    for (const odd of ["", null, undefined]) {
      expect(ABSH.serverTooOld(odd, "v2.26.0")).toBe(false);
      expect(ABSH.serverTooOld("2.0.0", odd)).toBe(false);
    }
  });
});

describe("badgeCount", () => {
  it("fits the toolbar badge: four characters at most", () => {
    expect(ABSH.badgeCount(25)).toBe("25");
    expect(ABSH.badgeCount(0)).toBe("0");
    expect(ABSH.badgeCount(999)).toBe("999");
    expect(ABSH.badgeCount(1000)).toBe("999+");
    expect(ABSH.badgeCount(-1)).toBe("0");
  });
});

describe("formatBytes", () => {
  it("puts a space before the unit only when asked", () => {
    expect(ABSH.formatBytes(1536)).toBe("1.5KB");
    expect(ABSH.formatBytes(1536, true)).toBe("1.5 KB");
    expect(ABSH.formatBytes(0, true)).toBe("0 B");
  });
  it("groups the digits of a large number", () => {
    expect(ABSH.formatBytes(1023 * 1048576)).toBe("1,023MB");
    expect(ABSH.formatBytes(5 * 1073741824, true)).toBe("5.0 GB");
  });
});

describe("countOf", () => {
  it("picks the word for the number and groups its digits", () => {
    expect(ABSH.countOf(1, "book", "books")).toBe("1 book");
    expect(ABSH.countOf(0, "book", "books")).toBe("0 books");
    expect(ABSH.countOf(2, "book is", "books are")).toBe("2 books are");
    expect(ABSH.countOf(5000, "book", "books")).toBe("5,000 books");
    expect(ABSH.countOf(undefined, "file", "files")).toBe("0 files");
  });
});

describe("checkSummary", () => {
  it("says how many books a forced copy checked, changed and wrote", () => {
    const items = [{ wrote: 0 }, { wrote: 1024 * 1024 }, { wrote: 0.2 * 1024 * 1024 }, {}];
    expect(ABSH.checkSummary(items)).toBe("4 checked, 2 changed, 1.2 MB written");
    expect(ABSH.checkSummary([{ wrote: 0 }])).toBe("1 checked, 0 changed, 0 B written");
  });
});

describe("updateCheckDue", () => {
  // Written out rather than read from ABSH, which loads in beforeAll - after
  // this body runs - and because the numbers are the decision under test.
  const DAY = 24 * 60 * 60 * 1000;
  const HOUR = 60 * 60 * 1000;
  const now = 1_800_000_000_000;
  const ok = (age, over = {}) => ({ checkedAt: now - age, installed: "1.0.0-alpha.1",
                                    latest: "v1.0.0-alpha.2", error: "", ...over });

  it("checks when there is no answer yet", () => {
    expect(ABSH.updateCheckDue(null, "1.0.0-alpha.1", now)).toBe(true);
    expect(ABSH.updateCheckDue({}, "1.0.0-alpha.1", now)).toBe(true);
  });

  it("asks GitHub at most about once a day on its own", () => {
    expect(ABSH.UPDATE_CHECK_EVERY).toBe(DAY);
    expect(ABSH.UPDATE_RETRY_AFTER).toBe(HOUR);
    expect(ABSH.updateCheckDue(ok(DAY - 1), "1.0.0-alpha.1", now)).toBe(false);
    expect(ABSH.updateCheckDue(ok(DAY), "1.0.0-alpha.1", now)).toBe(true);
  });

  it("always checks when the user asks", () => {
    expect(ABSH.updateCheckDue(ok(1000), "1.0.0-alpha.1", now, true)).toBe(true);
  });

  it("tries a failed check again within the hour, not the day", () => {
    const failed = ok(HOUR - 1, { error: "could not reach the release feed" });
    expect(ABSH.updateCheckDue(failed, "1.0.0-alpha.1", now)).toBe(false);
    expect(ABSH.updateCheckDue({ ...failed, checkedAt: now - HOUR },
                               "1.0.0-alpha.1", now)).toBe(true);
  });

  it("checks again once the helper is a different one", () => {
    // Updated from here or from the command line: the answer was about the
    // copy that is no longer there.
    expect(ABSH.updateCheckDue(ok(1000), "1.0.0-alpha.2", now)).toBe(true);
  });

  it("checks again once the extension is a different one", () => {
    // A new extension came from a new release, which a check made by the
    // old one, before that release, cannot have seen.
    const asked = ok(1000, { extension: "v1.0.0-beta.2" });
    expect(ABSH.updateCheckDue(asked, "1.0.0-alpha.1", now, false, "v1.0.0-beta.2")).toBe(false);
    expect(ABSH.updateCheckDue(asked, "1.0.0-alpha.1", now, false, "v1.0.0-beta.4")).toBe(true);
    // Cached before the extension said which one it was.
    expect(ABSH.updateCheckDue(ok(1000), "1.0.0-alpha.1", now, false, "v1.0.0-beta.4")).toBe(true);
  });

  it("does not trust an answer from the future", () => {
    expect(ABSH.updateCheckDue(ok(-DAY), "1.0.0-alpha.1", now)).toBe(true);
  });
});

describe("envState", () => {
  const NO_VERIFIER = "this copy cannot check a release's signature yet, so it will not " +
                      "install one: ...";
  const helper = (env, over = {}) => ({ ok: true, release: "1.0.0-beta.9", env,
                                        updateRefused: NO_VERIFIER, ...over });

  it("says nothing for a helper running in its ready environment", () => {
    expect(ABSH.envState(helper({ state: "ready", active: true }))).toBeNull();
  });

  it("says nothing for a helper too old to report one, or a checkout", () => {
    expect(ABSH.envState(helper(undefined))).toBeNull();
    expect(ABSH.envState(helper({ state: "missing" }, { release: "dev" }))).toBeNull();
    expect(ABSH.envState({ ok: false, error: "gone" })).toBeNull();
  });

  it("a failed environment is an error, with the helper's reason", () => {
    const e = ABSH.envState(helper({ state: "failed", active: false,
      reason: "python -c import nacl.signing, keyring took longer than 2 minutes" }));
    expect(e.level).toBe("err");
    expect(e.short).toBe("setup failed");
    expect(e.detail).toMatch(/took longer than 2 minutes/);
    expect(e.detail).toMatch(/Without it, the helper can't check/);
    expect(e.ready).toBe(false);
    expect(e.detail).toMatch(/install\.py/);
  });

  it("a failed environment is only a warning where signatures are checked anyway", () => {
    const e = ABSH.envState(helper({ state: "failed", reason: "no network" },
                                   { updateRefused: null }));
    expect(e.level).toBe("warn");
    expect(e.detail).not.toMatch(/won't install updates/);
  });

  it("a copy with no requirements file has no environment to speak of", () => {
    expect(ABSH.envState(helper({ state: "missing",
      reason: "this copy has no absh/requirements.txt" }))).toBeNull();
  });

  it("one being built, missing, or not in use yet is a warning", () => {
    expect(ABSH.envState(helper({ state: "building" }))).toMatchObject(
      { level: "warn", short: "setting up" });
    expect(ABSH.envState(helper({ state: "missing" }))).toMatchObject(
      { level: "warn", short: "not set up" });
    const restart = ABSH.envState(helper({ state: "ready", active: false }));
    expect(restart).toMatchObject({ level: "warn", short: "restart the browser" });
    expect(restart.detail).toMatch(/^Restart the browser/);
    // Not counted as ready while updates can't be checked; setting up is,
    // for the minute or two it takes.
    expect(restart.ready).toBe(false);
    expect(ABSH.envState(helper({ state: "missing" })).ready).toBe(false);
    expect(ABSH.envState(helper({ state: "building" })).ready).toBe(true);
  });
});

describe("updateState", () => {
  const helper = (over = {}) => ({ ok: true, release: "1.0.0-alpha.1",
                                   updateRefused: null, ...over });
  // The cached update-check answer: the helper's own ordering of latest
  // against the copy it was asked about.
  const check = (over = {}) => ({ checkedAt: 1, installed: "1.0.0-alpha.1",
                                  latest: "v1.0.0-alpha.2", prerelease: true,
                                  newer: true, ahead: false, versioned: true,
                                  error: "", ...over });

  it("offers a newer release to a copy that can take it", () => {
    const s = ABSH.updateState(helper(), check());
    expect(s.kind).toBe("available");
    expect(s.canUpdate).toBe(true);
    expect(s.latest).toBe("v1.0.0-alpha.2");
  });

  it("names the release but offers no button when the copy cannot update", () => {
    const s = ABSH.updateState(helper({ updateRefused: "/opt/absh is not writable by you" }),
                               check());
    expect(s.kind).toBe("available");
    expect(s.canUpdate).toBe(false);
    expect(s.refused).toMatch(/not writable/);
  });

  it("offers no button for a release this copy would refuse", () => {
    // Unsigned, or not signed by a key this copy pins: the updater would say
    // no, so the page says why instead of offering the click.
    const s = ABSH.updateState(helper(), check({
      releaseRefused: "release v1.0.0-alpha.2 is not signed" }));
    expect(s.kind).toBe("available");
    expect(s.canUpdate).toBe(false);
    expect(s.releaseRefused).toMatch(/not signed/);
  });

  it("a copy that pins no signing key cannot update, whatever is out", () => {
    const why = "this copy pins no release-signing key, so it cannot tell a genuine " +
                "release from a forged one and will not install any.";
    const s = ABSH.updateState(helper({ updateRefused: why }), check());
    expect(s.canUpdate).toBe(false);
    expect(s.refused).toBe(why);
  });

  it("takes 'newer' and 'ahead' from the helper's answer", () => {
    expect(ABSH.updateState(helper(), check({ newer: false })).kind).toBe("current");
    const s = ABSH.updateState(helper(), check({ newer: false, ahead: true,
                                                 latest: "v0.9.0" }));
    expect(s.kind).toBe("current");
    expect(s.ahead).toBe(true);
  });

  it("an answer about another copy says nothing about this one", () => {
    // Just updated: the cache still names alpha.2 as newer than alpha.1, and
    // alpha.2 is now what is installed. A check is due, and until it comes
    // back there is nothing to offer.
    const s = ABSH.updateState(helper({ release: "1.0.0-alpha.2" }), check());
    expect(s.kind).toBe("unchecked");
    expect(ABSH.updateState(helper({ release: "1.0.0-alpha.2" }),
                            check({ error: "offline" })).kind).toBe("failed");
  });

  it("a checkout is neither behind nor current", () => {
    const s = ABSH.updateState(helper({ release: "dev", updateRefused: "a git checkout" }),
                               check({ installed: "dev", newer: false, versioned: false }));
    expect(s.kind).toBe("unversioned");
    expect(s.refused).toBe("a git checkout");
    expect(s.latest).toBe("v1.0.0-alpha.2");
  });

  it("a checkout whose check failed is still a checkout", () => {
    const s = ABSH.updateState(helper({ release: "dev" }),
                               { checkedAt: 1, installed: "dev", versioned: false,
                                 error: "offline" });
    expect(s.kind).toBe("unversioned");
  });

  it("a checkout running a helper from before 'versioned' is still a checkout", () => {
    // That helper sends no `versioned`, and its `newer` for "dev" is false,
    // which on its own would read as "Up to date."
    const why = "this copy reports itself as \"dev\", so there is no version to update from";
    const s = ABSH.updateState(helper({ release: "dev", updateRefused: why }),
                               check({ installed: "dev", newer: false, versioned: undefined }));
    expect(s.kind).toBe("unversioned");
    expect(ABSH.updateState(helper({ release: "unknown", updateRefused: why }),
                            { checkedAt: 1, installed: "unknown", error: "offline" }).kind)
      .toBe("unversioned");
  });

  it("a release from before 'versioned' that cannot update itself is still current", () => {
    // Refused for another reason - a folder it cannot write - but it has a
    // version, so the helper's `newer` means what it says.
    const s = ABSH.updateState(helper({ updateRefused: "/opt/absh is not writable by you" }),
                               check({ newer: false, versioned: undefined }));
    expect(s.kind).toBe("current");
  });

  it("a failed check keeps whatever it knew before", () => {
    expect(ABSH.updateState(helper(), check({ error: "offline" })).kind).toBe("available");
    expect(ABSH.updateState(helper(), check({ latest: "", error: "offline" })).kind)
      .toBe("failed");
  });

  it("an answer cached by the previous extension says nothing about an update", () => {
    // The previous version worked the ordering out itself and cached only
    // latest, so its answer has no `newer`. Read as "not newer" it would say
    // "Up to date." while an update was waiting.
    const old = { checkedAt: 1, installed: "1.0.0-alpha.1",
                  latest: "v1.0.0-alpha.2", prerelease: true, error: "" };
    expect(ABSH.updateState(helper(), old).kind).toBe("unchecked");
    expect(ABSH.updateState(helper(), { ...old, error: "offline" }).kind).toBe("failed");
  });

  it("a helper older than in-browser updates says so", () => {
    expect(ABSH.updateState(helper(), { unsupported: true }).kind).toBe("unsupported");
  });

  it("an unreachable helper is its own state", () => {
    expect(ABSH.updateState({ ok: false, error: "not found" }, null))
      .toEqual({ kind: "unreachable", error: "not found" });
  });
});

describe("updateLanded", () => {
  it("a release other than the one updated from is the new version", () => {
    expect(ABSH.updateLanded("1.0.0-alpha.2", "1.0.0-alpha.1")).toBe(true);
    expect(ABSH.updateLanded("v1.0.0", "v1.0.0-rc.1")).toBe(true);
  });

  it("the same release means the old helper is still running", () => {
    expect(ABSH.updateLanded("1.0.0-alpha.1", "1.0.0-alpha.1")).toBe(false);
  });

  it("a helper with no version to report is no proof the update took", () => {
    // The new files' version stamp could not be read: "unknown" differs from
    // `from`, but says nothing about which version is running.
    expect(ABSH.updateLanded("unknown", "1.0.0-alpha.1")).toBe(false);
    expect(ABSH.updateLanded("dev", "1.0.0-alpha.1")).toBe(false);
    expect(ABSH.updateLanded("", "1.0.0-alpha.1")).toBe(false);
    expect(ABSH.updateLanded(undefined, "1.0.0-alpha.1")).toBe(false);
  });
});

describe("keptCheck", () => {
  const answer = (over = {}) => ({ checkedAt: 1, installed: "1.0.0-alpha.1",
                                   latest: "v1.0.0-alpha.2", newer: true,
                                   ahead: false, versioned: true, ...over });

  it("keeps the last answer about the same copy", () => {
    expect(ABSH.keptCheck(answer(), "1.0.0-alpha.1")).toEqual(answer());
  });

  it("drops an answer about another copy", () => {
    expect(ABSH.keptCheck(answer(), "1.0.0-alpha.2")).toEqual({});
  });

  it("drops an answer cached by the previous extension, which has no 'newer'", () => {
    const old = answer();
    delete old.newer;
    expect(ABSH.keptCheck(old, "1.0.0-alpha.1")).toEqual({});
  });

  it("copes with nothing cached", () => {
    expect(ABSH.keptCheck(null, "1.0.0-alpha.1")).toEqual({});
  });
});

describe("slowPlayerHint", () => {
  const slow = [{ name: "SANSA", slow: true }];
  it("on a Mac, names the removable-volume prompt", () => {
    expect(ABSH.slowPlayerHint(slow, "MacIntel")).toMatch(/removable volume, click Allow/);
  });
  it("says nothing when every player answered", () => {
    expect(ABSH.slowPlayerHint([{ name: "SANSA" }], "MacIntel")).toBe("");
  });
  it("says nothing off a Mac, where there is no such prompt", () => {
    expect(ABSH.slowPlayerHint(slow, "Linux x86_64")).toBe("");
    expect(ABSH.slowPlayerHint(slow, "Win32")).toBe("");
  });
  it("copes with nothing", () => {
    expect(ABSH.slowPlayerHint(null, undefined)).toBe("");
  });
});

describe("sandboxHelp", () => {
  it("on Linux, links the README of this build's own release", () => {
    const h = ABSH.sandboxHelp("Linux x86_64", { repo: "o/r", release: "v1.0.0-alpha.9" });
    expect(h.url).toBe("https://github.com/o/r/blob/v1.0.0-alpha.9/README.md#sandboxed-browsers-on-linux");
    expect(h.label).toMatch(/Snap or Flatpak/);
  });
  it("a local build, which is no release, links main", () => {
    expect(ABSH.sandboxHelp("Linux x86_64", {}).url).toMatch(/\/blob\/main\/README\.md#/);
  });
  it("says nothing elsewhere", () => {
    for (const p of ["MacIntel", "Win32", "Linux armv8l Android", "", undefined]) {
      expect(ABSH.sandboxHelp(p, {})).toBeNull();
    }
  });
});

describe("roomNeeded", () => {
  it("takes a book's whole size when it is not on the player", () => {
    expect(ABSH.roomNeeded(500)).toBe(500);
    expect(ABSH.roomNeeded(500, null)).toBe(500);
  });
  it("takes only the growth of one written over in place", () => {
    expect(ABSH.roomNeeded(500, 450)).toBe(50);
    expect(ABSH.roomNeeded(500, 500)).toBe(0);
    // Shrinking gives room back, but is never counted as room to spare.
    expect(ABSH.roomNeeded(400, 500)).toBe(0);
  });
});

describe("storagePlan", () => {
  const GB = 2 ** 30;
  it("is nothing when the drive's size is unknown", () => {
    expect(ABSH.storagePlan({}, 0, 0)).toBe(null);
    expect(ABSH.storagePlan({ free: GB }, 0, 0)).toBe(null);
  });
  it("puts the queue and the ticked books on top of what is used", () => {
    const p = ABSH.storagePlan({ free: 10 * GB, total: 32 * GB }, 2 * GB, 3 * GB);
    expect(p.used).toBe(22 * GB);
    expect(p.after).toBe(5 * GB);
    expect(p.over).toBe(0);
  });
  it("says how much too much", () => {
    const p = ABSH.storagePlan({ free: 10 * GB, total: 32 * GB }, 4 * GB, 7 * GB);
    expect(p.over).toBe(GB);
  });
  it("gives room back for books ticked to remove", () => {
    const p = ABSH.storagePlan({ free: 10 * GB, total: 32 * GB }, 0, -4 * GB);
    expect(p.after).toBe(14 * GB);
  });
});

/* The API key goes to the helper only with a request that reaches the server. */
describe("helperSettings", () => {
  const saved = { absUrl: "https://abs.example", apiKey: "secret", devicePath: "/media/p",
                  subdir: "AUDIOBOOKS", libraryId: "lib1" };
  it("gives the server and key to requests that talk to the server", () => {
    for (const cmd of ["libraries", "folders", "group", "status", "pull", "push"]) {
      expect(ABSH.helperSettings(cmd, saved)).toMatchObject({ absUrl: saved.absUrl, apiKey: "secret" });
    }
  });
  it("keeps them from those that do not", () => {
    for (const cmd of ["ping", "devices", "remove", "watch", "update", "update-check", "config"]) {
      const s = ABSH.helperSettings(cmd, saved);
      expect(s).not.toHaveProperty("apiKey");
      expect(s).not.toHaveProperty("absUrl");
      expect(s.devicePath).toBe("/media/p");
    }
  });
  it("a ping still counts the server and key the extension holds as set", () => {
    const reply = { configured: false, missing: ["absUrl (your Audiobookshelf URL)",
                                                  "apiKey (Settings -> API Keys)"] };
    expect(ABSH.pingConfigured(reply, saved)).toMatchObject({ configured: true, missing: [] });
    const none = ABSH.pingConfigured(reply, { ...saved, apiKey: "" });
    expect(none).toMatchObject({ configured: false, missing: ["apiKey (Settings -> API Keys)"] });
    const player = ABSH.pingConfigured({ configured: false, missing: ["devicePath (where the player mounts)"] }, saved);
    expect(player.configured).toBe(false);
  });
});

describe("joinParts", () => {
  /* What absh/host.py write_reply sends for a reply over the browser's 1 MB
   * limit: slices of its JSON text, then a done that counts them. */
  const split = (obj, size) => {
    const text = JSON.stringify(obj);
    const parts = [];
    for (let i = 0; i < text.length; i += size) parts.push(text.slice(i, i + size));
    return parts;
  };

  it("puts a 5,000-book shelf back together", () => {
    const reply = { ok: true, event: "done", rid: 3,
                    serverOnly: Array.from({ length: 5000 }, (_, i) => ({ id: `li_${i}`, title: `A Reasonably Long Book Title "${i}" \\ é`, author: "Firstname Lastname, Other Author", narrator: "Some Narrator, Another Narrator" })) };
    const parts = split(reply, 262144);
    expect(parts.length).toBeGreaterThan(1);
    expect(ABSH.joinParts(parts, { event: "done", rid: 3, parts: parts.length })).toEqual(reply);
  });

  it("refuses a count that does not match what arrived", () => {
    const parts = split({ ok: true, event: "done", rid: 1 }, 4);
    expect(() => ABSH.joinParts(parts.slice(1), { event: "done", rid: 1, parts: parts.length }))
      .toThrow(/parts/);
  });

  it("refuses parts that do not make a reply to the same request", () => {
    expect(() => ABSH.joinParts(['{"ok": tr'], { event: "done", rid: 1, parts: 1 })).toThrow();
    const other = split({ ok: true, event: "done", rid: 2 }, 5);
    expect(() => ABSH.joinParts(other, { event: "done", rid: 1, parts: other.length }))
      .toThrow(/request/);
    expect(() => ABSH.joinParts(["[1]"], { event: "done", rid: 1, parts: 1 })).toThrow();
  });
});

describe("keyInClear", () => {
  // Plain http to anything but this computer puts the API key on the network
  // unencrypted. Allowed - a server on the home network is common - but said.
  it("is true for http to another machine", () => {
    for (const u of ["http://media.local:13378", "http://192.168.1.20/abs",
                     "http://abs.example.com", "HTTP://Media.Local"]) {
      expect(ABSH.keyInClear(u), u).toBe(true);
    }
  });

  it("is false for https, and for http that never leaves this computer", () => {
    for (const u of ["https://abs.example.com", "http://localhost:13378",
                     "http://abs.localhost", "http://127.0.0.1:13378/abs",
                     "http://127.8.9.10", "http://[::1]:13378"]) {
      expect(ABSH.keyInClear(u), u).toBe(false);
    }
  });

  it("is false for what is not a server URL at all", () => {
    for (const u of ["", "media.local", "ftp://media.local"]) {
      expect(ABSH.keyInClear(u), u).toBe(false);
    }
  });
});

describe("scriptPattern", () => {
  // Host permissions are per origin, but the in-page UI only needs the pages
  // Audiobookshelf itself serves: a server under a path gets that path.
  it("keeps the path the server is reached under", () => {
    expect(ABSH.scriptPattern("https://h/audiobookshelf/")).toBe("https://h/audiobookshelf/*");
    expect(ABSH.scriptPattern("https://h/media/abs")).toBe("https://h/media/abs/*");
  });

  it("is the whole origin for a server at the root", () => {
    expect(ABSH.scriptPattern("http://h:13378")).toBe("http://h:13378/*");
    expect(ABSH.scriptPattern("http://h:13378/")).toBe("http://h:13378/*");
  });

  it("refuses what is not http or https", () => {
    expect(() => ABSH.scriptPattern("file:///x")).toThrow();
  });
});

describe("folderLeftovers", () => {
  // What the last version with Chrome's folder mode left in storage, and
  // whether its IndexedDB held a chosen folder's handle.
  const job = (id, op, target) => ({ id, op, player: "P", items: [{ ref: `r${id}` }], target });
  const saved = (...queue) => ({ queue, batch: null, paused: null });

  it("says nothing to a Chrome install that only ever opened the empty database", () => {
    // Every ping of the old version opened absh-folder, chosen folder or not.
    const r = ABSH.folderLeftovers({}, false);
    expect(r.used).toBe(false);
    expect(r.jobsSaved).toBeUndefined();
  });

  it("counts a stored folder, folder-only settings and folder history as use", () => {
    expect(ABSH.folderLeftovers({}, true).used).toBe(true);
    expect(ABSH.folderLeftovers({ folderMode: "always" }, false).used).toBe(true);
    expect(ABSH.folderLeftovers({ folderActions: ["2026-12-01 remove A.m4a"] }, false).used).toBe(true);
    // Unticked again, or an empty history, is no sign it was used.
    expect(ABSH.folderLeftovers({ folderMode: "auto", folderActions: [] }, false).used).toBe(false);
  });

  it("keeps a helper user's queue that the old version stamped with the folder", () => {
    // The old targetNow() stamped every job once a folder had been chosen,
    // even when the helper did the copy. With a device path the job names
    // the helper's player, which is where the old version sent it too.
    const q = saved(job(1, "pull", { devicePath: "/media/CLIP", subdir: "AUDIOBOOKS", folder: "s1" }),
                    job(2, "remove", { devicePath: "E:\\", subdir: "", folder: "" }));
    const r = ABSH.folderLeftovers({ jobsSaved: q }, true);
    expect(r.jobsSaved.queue.map((j) => j.id)).toEqual([1, 2]);
    expect(r.jobsSaved.queue[0].target).toEqual({ devicePath: "/media/CLIP", subdir: "AUDIOBOOKS" });
    expect(r.jobsSaved.queue[1].target).toEqual({ devicePath: "E:\\", subdir: "" });
  });

  it("drops only what could not run without folder mode", () => {
    const q = { ...saved(
      // No device path: only the folder ever said where this one goes.
      job(1, "remove", { devicePath: "", subdir: "AUDIOBOOKS", folder: "s1" }),
      job(2, "pull", { devicePath: "/media/CLIP", subdir: "AUDIOBOOKS" }),
      // Never stamped: queued before any folder was chosen.
      job(3, "pull", { devicePath: "", subdir: "" }),
      job(4, "pull")), paused: { why: "folder", player: "P" } };
    const r = ABSH.folderLeftovers({ jobsSaved: q }, true);
    expect(r.jobsSaved.queue.map((j) => j.id)).toEqual([2, 3, 4]);
    expect(r.jobsSaved.paused).toEqual({ why: "player", player: "P" });
    expect(r.used).toBe(true);
  });

  it("drops every folder job when folder mode was ticked to always be used", () => {
    // Then the old version sent them to the folder whatever the helper
    // said, and the device path may name another player entirely.
    const q = saved(job(1, "remove", { devicePath: "/media/OTHER", subdir: "", folder: "s1" }),
                    job(2, "pull", { devicePath: "/media/CLIP", subdir: "" }));
    const r = ABSH.folderLeftovers({ folderMode: "always", jobsSaved: q }, true);
    expect(r.jobsSaved.queue.map((j) => j.id)).toEqual([2]);
  });

  it("clears the saved run when nothing in it is left, and leaves one with nothing to change", () => {
    const gone = ABSH.folderLeftovers(
      { jobsSaved: saved(job(1, "pull", { devicePath: "", subdir: "", folder: "s1" })) }, false);
    expect(gone.jobsSaved).toBeNull();
    expect(gone.used).toBe(true);
    const same = ABSH.folderLeftovers(
      { jobsSaved: saved(job(1, "pull", { devicePath: "/media/CLIP", subdir: "" })) }, false);
    expect(same.jobsSaved).toBeUndefined();
    expect(same.used).toBe(false);
  });
});

describe("within", () => {
  it("gives the answer when it comes in time", async () => {
    await expect(ABSH.within(Promise.resolve(7), 1000)).resolves.toBe(7);
  });

  it("stops waiting for one that never settles", async () => {
    // A hung indexedDB.databases() must not hold back every request.
    const t0 = Date.now();
    await expect(ABSH.within(new Promise(() => {}), 50, "late")).resolves.toBe("late");
    expect(Date.now() - t0).toBeLessThan(1000);
  });

  it("gives the fallback for one that fails", async () => {
    await expect(ABSH.within(Promise.reject(new Error("x")), 1000, "no")).resolves.toBe("no");
  });
});
