/* The whole loop, in a real browser, against a real native host.
 *
 * Everything here was previously untested: the popup and options pages had
 * never been opened, the background message handlers had never run, and no
 * browser had ever spawned the native host. This drives all of it - options ->
 * grant -> pick a book -> sync -> see it on the device shelf -> delete it -
 * and asserts against the actual files on disk.
 *
 * Chromium only. Firefox cannot load an extension *and* register a native host
 * under Playwright; the Firefox load path is covered by content-script.spec.js.
 */
import { test, expect, chromium } from "@playwright/test";
import { createServer } from "node:http";
import {
  mkdtempSync, mkdirSync, writeFileSync, existsSync, readFileSync, readdirSync, statSync,
  copyFileSync, chmodSync, rmSync
} from "node:fs";
import { execFileSync } from "node:child_process";
import { tmpdir } from "node:os";
import { resolve, join, dirname, basename } from "node:path";
import { fileURLToPath } from "node:url";
import { createHash } from "node:crypto";

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, "../..");
const distChrome = resolve(root, "extension/dist/chrome");
const identity = JSON.parse(readFileSync(resolve(root, "extension/identity.json"), "utf8"));
const HOST_NAME = identity.hostName;

/* The id is derived from the pinned public key, so it is the same on every
 * machine - which is the only reason the host manifest can name it up front. */
const EXT_ID = chromeIdFromKey(identity.chromeKey);

function chromeIdFromKey(b64) {
  // Same mapping as extension/identity.py: sha256(key) -> first 32 hex -> a-p.
  const hex = createHash("sha256").update(Buffer.from(b64, "base64")).digest("hex").slice(0, 32);
  return [...hex].map((c) => String.fromCharCode(97 + parseInt(c, 16))).join("");
}

/* Some environments ship a prebuilt Chromium at a fixed path; CI installs the
 * revision Playwright expects and uses the channel instead. */
const LAUNCH = process.env.ABSH_CHROMIUM_PATH
  ? { executablePath: process.env.ABSH_CHROMIUM_PATH }
  : { channel: "chromium" };

/* The options page and the popup now ask the helper about updates, and the
 * helper asks GitHub. No test here should depend on GitHub, or spend its rate
 * limit, so the helper's release feed is a refused local port unless a test
 * stands one up. Chromium passes this on to the helper it spawns. */
process.env.ABSH_UPDATE_API = "http://127.0.0.1:9";

const BOOKS = [
  { id: "bk1", title: "Redwall", author: "Brian Jacques", relPath: "Brian Jacques/Redwall",
    narrator: "Brian Jacques, Full Cast", duration: 41400 },
  { id: "bk2", title: "Holes", author: "Louis Sachar", relPath: "Louis Sachar/Holes" }
];

// An 8x12 PNG, one colour: enough to be a cover.
const COVER_PNG = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAgAAAAMCAIAAADQ/GvKAAAAEklEQVR4nGPYYqOBFTGMSqAjAL8/aQEDZUf/AAAAAElFTkSuQmCC", "base64");

/** A stand-in Audiobookshelf. The helper now talks to this directly - the
 *  same client the CLI uses - so it needs the real endpoint surface. */
const UPLOADS = [];
/** Milliseconds to hold a book's download, by id. */
const DOWNLOAD_DELAY = {};
/** What the stub says it is on /status, which needs no sign-in. */
let ABS_VERSION = "2.37.1";
/** A size the stub reports for a book, by id, instead of its real 2048. */
const REPORTED_SIZE = {};

/* Audiobookshelf behind a reverse proxy at a subpath - the deployment that
 * broke the in-page UI. Everything the stub serves lives under it. */
const BASE = "/audiobookshelf";

function startAbs() {
  return new Promise((res) => {
    const srv = createServer((req, rep) => {
      const send = (obj) => {
        rep.writeHead(200, { "Content-Type": "application/json" });
        rep.end(JSON.stringify(obj));
      };
      // Audiobookshelf is very often reverse-proxied under a subpath. Serving
      // the stub at the root hid a bug that made the whole in-page UI silently
      // absent for anyone deployed that way, so the stub lives under one now.
      if (!req.url.startsWith(BASE)) { rep.writeHead(404); return rep.end("no"); }
      req.url = req.url.slice(BASE.length) || "/";

      if (req.method === "POST" && req.url.startsWith("/api/upload")) {
        const chunks = [];
        req.on("data", (c) => chunks.push(c));
        req.on("end", () => {
          const raw = Buffer.concat(chunks).toString("binary");
          const names = [...raw.matchAll(/filename="([^"]+)"/g)].map((m) => m[1]);
          const title = /name="title"\r\n\r\n([^\r]*)/.exec(raw);
          UPLOADS.push({ names, title: title && title[1] });
          send({ id: "li_new", ok: true });
        });
        return;
      }
      if (req.url === "/status") {
        return send({ app: "audiobookshelf", serverVersion: ABS_VERSION, isInit: true });
      }
      if (req.url.startsWith("/api/me")) return send({ username: "tester" });
      // Redwall has a cover; Holes has none, as a book can.
      const cover = /^\/api\/items\/([^/]+)\/cover/.exec(req.url);
      if (cover) {
        if (cover[1] !== "bk1") { rep.writeHead(404); return rep.end(); }
        rep.writeHead(200, { "Content-Type": "image/png" });
        return rep.end(COVER_PNG);
      }
      if (/\/api\/items\/[^/]+\/download/.test(req.url)) {
        const id = /\/api\/items\/([^/]+)\/download/.exec(req.url)[1];
        const book = BOOKS.find((b) => b.id === id);
        if (!book) { rep.writeHead(404); return rep.end("no"); }
        const tagged = m4aWithTags(book.title, book.author);
        const body = Buffer.concat([tagged, Buffer.alloc(2048 - tagged.length, 7)]);
        const go = () => {
          rep.writeHead(200, {
            "Content-Type": "audio/mp4",
            "Content-Disposition": `attachment; filename="${book.title}.m4b"`,
            "Content-Length": String(body.length),
          });
          rep.end(body);
        };
        // A slow download, for a test to pull the player out during.
        return DOWNLOAD_DELAY[id] ? setTimeout(go, DOWNLOAD_DELAY[id]) : go();
      }
      // What the real library page fetches. Returns a bare ARRAY of shelves,
      // each {id,label,type,entities,total} - not {results}. Verified against
      // Audiobookshelf 2.36.0.
      if (req.url.includes("/personalized")) {
        const entity = (b) => ({
          id: b.id, relPath: b.relPath, size: 2048,
          media: { numTracks: 1, metadata: { title: b.title, authorName: b.author } }
        });
        return send([
          { id: "recently-added", label: "Recently Added", type: "book",
            entities: [entity(BOOKS[0])], total: 1 },
          { id: "recent-series", label: "Recent Series", type: "book",
            entities: [entity(BOOKS[1])], total: 1 }
        ]);
      }
      if (req.url.startsWith("/api/libraries/libbig/items")) {
        // A library of 5,000 books: a shelf too big for one message from the
        // helper, which the browser would drop along with the connection.
        return send({
          results: Array.from({ length: 5000 }, (_, i) => ({
            id: `big_${i}`, relPath: `Author ${i}/Book ${i}`, size: 123456789,
            media: { numTracks: 12, duration: 45678.9,
                     metadata: { title: `A Reasonably Long Book Title, Number ${i}`,
                                 authorName: "Firstname Lastname, Other Author",
                                 narratorName: "Some Narrator, Another Narrator",
                                 seriesName: `A Series Name #${i % 7}` } }
          }))
        });
      }
      if (req.url.includes("/items")) {
        // A second library, which has only Holes.
        const books = req.url.startsWith("/api/libraries/lib2/") ? BOOKS.filter((b) => b.id === "bk2") : BOOKS;
        return send({
          results: books.map((b) => ({
            id: b.id, relPath: b.relPath, size: REPORTED_SIZE[b.id] || 2048,
            media: { numTracks: 1, duration: b.duration || 0,
                     metadata: { title: b.title, authorName: b.author,
                                 narratorName: b.narrator || "" } }
          }))
        });
      }
      if (req.url.startsWith("/api/libraries/")) {
        return send({ library: { id: "lib1", name: "Audiobooks",
                                 folders: [{ id: "fol1", fullPath: "/audiobooks" }] } });
      }
      if (req.url.startsWith("/api/libraries")) {
        return send({ libraries: [{ id: "lib1", name: "Audiobooks", mediaType: "book" }] });
      }
      // A collection of both books, and its page: the heading row the app
      // draws, which is where the one button goes.
      if (req.url.startsWith("/api/collections/")) {
        return send({ id: "col1", books: BOOKS.map((b) => ({ id: b.id })) });
      }
      if (req.url.startsWith("/collection/")) {
        rep.writeHead(200, { "Content-Type": "text/html" });
        return rep.end('<!doctype html><html><body><div id="page-wrapper"><div class="row">' +
                       '<h1>Both</h1><button>Play All</button></div></div></body></html>');
      }
      // A book's page: Play, and the row it sits in, which is where ours go.
      if (req.url.startsWith("/item/")) {
        rep.writeHead(200, { "Content-Type": "text/html" });
        return rep.end('<!doctype html><html><body><div class="row">' +
                       '<button class="abs-btn bg-success">Play</button></div></body></html>');
      }
      if (req.url.startsWith("/library/")) {
        rep.writeHead(200, { "Content-Type": "text/html" });
        // The page fetches its own items, as Audiobookshelf does. That call is
        // the only source of item ids - the DOM never carries them - so a stub
        // that skipped it could never produce a badge, which is why the badge
        // path went uncovered for so long.
        const card = (b) =>
          `<div id="book-card-0"><img alt="${b.title}, Cover" src="${BASE}/placeholder.jpg"></div>`;
        return rep.end('<!doctype html><html><body><div id="app">' +
                       '<div id="toolbar" role="toolbar"></div>' +
                       // Two shelves, each with its own #book-card-0. Card ids
                       // are not unique on a real page; anything that maps a
                       // card by index is wrong here, which is the point.
                       `<div class="shelf">${card(BOOKS[0])}</div>` +
                       `<div class="shelf">${card(BOOKS[1])}</div>` +
                       '</div><script>' +
                       `fetch(${JSON.stringify(BASE)} + "/api/libraries/lib1/personalized")` +
                       '.then(r => r.json());' +
                       '</script></body></html>');
      }
      rep.writeHead(404); rep.end("no");
    });
    srv.listen(0, "127.0.0.1", () => res({ srv, port: srv.address().port }));
  });
}

/** Profile with our real native host registered for this extension id.
 *
 * `grantOrigin` stands in for the user having pressed Grant access in an
 * earlier session: headless Chromium draws no permission bubble, so
 * permissions.request() never resolves there and the grant has to be seeded.
 * The un-granted first-run state is covered by its own context below.
 */
function makeProfile(grantOrigin, hostPath = resolve(root, "native/absh_host.py")) {
  const profile = mkdtempSync(join(tmpdir(), "absh-e2e-"));
  // Chromium looks under the user-data-dir, not ~/.config, when one is given.
  const dir = join(profile, "NativeMessagingHosts");
  mkdirSync(dir, { recursive: true });
  writeFileSync(join(dir, `${HOST_NAME}.json`), JSON.stringify({
    name: HOST_NAME,
    description: "Audiobookshelf Helper native host (test)",
    path: hostPath,
    type: "stdio",
    allowed_origins: [`chrome-extension://${EXT_ID}/`]
  }, null, 2));

  if (grantOrigin) {
    const pref = join(profile, "Default");
    mkdirSync(pref, { recursive: true });
    const perms = { api: [], explicit_host: [].concat(grantOrigin),
                    manifest_permissions: [], scriptable_host: [] };
    writeFileSync(join(pref, "Preferences"), JSON.stringify({
      extensions: { settings: { [EXT_ID]: {
        granted_permissions: perms, active_permissions: perms
      } } }
    }));
  }
  return profile;
}

async function launch(profile) {
  const ctx = await chromium.launchPersistentContext(profile, {
    ...LAUNCH,
    // Screenshots for the docs are taken at twice the pixels.
    ...(process.env.ABSH_SHOTS ? { deviceScaleFactor: 2 } : {}),
    headless: true,
    args: [`--disable-extensions-except=${distChrome}`, `--load-extension=${distChrome}`]
  });
  // Wait for the background service worker so the first message is not a race.
  if (!ctx.serviceWorkers().length) {
    await ctx.waitForEvent("serviceworker", { timeout: 30_000 });
  }
  return ctx;
}

async function configure(ctx, { absUrl, dev, lib }) {
  const page = await ctx.newPage();
  await page.goto(`chrome-extension://${EXT_ID}/options.html`);
  // The options page fills its fields from storage asynchronously; typing
  // before that resolves used to have the values overwritten, and Save then
  // stored an empty server URL. permState carries text in every branch once
  // that pass is done, so it is the signal that the page is ready.
  await page.waitForFunction(
    () => (document.getElementById("permState")?.textContent || "") !== "",
    null, { timeout: 15_000 });
  await page.fill("#absUrl", absUrl);
  await page.fill("#apiKey", "test-key");
  await page.click("#save");
  await expect(page.locator("#msg")).toContainText("Saved URL and API key");
  // The player is chosen in the popup now; the popup tests below drive that.
  // Setup only needs it set, so it goes straight into storage.
  await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), dev);
  return page;
}

/** The popup, after its first pass: the player strip has a name in it. */
async function popupPage(ctx) {
  const page = await ctx.newPage();
  await page.goto(`chrome-extension://${EXT_ID}/popup.html`);
  await expect(page.locator("#playerName")).not.toHaveText("", { timeout: 20_000 });
  return page;
}

const stored = (page, key) =>
  page.evaluate((k) => chrome.storage.local.get(k).then((s) => s[k]), key);

/** A real MP4 atom tree with a metadata block, so the helper can read tags. */
function m4aWithTags(title, author) {
  const atom = (name, payload) => {
    const head = Buffer.alloc(8);
    head.writeUInt32BE(payload.length + 8, 0);
    head.write(name, 4, "latin1");
    return Buffer.concat([head, payload]);
  };
  const data = (text) => {
    const b = Buffer.from(text, "utf8");
    const pre = Buffer.alloc(8);
    pre.writeUInt32BE(1, 0);
    return atom("data", Buffer.concat([pre, b]));
  };
  const ilst = Buffer.concat([atom("\xa9nam", data(title)), atom("aART", data(author))]);
  const meta = atom("meta", Buffer.concat([Buffer.alloc(4), atom("ilst", ilst)]));
  return Buffer.concat([atom("ftyp", Buffer.from("M4A ")),
                        atom("moov", atom("udta", meta))]);
}

function makeLibrary() {
  const base = mkdtempSync(join(tmpdir(), "absh-lib-"));
  const lib = join(base, "library");
  const dev = join(base, "device");
  mkdirSync(dev, { recursive: true });
  for (const b of BOOKS) {
    const d = join(lib, b.relPath);
    mkdirSync(d, { recursive: true });
    // Padded so the size assertion stays meaningful.
    const tagged = m4aWithTags(b.title, b.author);
    writeFileSync(join(d, `${b.title}.m4b`),
                  Buffer.concat([tagged, Buffer.alloc(2048 - tagged.length, 7)]));
  }
  return { lib, dev };
}

function deviceFiles(dev) {
  const d = join(dev, "AUDIOBOOKS");
  return existsSync(d) ? readdirSync(d).sort() : [];
}

test.describe("full loop in a real browser", () => {
  test.skip(({ browserName }) => browserName !== "chromium",
            "chromium project only - needs --load-extension and a native host");

  /** @type {{ctx: import('@playwright/test').BrowserContext, srv: any, dev: string, lib: string}} */
  let env;

  test.beforeAll(async () => {
    const { srv, port } = await startAbs();
    const { lib, dev } = makeLibrary();
    const absUrl = `http://127.0.0.1:${port}${BASE}`;
    // The runner has nothing removable mounted, so name the temp device as the
    // volume to consider. Chromium inherits this and passes it to the native
    // host it spawns.
    process.env.ABSH_DEVICE_ROOTS = dev;
    const profile = makeProfile(`${absUrl}/*`);
    const ctx = await launch(profile);
    env = { ctx, srv, lib, dev, absUrl, profile };
    const page = await configure(ctx, env);
    await page.close();
  });

  test.afterAll(async () => {
    await env?.ctx?.close();
    env?.srv?.close();
  });

  test("the options page reports the grant, scoped to one origin", async () => {
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);

    await expect(page.locator("#permState")).toContainText("Access granted");
    await expect(page.locator("#grant")).toBeDisabled();

    // Exactly the one server - the shipped manifest asks for no host at all.
    const granted = await page.evaluate(() => chrome.permissions.getAll());
    expect(granted.origins).toEqual([`${new URL(env.absUrl).origin}/*`]);
    expect(granted.origins).not.toContain("*://*/*");
    await page.close();
  });

  test("Settings names the server's Audiobookshelf, and says when it is too old", async () => {
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    await expect(page.locator("#sum-server")).toHaveText(/· key saved · Audiobookshelf 2\.37\.1$/);
    await expect(page.locator("#sec-server")).toHaveAttribute("data-state", "ok");

    // Older than API keys: there is no key to be had, so say why, first.
    const oldest = await page.evaluate(() => ABSH_CONFIG.absOldest);
    expect(oldest).toMatch(/^v\d+\.\d+\.\d+$/);
    ABS_VERSION = "2.25.1";
    try {
      await page.reload();
      await expect(page.locator("#sum-server"))
        .toHaveText(`Needs Audiobookshelf ${oldest.slice(1)} or newer · this is 2.25.1`);
      await expect(page.locator("#sec-server")).toHaveAttribute("data-state", "err");
    } finally {
      ABS_VERSION = "2.37.1";
    }
    await page.close();
  });

  test("the popup names the player and finds it with Detect", async () => {
    const page = await popupPage(env.ctx);
    await expect(page.locator("#playerName")).toHaveText(basename(env.dev));
    await expect(page.locator("#playerName")).not.toHaveClass(/missing/);
    await expect(page.locator("#playerPanel")).toBeHidden();
    await page.click("#playerToggle");
    // Assert the device itself is offered, by path. "at least one option" passed
    // on any machine with a stray directory under /mnt while never once finding
    // the device it claimed to - which is how this read green locally and red
    // on a runner where /mnt is empty.
    await expect(page.locator(`.player-pick[title="${env.dev}"]`))
      .toHaveCount(1, { timeout: 20_000 });
    await expect(page.locator(`.player-pick[title="${env.dev}"]`)).toHaveClass(/current/);
    await page.close();
  });

  test("the options page keeps the server; the popup keeps the player", async () => {
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    await expect(page.locator("#absUrl")).toHaveValue(env.absUrl);
    await expect(page.locator("#renameM4b")).toBeChecked();
    // The player is not a setting on this page any more.
    await expect(page.locator("#devicePath")).toHaveCount(0);
    await expect(page.locator("#detect")).toHaveCount(0);
    await page.close();
    const pop = await popupPage(env.ctx);
    await expect(pop.locator("#devicePath")).toHaveValue(env.dev);
    await pop.close();
  });

  test("a player typed into the popup is kept even if it closes straight away", async () => {
    // A popup closes the moment it loses focus, so there is no Save button to
    // forget: what is typed is stored as it is typed.
    const page = await popupPage(env.ctx);
    await page.click("#playerToggle");
    const elsewhere = join(tmpdir(), "absh-typed-player");
    try {
      await page.fill("#devicePath", elsewhere);
      await expect.poll(() => stored(page, "devicePath"), { timeout: 5_000 }).toBe(elsewhere);
      await page.close();
      // Reopened, it is still the player on record: the card names it as the
      // one that isn't plugged in, and the suggestion beside it is only that.
      const again = await popupPage(env.ctx);
      await expect(again.locator("#playerWas")).toHaveText(basename(elsewhere),
                                                           { timeout: 20_000 });
      expect(await stored(again, "devicePath")).toBe(elsewhere);
      await again.close();
    } finally {
      const fix = await env.ctx.newPage();
      await fix.goto(`chrome-extension://${EXT_ID}/popup.html`);
      await fix.evaluate((d) => chrome.storage.local.set({ devicePath: d }), env.dev);
      await fix.close();
    }
  });

  test("when the saved player is not plugged in, the popup offers the one that is", async () => {
    const page0 = await env.ctx.newPage();
    await page0.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await page0.evaluate((d) => chrome.storage.local.set({ devicePath: d }),
                         join(tmpdir(), "absh-unplugged-player"));
    await page0.close();
    const page = await popupPage(env.ctx);
    try {
      await expect(page.locator("#playerPanel")).toBeVisible({ timeout: 20_000 });
      await expect(page.locator("#playerName")).toHaveClass(/missing/);
      await expect(page.locator("#playerNote")).toContainText("isn't plugged in");
      // The one plugged in is offered, in the machine's colour - offered, not
      // taken: nothing is saved until Use.
      const pick = page.locator(`.player-pick[title="${env.dev}"]`);
      await expect(pick).toHaveClass(/guess/, { timeout: 20_000 });
      await expect(page.locator("#devicePath")).toHaveValue(env.dev);
      await expect(page.locator("#devicePath")).toHaveClass(/machine/);
      expect(await stored(page, "devicePath")).not.toBe(env.dev);
      // Choosing it is yours, and Use puts it back, with the shelf.
      await pick.click();
      await expect(pick).toHaveClass(/picked/);
      await expect(page.locator("#devicePath")).not.toHaveClass(/machine/);
      await expect(page.locator("#use")).toContainText(`Use ${basename(env.dev)}`);
      await page.click("#use");
      await expect.poll(() => stored(page, "devicePath")).toBe(env.dev);
      await expect(page.locator("#playerPanel")).toBeHidden();
      await expect(page.locator("#playerName")).toHaveText(basename(env.dev));
      await expect(page.locator("#n-server")).not.toHaveText("", { timeout: 20_000 });
    } finally {
      await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), env.dev);
      await page.close();
    }
  });

  test("popup reaches the native host and lists what can be pulled", async () => {
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/popup.html`);

    // Proves the host was spawned by the browser and answered over stdio.
    await expect(page.locator("#status")).toContainText("helper ok", { timeout: 20_000 });
    await expect(page.locator("#list li")).toHaveCount(BOOKS.length, { timeout: 20_000 });
    await expect(page.locator("#n-server")).toHaveText(String(BOOKS.length));
    await page.close();
  });

  test("a library of 5,000 books reaches the extension whole", async () => {
    // Over 1 MB as one message, which Chrome drops and closes the port on, so
    // the helper sends it in parts and the background joins them.
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    const ask = (msg) => page.evaluate((m) => chrome.runtime.sendMessage(m), msg);
    const r = await ask({ type: "status", libraryId: "libbig", readTags: false, probe: true });
    expect(r.error).toBeUndefined();
    expect(r.ok).toBe(true);
    expect(r.data.serverOnly).toHaveLength(5000);
    expect(r.data.serverOnly[4999].title).toBe("A Reasonably Long Book Title, Number 4999");
    // And the connection it came over is still up.
    expect((await ask({ type: "status", readTags: false, probe: true })).data.serverOnly)
      .toHaveLength(BOOKS.length);
    await page.close();
  });

  test("a row says who reads it and how long, and opens to say the rest", async () => {
    const page = await popupPage(env.ctx);
    const row = page.locator("#list li", { hasText: "Redwall" });
    await expect(row).toBeVisible({ timeout: 20_000 });
    // What tells two versions of one book apart, without opening anything.
    await expect(row.locator(".a")).toHaveText("Brian Jacques, Full Cast · 11 h 30 m");

    await expect(row.locator(".detail")).toHaveCount(0);
    await row.locator("button.more").click();
    await expect(row.locator("button.more")).toHaveAttribute("aria-expanded", "true");
    await expect(row.locator(".detail")).toContainText("Read by");
    await expect(row.locator(".detail")).toContainText("Brian Jacques, Full Cast");
    // With the cover, fetched through the background with the key.
    const art = row.locator(".detail img.art");
    await expect(art).toBeVisible();
    await expect.poll(() => art.evaluate((i) => i.naturalWidth)).toBe(8);
    // Opening the details is not choosing the book.
    await expect(row.locator("input[type=checkbox]")).not.toBeChecked();

    // A book without a cover shows its details alone, not a broken image.
    const holes = page.locator("#list li", { hasText: "Holes" });
    await holes.locator("button.more").click();
    await expect(holes.locator(".detail")).toContainText("Louis Sachar");
    await expect(holes.locator(".detail img")).toHaveCount(0);
    // Its facts start where its title does, with no room kept for a cover:
    // not only the first time, but after the list is drawn again from what
    // it remembers, which once left an empty image holding the space.
    const left = async (loc) => (await loc.boundingBox()).x;
    expect(await left(holes.locator(".facts"))).toBe(await left(holes.locator(".t")));
    await row.locator("button.more").click();
    await expect(row.locator(".detail")).toHaveCount(0);
    await expect(holes.locator(".detail img")).toHaveCount(0);
    expect(await left(holes.locator(".facts"))).toBe(await left(holes.locator(".t")));
    await row.locator("button.more").click();
    await expect(art).toBeVisible();
    if (process.env.ABSH_SHOTS) {
      await page.locator("body").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-details-art.png") });
    }
    await page.close();
  });

  test("while filtering, each count says how many of how many", async () => {
    const page = await popupPage(env.ctx);
    await expect(page.locator("#n-server")).toHaveText(String(BOOKS.length), { timeout: 20_000 });
    await page.fill("#filter", "full cast");
    await expect(page.locator("#list li")).toHaveCount(1);
    await expect(page.locator("#n-server")).toHaveText(`1 of ${BOOKS.length}`);
    await page.fill("#filter", "");
    await expect(page.locator("#n-server")).toHaveText(String(BOOKS.length));
    await page.close();
  });

  test("the tags question fits whole while a copy is shown, the list giving way", async () => {
    const page = await popupPage(env.ctx);
    await expect(page.locator("#list li")).toHaveCount(BOOKS.length, { timeout: 20_000 });
    // As during a long copy, with the question asked for the next one.
    await page.evaluate(() => {
      // A library long enough to fill the list.
      const ul = document.getElementById("list");
      while (ul.children.length < 12) ul.append(ul.firstElementChild.cloneNode(true));
      for (const id of ["tagsAsk", "jobBox"]) document.getElementById(id).classList.remove("hidden");
      document.getElementById("jobHead").textContent = "Copying 2 of 35";
      document.getElementById("jobSub").textContent = "About 77 minutes left";
    });
    const fit = (sel) => page.locator(sel).evaluate((el) => el.scrollHeight - el.clientHeight);
    expect(await fit("#tagsAsk")).toBeLessThanOrEqual(1);
    expect(await fit("#jobBox")).toBeLessThanOrEqual(1);
    const box = await page.locator("#tagsAsk").boundingBox();
    const list = await page.locator(".shelf").boundingBox();
    expect(box.y).toBeGreaterThanOrEqual(list.y + list.height);
    if (process.env.ABSH_SHOTS) {
      await page.locator("body").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-tags-ask.png") });
    }
    await page.close();
  });

  test("pulling a book writes it to the device, renamed", async () => {
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await expect(page.locator("#list li")).toHaveCount(BOOKS.length, { timeout: 20_000 });

    expect(deviceFiles(env.dev)).toEqual([]);

    await page.locator("#list li", { hasText: "Redwall" })
      .locator("input[type=checkbox]").check();
    await expect(page.locator("#act")).toBeEnabled();
    await expect(page.locator("#act")).toContainText(`Copy 1 to ${basename(env.dev)} →`);
    await page.click("#act");

    // Writing tags is asked about first. Kept as "never" for the rest of the
    // run, so the file below is the server's, byte for byte.
    await expect(page.locator("#tagsAsk")).toBeVisible();
    await expect(page.locator("#tagsPlayer")).toHaveText(basename(env.dev));
    await page.check("#tagsKeep");
    await page.click("#tagsNo");
    await expect(page.locator("#tagsAsk")).toBeHidden();
    await expect.poll(() => stored(page, "writeTags")).toBe("never");

    await expect(page.locator("#jobBox")).toContainText(`Copied 1 to ${basename(env.dev)}`, { timeout: 30_000 });

    // The .m4b became .m4a on the way, which is the whole point of the tool.
    expect(deviceFiles(env.dev)).toEqual(["Brian Jacques - Redwall.m4a"]);
    expect(statSync(join(env.dev, "AUDIOBOOKS", "Brian Jacques - Redwall.m4a")).size).toBe(2048);
    await page.close();
  });

  test("the pulled book moves from To pull to On device", async () => {
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await expect(page.locator("#n-device")).toHaveText("1", { timeout: 20_000 });
    await expect(page.locator("#n-server")).toHaveText(String(BOOKS.length - 1));

    // The one still on the server only.
    await expect(page.locator("#list li")).toContainText("Holes");

    await page.locator('.tab[data-tab="device"]').click();
    await expect(page.locator("#list li")).toHaveCount(1);
    await expect(page.locator("#list li").first()).toContainText("Redwall");
    await page.close();
  });

  test("Force copy on the Both tab puts a damaged copy right, in place", async () => {
    const file = join(env.dev, "AUDIOBOOKS", "Brian Jacques - Redwall.m4a");
    const good = readFileSync(file);
    // Same size, wrong bytes: nothing short of checking would notice.
    writeFileSync(file, Buffer.alloc(good.length, 1));

    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await expect(page.locator("#n-device")).toHaveText("1", { timeout: 20_000 });
    await page.locator('.tab[data-tab="device"]').click();
    await expect(page.locator("#again")).toBeHidden();
    await page.locator("#all").check();
    await expect(page.locator("#again")).toBeVisible();
    await expect(page.locator("#again")).toBeEnabled();
    await expect(page.locator("#act")).toContainText(`Remove 1 from ${basename(env.dev)}`);
    await page.keyboard.press("f");
    await expect.poll(() => readFileSync(file).equals(good), { timeout: 30_000 }).toBe(true);
    expect(deviceFiles(env.dev)).toEqual(["Brian Jacques - Redwall.m4a"]);
    // It says what it checked and what it changed, not "Copied 1".
    await expect(page.locator("#jobHead")).toHaveText(/^1 checked, 1 changed, [\d.]+ \w+ written$/,
                                                      { timeout: 20_000 });
    await expect(page.locator("#n-device")).toHaveText("1", { timeout: 20_000 });
    await page.close();
  });

  test("a book only on the device is offered for upload, and uploads", async () => {
    // Something the server has never heard of, with its own tags.
    writeFileSync(join(env.dev, "AUDIOBOOKS", "scruffy_rip.m4a"),
                  m4aWithTags("The Silmarillion", "J.R.R. Tolkien"));

    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await expect(page.locator("#n-only")).toHaveText("1", { timeout: 20_000 });

    await page.locator('.tab[data-tab="only"]').click();
    const row = page.locator("#list li").first();
    // Identified from its tags, not its filename.
    await expect(row).toContainText("The Silmarillion");
    await expect(row).toContainText("J.R.R. Tolkien");

    await row.locator("input[type=checkbox]").check();
    await expect(page.locator("#act")).toContainText(`← Upload 1 to ${new URL(env.absUrl).host}`);
    await page.click("#act");
    await expect(page.locator("#jobBox")).toContainText("Uploaded 1 to", { timeout: 30_000 });

    // The rename is undone on the way back to the server.
    expect(UPLOADS.length).toBe(1);
    expect(UPLOADS[0].names).toEqual(["scruffy_rip.m4b"]);
    expect(UPLOADS[0].title).toBe("The Silmarillion");
    await page.close();
  });

  test("the page UI is registered for that server, and only that server", async () => {
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);

    const scripts = await page.evaluate(() => chrome.scripting.getRegisteredContentScripts());
    // Two: the page-world hook that captures item ids, and the content script.
    expect(scripts).toHaveLength(2);
    // The whole server, not just /library/*: Audiobookshelf changes pages
    // without loading them, so a library reached from its home page never
    // matched, and got nothing. But only the server: it is served under
    // /audiobookshelf here, and the rest of that host is not its.
    for (const sc of scripts) {
      expect(sc.matches).toEqual([`${env.absUrl}/*`]);
    }
    expect(scripts.find((sc) => sc.world === "MAIN").js).toEqual(["page-hook.js"]);
    await page.close();

    // And it actually injects on a real page from that origin.
    const lib = await env.ctx.newPage();
    await lib.goto(`${env.absUrl}/library/main`);
    const btn = lib.locator("#absh-sync-btn");
    await expect(btn).toBeVisible({ timeout: 20_000 });
    await expect(btn).toHaveText(/ · \d+ of \d+ on it$/);
    expect(await btn.evaluate((el) => el.closest("#toolbar") !== null)).toBe(true);
    await lib.close();
  });

  /* A library page runs beside code the extension does not control, so what
   * its content script can ask for is held to what that script needs. Sent
   * here from the content script's own world on a real library tab, which is
   * what Chrome reports to the background as a content-script sender. */
  test("a library page's script is held to what the page needs", async () => {
    const lib = await env.ctx.newPage();
    await lib.goto(`${env.absUrl}/library/main`);
    await expect(lib.locator("#absh-sync-btn")).toBeVisible({ timeout: 20_000 });
    const opts = await env.ctx.newPage();
    await opts.goto(`chrome-extension://${EXT_ID}/options.html`);
    const away = mkdtempSync(join(tmpdir(), "absh-away-"));
    writeFileSync(join(away, "Keep.m4a"), "x");
    try {
      // Run in the content script's world on the library tab.
      const tabOf = `${env.absUrl}/library/main`;
      const ask = (msg) => opts.evaluate(async ({ url, msg }) => {
        const [tab] = (await chrome.tabs.query({})).filter((t) => (t.url || "").startsWith(url));
        const [r] = await chrome.scripting.executeScript({
          target: { tabId: tab.id }, world: "ISOLATED", args: [msg],
          func: (m) => chrome.runtime.sendMessage(m) });
        return r.result;
      }, { url: tabOf, msg });
      const connect = () => opts.evaluate(async (url) => {
        const [tab] = (await chrome.tabs.query({})).filter((t) => (t.url || "").startsWith(url));
        const [r] = await chrome.scripting.executeScript({
          target: { tabId: tab.id }, world: "ISOLATED",
          func: () => new Promise((done) => {
            const p = chrome.runtime.connect({ name: "absh" });
            const t = setTimeout(() => done("open"), 2000);
            p.onDisconnect.addListener(() => { clearTimeout(t); done("closed"); });
            p.onMessage.addListener(() => { clearTimeout(t); done("answered"); });
            p.postMessage({ type: "jobState", rid: 1 });
          }) });
        return r.result;
      }, tabOf);

      // What the page sends works from there.
      expect((await ask({ type: "jobState" })).ok).toBe(true);
      // What only the popup and Settings send does not.
      for (const type of ["update", "permissionChanged", "pull", "push", "remove", "jobCancel", "devices"]) {
        const r = await ask({ type, tag: "v0.0.1", names: ["Keep.m4a"], ids: ["bk1"], devicePath: away });
        expect(r, type).toMatchObject({ ok: false });
        expect(r.error, type).toMatch(/not allowed from a web page/);
      }
      expect(existsSync(join(away, "Keep.m4a"))).toBe(true);
      // A player named by the page is not the one read: the saved one is,
      // which is there, where the one named would be "not mounted".
      const st = await ask({ type: "status", devicePath: join(away, "nowhere"), subdir: "..",
                             readTags: false });
      expect(st.ok, st.error).toBe(true);
      // Nor can it open the popup's port, which streams a copy or an update.
      const port = await connect();
      expect(port).toBe("closed");
      // The popup's own page still has all of it.
      expect((await opts.evaluate(() => chrome.runtime.sendMessage({ type: "devices" }))).ok).toBe(true);
    } finally {
      rmSync(away, { recursive: true, force: true });
      await opts.close();
      await lib.close();
    }
  });

  /* The API key is in storage.local, which Chrome lets content scripts read
   * unless told otherwise. A library page's script has no use for it, so
   * settings are closed to it, and it is told the player's name instead. */
  test("a library page's script cannot read the saved settings, the API key among them", async () => {
    const lib = await env.ctx.newPage();
    await lib.goto(`${env.absUrl}/library/main`);
    await expect(lib.locator("#absh-sync-btn")).toBeVisible({ timeout: 20_000 });
    const opts = await env.ctx.newPage();
    await opts.goto(`chrome-extension://${EXT_ID}/options.html`);
    try {
      const read = await opts.evaluate(async (url) => {
        const [tab] = (await chrome.tabs.query({})).filter((t) => (t.url || "").startsWith(url));
        const [r] = await chrome.scripting.executeScript({
          target: { tabId: tab.id }, world: "ISOLATED",
          func: () => chrome.storage.local.get(null).then(
            (s) => ({ keys: Object.keys(s) }), (e) => ({ error: String(e.message || e) })) });
        return r.result;
      }, `${env.absUrl}/library/main`);
      expect(read.keys).toBeUndefined();
      expect(read.error).toMatch(/access/i);
      // The extension's own pages still read it.
      expect(await stored(opts, "apiKey")).toBe("test-key");
      // And the page still knows what the player is called.
      const r = await opts.evaluate(() => chrome.runtime.sendMessage({ type: "playerName" }));
      const saved = String(await stored(opts, "devicePath")).replace(/[\\/]+$/, "");
      expect(r).toEqual({ ok: true, data: saved.split(/[\\/]/).pop() });
    } finally {
      await opts.close();
      await lib.close();
    }
  });

  test("every cover says whether its book is on the player, and copies it if not", async () => {
    // Never asserted before this: the stubs carried #book-card- divs, but the
    // only thing checked was the toolbar button, so the badges could be - and
    // were - absent on a real server with nobody the wiser.
    const lib = await env.ctx.newPage();
    await lib.goto(`${env.absUrl}/library/main`);
    const badges = lib.locator(".absh-badge");
    await expect(badges.first()).toBeVisible({ timeout: 20_000 });
    expect(await badges.count()).toBe(2);       // one per card on the stub page
    // Redwall was copied earlier: a state, not a button. Holes was not: the
    // strip is the button that copies it.
    await expect(lib.locator("div.absh-badge.absh-on")).toHaveCount(1);
    await expect(lib.locator("div.absh-badge.absh-on")).toContainText("On ");
    await expect(lib.locator("button.absh-badge.absh-copy")).toHaveCount(1);
    await expect(lib.locator("button.absh-badge.absh-copy")).toHaveText("Copy to player");
    await lib.close();
  });

  test("a collection too big for the player says so, and offers it once it fits", async () => {
    // Redwall is on the player; Holes is not. Told Holes is a petabyte, the
    // page refuses to start a copy that cannot land, in figures: what it
    // needs against what the player has. The free space is the real disk's,
    // read through the helper, so only its shape is pinned.
    REPORTED_SIZE.bk2 = 2 ** 50;
    const before = deviceFiles(env.dev);
    const page = await env.ctx.newPage();
    try {
      await page.goto(`${env.absUrl}/collection/col1`);
      const box = page.locator("#absh-group");
      await expect(box).toContainText(
        new RegExp(`Needs 1,048,576GB; ${basename(env.dev)} has \\S+ free`), { timeout: 20_000 });
      await expect(box.locator("button")).toBeDisabled();
      expect(deviceFiles(env.dev), "something was copied anyway").toEqual(before);

      // At its real size, the one not there yet is offered - 1 left, not 2.
      delete REPORTED_SIZE.bk2;
      await page.reload();
      const go = box.locator("button", { hasText: "Copy collection to" });
      await expect(go).toHaveText(`Copy collection to ${basename(env.dev)} · 1 left, 2.0KB`,
                                  { timeout: 20_000 });
      await expect(go).toBeEnabled();
      await expect(box).toContainText(`1 already on ${basename(env.dev)}`);
    } finally {
      delete REPORTED_SIZE.bk2;
      await page.close();
    }
  });

  test("the player card shows how full it is, and how full the ticked books make it", async () => {
    // Redwall is on the player; Holes is not. The free space is the real
    // disk's, read through the helper, so only the shape of the words is pinned.
    const page = await popupPage(env.ctx);
    try {
      await expect(page.locator("#n-server")).toHaveText("1", { timeout: 20_000 });
      await expect(page.locator("#meter")).toBeVisible();
      await expect(page.locator("#free")).toHaveText(/free$/);
      // The Library card opens the library the shelf lists, in a tab.
      await expect(page.locator("#libOpen")).toHaveAttribute("href", `${env.absUrl}/library/lib1`);
      await expect(page.locator("#libOpen")).toHaveAttribute("target", "_blank");

      const holes = page.locator("#list li", { hasText: "Holes" }).locator("input[type=checkbox]");
      await holes.check();
      await expect(page.locator("#free")).toHaveText(/ free after$/);
      await expect(page.locator("#meter .m-sel")).toHaveAttribute("style", /width/);
      if (process.env.ABSH_SHOTS) {
        await page.locator("body").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-space-fit.png") });
      }
      await holes.uncheck();
      await expect(page.locator("#free")).toHaveText(/free$/);
      await expect(page.locator("#free")).not.toHaveText(/after/);

      // Told Holes is a petabyte: the card and a warning say it will not fit.
      REPORTED_SIZE.bk2 = 2 ** 50;
      await page.click("#refresh");
      await holes.check();
      // On the figure that is wrong, and on the button it would press.
      await expect(page.locator("#free")).toHaveText(/ over$/);
      await expect(page.locator("#free")).toHaveClass(/over/);
      await expect(page.locator("#meter")).toHaveClass(/over/);
      await expect(page.locator("#actSub")).toHaveText(/ over$/);
      // A warning, not a refusal: the copy stops cleanly when the drive fills.
      await expect(page.locator("#act")).toBeEnabled();
      if (process.env.ABSH_SHOTS) {
        await page.locator("body").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-space-over.png") });
        await page.emulateMedia({ colorScheme: "dark" });
        await page.locator("body").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-space-over-dark.png") });
        await page.emulateMedia({ colorScheme: "light" });
      }

      // Already on the player, a Force copy is written over what is there, so
      // a book the same size takes nothing. Each button says its own figure;
      // the card does not guess which one is meant.
      delete REPORTED_SIZE.bk2;
      await page.click("#refresh");
      await page.locator('.tab[data-tab="device"]').click();
      await page.locator("#list li", { hasText: "Redwall" }).locator("input[type=checkbox]").check();
      await expect(page.locator("#againSub")).toHaveText("Takes 0 B");
      await expect(page.locator("#actSub")).toHaveText(/^Frees /);
      await expect(page.locator("#free")).not.toHaveText(/after|over/);
      if (process.env.ABSH_SHOTS) {
        await page.locator("body").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-space-both.png") });
      }
    } finally {
      delete REPORTED_SIZE.bk2;
      await page.close();
    }
  });

  test("removing deletes from the device but never from the library", async () => {
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await expect(page.locator("#n-device")).toHaveText("1", { timeout: 20_000 });
    await page.locator('.tab[data-tab="device"]').click();

    await page.locator("#list li", { hasText: "Redwall" })
      .locator("input[type=checkbox]").check();
    await expect(page.locator("#act")).toContainText(`Remove 1 from ${basename(env.dev)}`);

    // Enter in the filter, or anywhere else, removes nothing: a delete is
    // never a key pressed for something else.
    await page.locator("#filter").focus();
    await page.keyboard.press("Enter");
    await page.evaluate(() => document.activeElement.blur());
    await page.keyboard.press("Enter");
    await expect(page.locator("#act")).toContainText(`Remove 1 from ${basename(env.dev)}`);
    await expect(page.locator("#keep")).toBeHidden();

    // The button asks once more, in place, and Keep lets it go.
    await page.click("#act");
    await expect(page.locator("#act")).toContainText(`Yes, remove 1 from ${basename(env.dev)}`);
    await expect(page.locator("#actSub")).toHaveText("The library keeps it");
    await expect(page.locator("#keep")).toBeFocused();
    // Focus lands on Keep, so Keep carries the question for a screen reader.
    await expect(page.locator("#keep"))
      .toHaveAccessibleDescription(`Yes, remove 1 from ${basename(env.dev)} The library keeps it`);
    await expect(page.locator("#again")).toBeHidden();
    if (process.env.ABSH_SHOTS) {
      await page.locator("body").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-remove-confirm.png") });
      await page.emulateMedia({ colorScheme: "dark" });
      await page.locator("body").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-remove-confirm-dark.png") });
      await page.emulateMedia({ colorScheme: "light" });
    }
    await page.click("#keep");
    await expect(page.locator("#act")).toContainText(`Remove 1 from ${basename(env.dev)}`);
    await expect(page.locator("#keep")).toBeHidden();
    // Escape lets it go too.
    await page.click("#act");
    await page.keyboard.press("Escape");
    await expect(page.locator("#keep")).toBeHidden();
    // Left alone, the question lapses; focus on Keep moves to the button
    // rather than falling to the page as Keep is hidden.
    await page.click("#act");
    await expect(page.locator("#keep")).toBeFocused();
    await expect(page.locator("#keep")).toBeHidden({ timeout: 10_000 });
    await expect(page.locator("#act")).toBeFocused();
    expect(deviceFiles(env.dev)).toContain("Brian Jacques - Redwall.m4a");

    await page.click("#act");
    await page.click("#act");
    await expect(page.locator("#jobBox")).toContainText(`Removed 1 from ${basename(env.dev)}`, { timeout: 20_000 });

    expect(deviceFiles(env.dev)).not.toContain("Brian Jacques - Redwall.m4a");
    // The source library is untouched.
    expect(existsSync(join(env.lib, "Brian Jacques/Redwall/Redwall.m4b"))).toBe(true);
    await page.close();
  });

  test("a copy carries on when the popup closes, and the next popup says how it went", async () => {
    // A popup closes the moment it loses focus. The copy used to be known only
    // to the popup that started it, so reopening showed an empty shelf, as if
    // nothing were happening.
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await page.locator("#list li", { hasText: "Holes" }).locator("input[type=checkbox]").check();
    await page.click("#act");
    // Closed as soon as the copy is queued. Not before: the click asks the
    // background about tags first, and a popup closed during that round trip
    // never queues anything - a race the test lost on CI, not something a
    // person can do.
    await expect.poll(() => page.evaluate(async () => {
      const { data: j } = await chrome.runtime.sendMessage({ type: "jobState" });
      return [j.current, ...j.queue, j.last].filter(Boolean)
        .some((x) => x.items.some((i) => i.title === "Holes"));
    }), { timeout: 10_000 }).toBe(true);
    await page.close();

    const badge = async () => {
      const opts = await env.ctx.newPage();
      await opts.goto(`chrome-extension://${EXT_ID}/options.html`);
      const t = await opts.evaluate(() => chrome.action.getBadgeText({}));
      await opts.close();
      return t;
    };
    // While nothing is open, the toolbar icon carries it: a check once done.
    await expect.poll(badge, { timeout: 30_000 }).toBe("✓");
    expect(deviceFiles(env.dev)).toContain("Louis Sachar - Holes.m4a");

    const again = await env.ctx.newPage();
    await again.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await expect(again.locator("#jobBox")).toContainText(`Copied 1 to ${basename(env.dev)}`,
                                                         { timeout: 20_000 });
    await expect(again.locator("#jobBox")).toHaveClass(/ok/);
    // Seen now, so the check mark goes.
    await expect.poll(badge, { timeout: 10_000 }).toBe("");
    await again.close();
  });

  test("unplugging mid-run pauses it, and plugging back in carries on", async () => {
    // Before: every book left failed, one after another, and a book cut off
    // mid-write stayed on the player under its real name.
    for (const f of deviceFiles(env.dev)) rmSync(join(env.dev, "AUDIOBOOKS", f), { recursive: true });
    const [first, second] = BOOKS;
    DOWNLOAD_DELAY[second.id] = 4000;
    try {
      const page = await env.ctx.newPage();
      await page.goto(`chrome-extension://${EXT_ID}/options.html`);
      await page.evaluate(async (books) => {
        await chrome.runtime.sendMessage({ type: "jobAdd", op: "pull", player: "test",
          items: books.map((b) => ({ key: b.id, ref: b.id, title: b.title, bytes: 2048 })) });
      }, [first, second]);
      await page.close();

      // The first lands; pull the player out while the second downloads.
      await expect.poll(() => deviceFiles(env.dev).length, { timeout: 30_000 }).toBe(1);
      rmSync(env.dev, { recursive: true, force: true });

      const pop = await env.ctx.newPage();
      await pop.goto(`chrome-extension://${EXT_ID}/popup.html`);
      await expect(pop.locator("#jobHead")).toHaveText("Paused · test disconnected", { timeout: 30_000 });
      await expect(pop.locator("#jobSub")).toContainText("1 book waiting");
      await expect(pop.locator("#jobCancel")).toBeVisible();
      expect(existsSync(env.dev), "the player's folders were made again on this disk").toBe(false);
      await pop.close();

      // Plug it back in. The background finds it on its own, and the run
      // carries on and ends with no popup open: the next one still says how
      // it ended, though a popup was opened while it was paused.
      DOWNLOAD_DELAY[second.id] = 0;
      mkdirSync(join(env.dev, "AUDIOBOOKS"), { recursive: true });
      await expect.poll(() => deviceFiles(env.dev).length, { timeout: 30_000 }).toBe(1);
      const back = await env.ctx.newPage();
      await back.goto(`chrome-extension://${EXT_ID}/popup.html`);
      await expect(back.locator("#jobBox")).toContainText("Copied 2 to", { timeout: 40_000 });
      expect(deviceFiles(env.dev)).toEqual([`${second.author} - ${second.title}.m4a`]);
      await back.close();
    } finally {
      delete DOWNLOAD_DELAY[second.id];
      mkdirSync(join(env.dev, "AUDIOBOOKS"), { recursive: true });
    }
  });

  test("a paused run survives the extension restarting, and carries on after", async () => {
    // Quitting the browser, or Chrome stopping the service worker, used to
    // lose whatever was still queued. Reloading the extension loses all it
    // held in memory, which is the same thing.
    for (const f of deviceFiles(env.dev)) rmSync(join(env.dev, "AUDIOBOOKS", f), { recursive: true });
    const [first, second] = BOOKS;
    DOWNLOAD_DELAY[second.id] = 4000;
    try {
      const page = await env.ctx.newPage();
      await page.goto(`chrome-extension://${EXT_ID}/options.html`);
      await page.evaluate(async (books) => {
        await chrome.runtime.sendMessage({ type: "jobAdd", op: "pull", player: "test",
          items: books.map((b) => ({ key: b.id, ref: b.id, title: b.title, bytes: 2048 })) });
      }, [first, second]);
      await expect.poll(() => deviceFiles(env.dev).length, { timeout: 30_000 }).toBe(1);
      rmSync(env.dev, { recursive: true, force: true });
      await expect.poll(() => page.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" })
        .then((r) => !!(r.data && r.data.paused))), { timeout: 30_000 }).toBe(true);
      await page.waitForTimeout(1500);              // saved a second after it changes

      await page.close();

      // Quit the browser, and start it again on the same profile.
      await env.ctx.close();
      env.ctx = await launch(env.profile);
      const fresh = await env.ctx.newPage();
      await fresh.goto(`chrome-extension://${EXT_ID}/options.html`);
      // The new browser's extension still knows the run, and that it waits.
      await expect.poll(() => fresh.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" })
        .then((r) => !!(r && r.data && r.data.paused))), { timeout: 30_000 }).toBe(true);
      await fresh.close();

      DOWNLOAD_DELAY[second.id] = 0;
      mkdirSync(join(env.dev, "AUDIOBOOKS"), { recursive: true });
      const back = await env.ctx.newPage();
      await back.goto(`chrome-extension://${EXT_ID}/popup.html`);
      await expect(back.locator("#jobBox")).toContainText("Copied 2 to", { timeout: 40_000 });
      expect(deviceFiles(env.dev)).toEqual([`${second.author} - ${second.title}.m4a`]);
      await back.close();
    } finally {
      delete DOWNLOAD_DELAY[second.id];
      mkdirSync(join(env.dev, "AUDIOBOOKS"), { recursive: true });
    }
  });

  /* A job used to read the saved player when it ran, not when it was queued:
   * choosing another player mid-run sent the rest there, and a removal queued
   * behind deleted the same-named book from the new one. */
  test("switching player mid-run leaves the run on the player it was queued for", async () => {
    for (const f of deviceFiles(env.dev)) rmSync(join(env.dev, "AUDIOBOOKS", f), { recursive: true });
    const other = mkdtempSync(join(tmpdir(), "absh-other-"));
    mkdirSync(join(other, "AUDIOBOOKS"));
    // The same name on both: only the queued-for player's copy may go.
    for (const d of [env.dev, other]) writeFileSync(join(d, "AUDIOBOOKS", "Spare.m4a"), "x");
    const [first, second] = BOOKS;
    DOWNLOAD_DELAY[second.id] = 4000;
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    try {
      await page.evaluate(async (books) => {
        await chrome.runtime.sendMessage({ type: "jobAdd", op: "pull", player: "test",
          items: books.map((b) => ({ key: b.id, ref: b.id, title: b.title, bytes: 2048 })) });
        await chrome.runtime.sendMessage({ type: "jobAdd", op: "remove", player: "test",
          items: [{ key: "Spare.m4a", ref: "Spare.m4a", title: "Spare", bytes: 1 }] });
      }, [first, second]);
      await expect.poll(() => deviceFiles(env.dev).filter((f) => f !== "Spare.m4a").length,
                        { timeout: 30_000 }).toBe(1);
      await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), other);

      await expect.poll(() => page.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" })
        .then((r) => !r.data.current && !r.data.queue.length)), { timeout: 30_000 }).toBe(true);
      expect(deviceFiles(env.dev)).toEqual(BOOKS.map((b) => `${b.author} - ${b.title}.m4a`).sort());
      expect(deviceFiles(other)).toEqual(["Spare.m4a"]);
    } finally {
      delete DOWNLOAD_DELAY[second.id];
      await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), env.dev);
      await page.close();
      rmSync(other, { recursive: true, force: true });
    }
  });

  test("a run paused for its player waits for that one, not the one chosen since", async () => {
    for (const f of deviceFiles(env.dev)) rmSync(join(env.dev, "AUDIOBOOKS", f), { recursive: true });
    const other = mkdtempSync(join(tmpdir(), "absh-other-"));
    mkdirSync(join(other, "AUDIOBOOKS"));
    const [first, second] = BOOKS;
    DOWNLOAD_DELAY[second.id] = 4000;
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    try {
      await page.evaluate(async (books) => {
        await chrome.runtime.sendMessage({ type: "jobAdd", op: "pull", player: "test",
          items: books.map((b) => ({ key: b.id, ref: b.id, title: b.title, bytes: 2048 })) });
      }, [first, second]);
      await expect.poll(() => deviceFiles(env.dev).length, { timeout: 30_000 }).toBe(1);
      rmSync(env.dev, { recursive: true, force: true });
      await expect.poll(() => page.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" })
        .then((r) => !!(r.data && r.data.paused))), { timeout: 30_000 }).toBe(true);
      DOWNLOAD_DELAY[second.id] = 0;

      // Another player, plugged in and chosen. The popup reads its shelf,
      // which used to be all it took for the run to carry on - onto it.
      await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), other);
      const pop = await env.ctx.newPage();
      await pop.goto(`chrome-extension://${EXT_ID}/popup.html`);
      await expect(pop.locator("#playerName")).toHaveText(basename(other), { timeout: 20_000 });
      await pop.waitForTimeout(2000);
      await expect(pop.locator("#jobHead")).toHaveText("Paused · test disconnected");
      await expect(pop.locator("#jobCancel")).toBeVisible();
      expect(deviceFiles(other)).toEqual([]);
      await pop.close();

      // Its own player back, it carries on there.
      mkdirSync(join(env.dev, "AUDIOBOOKS"), { recursive: true });
      const back = await env.ctx.newPage();
      await back.goto(`chrome-extension://${EXT_ID}/popup.html`);
      await expect(back.locator("#jobBox")).toContainText("Copied 2 to", { timeout: 40_000 });
      expect(deviceFiles(env.dev)).toEqual([`${second.author} - ${second.title}.m4a`]);
      expect(deviceFiles(other)).toEqual([]);
      await back.close();
    } finally {
      delete DOWNLOAD_DELAY[second.id];
      mkdirSync(join(env.dev, "AUDIOBOOKS"), { recursive: true });
      await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), env.dev);
      await page.close();
      rmSync(other, { recursive: true, force: true });
    }
  });

  /* The helper refusing is the helper answering. Its "device not mounted at
   * <path>" was read as the helper having stopped when the path had
   * "helper" in it, as CI's checkout of audiobookshelf-helper does. */
  test("a player gone before the run starts waits for the player, whatever its path says", async () => {
    const base = mkdtempSync(join(tmpdir(), "absh-"));
    const gone = join(base, "audiobookshelf-helper", "device");
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    try {
      await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), gone);
      await page.evaluate(async (b) => {
        await chrome.runtime.sendMessage({ type: "jobAdd", op: "pull", player: "device",
          items: [{ key: b.id, ref: b.id, title: b.title, bytes: 2048 }] });
      }, BOOKS[0]);
      await expect.poll(() => page.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" })
        .then((r) => r.data && r.data.paused && r.data.paused.why)), { timeout: 30_000 })
        .toBe("player");
      await page.evaluate(() => chrome.runtime.sendMessage({ type: "jobCancel" }));
    } finally {
      await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), env.dev);
      await page.close();
      rmSync(base, { recursive: true, force: true });
    }
  });

  /* The player it waits for can come back under another drive letter or
   * mount; waiting only for the old path, the run could only be cancelled. */
  test("a paused run goes to the player chosen now when asked", async () => {
    for (const f of deviceFiles(env.dev)) rmSync(join(env.dev, "AUDIOBOOKS", f), { recursive: true });
    const other = mkdtempSync(join(tmpdir(), "absh-moved-"));
    mkdirSync(join(other, "AUDIOBOOKS"));
    // The same player, so it carries the index the helper wrote on it: that
    // is what lets the helper write to it under a mount it was not found at.
    mkdirSync(join(other, ".absh"));
    const [first, second] = BOOKS;
    DOWNLOAD_DELAY[second.id] = 4000;
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    try {
      await page.evaluate(async (books) => {
        await chrome.runtime.sendMessage({ type: "jobAdd", op: "pull", player: "test",
          items: books.map((b) => ({ key: b.id, ref: b.id, title: b.title, bytes: 2048 })) });
      }, [first, second]);
      await expect.poll(() => deviceFiles(env.dev).length, { timeout: 30_000 }).toBe(1);
      rmSync(env.dev, { recursive: true, force: true });
      await expect.poll(() => page.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" })
        .then((r) => !!(r.data && r.data.paused))), { timeout: 30_000 }).toBe(true);
      DOWNLOAD_DELAY[second.id] = 0;

      await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), other);
      const pop = await env.ctx.newPage();
      await pop.goto(`chrome-extension://${EXT_ID}/popup.html`);
      await expect(pop.locator("#jobHead")).toHaveText("Paused · test disconnected", { timeout: 20_000 });
      const here = pop.locator("#jobHere");
      await expect(here).toBeVisible();
      if (process.env.ABSH_SHOTS) {
        await pop.locator("#jobBox").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-paused-use-chosen.png") });
        await pop.emulateMedia({ colorScheme: "dark" });
        await pop.locator("#jobBox").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-paused-use-chosen-dark.png") });
        await pop.emulateMedia({ colorScheme: "light" });
      }
      await here.click();
      // Named for where it went, not the player it had waited for.
      await expect(pop.locator("#jobBox")).toContainText(`Copied 2 to ${basename(other)}`,
                                                         { timeout: 40_000 });
      expect(deviceFiles(other)).toEqual([`${second.author} - ${second.title}.m4a`]);
      await expect(here).toBeHidden();
      await pop.close();
    } finally {
      delete DOWNLOAD_DELAY[second.id];
      mkdirSync(join(env.dev, "AUDIOBOOKS"), { recursive: true });
      await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), env.dev);
      await page.close();
      rmSync(other, { recursive: true, force: true });
    }
  });

  /* Only copies follow the player chosen now. A removal names its book as
   * the player it was confirmed for lists it, and the same book has that
   * name on any player: moved along, it deleted the book from the new one. */
  test("a removal queued for the player that went away is not moved to the one chosen now",
    async () => {
      for (const f of deviceFiles(env.dev)) rmSync(join(env.dev, "AUDIOBOOKS", f), { recursive: true });
      const other = mkdtempSync(join(tmpdir(), "absh-moved-"));
      mkdirSync(join(other, "AUDIOBOOKS"));
      mkdirSync(join(other, ".absh"));
      const keep = "Same Name.m4a";
      mkdirSync(join(env.dev, "AUDIOBOOKS"), { recursive: true });
      writeFileSync(join(env.dev, "AUDIOBOOKS", keep), "on the first player");
      writeFileSync(join(other, "AUDIOBOOKS", keep), "on the second player");
      const [first, second] = BOOKS;
      DOWNLOAD_DELAY[second.id] = 4000;
      const page = await env.ctx.newPage();
      await page.goto(`chrome-extension://${EXT_ID}/options.html`);
      try {
        await page.evaluate(async ({ books, keep }) => {
          await chrome.runtime.sendMessage({ type: "jobAdd", op: "pull", player: "test",
            items: books.map((b) => ({ key: b.id, ref: b.id, title: b.title, bytes: 2048 })) });
          await chrome.runtime.sendMessage({ type: "jobAdd", op: "remove", player: "test",
            items: [{ key: keep, ref: keep, title: "Same Name" }] });
        }, { books: [first, second], keep });
        await expect.poll(() => deviceFiles(env.dev).length, { timeout: 30_000 }).toBe(2);
        rmSync(env.dev, { recursive: true, force: true });
        await expect.poll(() => page.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" })
          .then((r) => !!(r.data && r.data.paused))), { timeout: 30_000 }).toBe(true);
        DOWNLOAD_DELAY[second.id] = 0;

        await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), other);
        const pop = await env.ctx.newPage();
        await pop.goto(`chrome-extension://${EXT_ID}/popup.html`);
        const here = pop.locator("#jobHere");
        await expect(here).toBeVisible({ timeout: 20_000 });
        await here.click();
        // The copy went on to the new player; the removal did not.
        await expect(pop.locator("#jobBox")).toContainText("1 failed", { timeout: 40_000 });
        await expect(pop.locator("#jobSub")).toContainText(
          "Same Name: not removed: it was asked for test, not the player chosen now");
        if (process.env.ABSH_SHOTS) {
          await pop.locator("#jobBox").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-moved-removal-dropped.png") });
          await pop.emulateMedia({ colorScheme: "dark" });
          await pop.locator("#jobBox").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-moved-removal-dropped-dark.png") });
          await pop.emulateMedia({ colorScheme: "light" });
        }
        expect(deviceFiles(other)).toEqual([`${second.author} - ${second.title}.m4a`, keep]);
        expect(readFileSync(join(other, "AUDIOBOOKS", keep), "utf8")).toBe("on the second player");
        await pop.close();
      } finally {
        delete DOWNLOAD_DELAY[second.id];
        mkdirSync(join(env.dev, "AUDIOBOOKS"), { recursive: true });
        await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), env.dev);
        await page.close();
        rmSync(other, { recursive: true, force: true });
      }
    });

  /* A paused run of removals alone is all dropped when sent to the player
   * chosen now. Nothing is left to run, so the run ends there, and says so:
   * it had ended with no summary at all, as if nothing had been asked. */
  test("a paused run of removals alone, sent to the player chosen now, ends saying none was done",
    async () => {
      const other = mkdtempSync(join(tmpdir(), "absh-moved-"));
      mkdirSync(join(other, "AUDIOBOOKS"));
      mkdirSync(join(other, ".absh"));
      const keep = "Same Name.m4a";
      writeFileSync(join(other, "AUDIOBOOKS", keep), "on the second player");
      rmSync(env.dev, { recursive: true, force: true });
      const page = await env.ctx.newPage();
      await page.goto(`chrome-extension://${EXT_ID}/options.html`);
      try {
        await page.evaluate(async (keep) => {
          await chrome.runtime.sendMessage({ type: "jobAdd", op: "remove", player: "test",
            items: [{ key: keep, ref: keep, title: "Same Name" }] });
        }, keep);
        await expect.poll(() => page.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" })
          .then((r) => !!(r.data && r.data.paused))), { timeout: 30_000 }).toBe(true);

        await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), other);
        const pop = await env.ctx.newPage();
        await pop.goto(`chrome-extension://${EXT_ID}/popup.html`);
        const here = pop.locator("#jobHere");
        await expect(here).toBeVisible({ timeout: 20_000 });
        await here.click();
        await expect(pop.locator("#jobHead")).toHaveText("Removed 0 of 1; 1 failed", { timeout: 20_000 });
        await expect(pop.locator("#jobSub")).toContainText(
          "Same Name: not removed: it was asked for test, not the player chosen now");
        const state = await page.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" })
          .then((r) => r.data));
        expect(state.paused).toBeFalsy();
        expect(state.last.op).toBe("remove");
        expect(state.last.items.map((i) => i.state)).toEqual(["failed"]);
        expect(readFileSync(join(other, "AUDIOBOOKS", keep), "utf8")).toBe("on the second player");
        await pop.close();
      } finally {
        mkdirSync(join(env.dev, "AUDIOBOOKS"), { recursive: true });
        await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), env.dev);
        await page.close();
        rmSync(other, { recursive: true, force: true });
      }
    });

  /* A player can mount where nothing marks it as one - an fstab line such
   * as /srv/player, a USB SSD Windows calls a fixed disk - and a release
   * install has no `absh config --device` to set it with. The run waits,
   * and the popup offers to use the folder as the player. */
  test("a copy to a folder that is not a known player waits, and carries on once it is said to be one",
    async () => {
      const base = mkdtempSync(join(tmpdir(), "absh-fixed-"));
      const player = join(base, "player");
      mkdirSync(join(player, "AUDIOBOOKS"), { recursive: true });
      const page = await env.ctx.newPage();
      await page.goto(`chrome-extension://${EXT_ID}/options.html`);
      try {
        await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), player);
        await page.evaluate(async (b) => {
          await chrome.runtime.sendMessage({ type: "jobAdd", op: "pull", player: "player",
            items: [{ key: b.id, ref: b.id, title: b.title, bytes: 2048 }] });
        }, BOOKS[0]);
        await expect.poll(() => page.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" })
          .then((r) => r.data && r.data.paused && r.data.paused.why)), { timeout: 30_000 })
          .toBe("not-a-player");
        // Nothing was written: not the book, and not the helper's marker.
        expect(deviceFiles(player)).toEqual([]);
        expect(existsSync(join(player, ".absh"))).toBe(false);

        const pop = await env.ctx.newPage();
        await pop.goto(`chrome-extension://${EXT_ID}/popup.html`);
        await expect(pop.locator("#jobHead")).toHaveText("Paused · is this your player?",
                                                         { timeout: 20_000 });
        const adopt = pop.locator("#jobAdopt");
        await expect(adopt).toHaveText(`Use ${player} as the player`);
        // The refused folder is the one chosen now, so "use the player chosen
        // now" would only be refused again: not offered beside adopting it.
        await expect(pop.locator("#jobHere")).toBeHidden();
        await expect(pop.locator("#jobCancel")).toBeVisible();
        if (process.env.ABSH_SHOTS) {
          await pop.locator("#jobBox").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-paused-not-a-player.png") });
          await pop.emulateMedia({ colorScheme: "dark" });
          await pop.locator("#jobBox").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-paused-not-a-player-dark.png") });
          await pop.emulateMedia({ colorScheme: "light" });
        }
        await adopt.click();
        await expect(pop.locator("#jobBox")).toContainText("Copied 1 to", { timeout: 40_000 });
        expect(deviceFiles(player)).toEqual([`${BOOKS[0].author} - ${BOOKS[0].title}.m4a`]);
        expect(statSync(join(player, ".absh")).isDirectory()).toBe(true);
        await expect(adopt).toBeHidden();
        await pop.close();
      } finally {
        await page.evaluate(() => chrome.runtime.sendMessage({ type: "jobCancel" })).catch(() => {});
        await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), env.dev);
        await page.close();
        rmSync(base, { recursive: true, force: true });
      }
    });

  test("only the folder a run waits on can be adopted, and only while it waits", async () => {
    const base = mkdtempSync(join(tmpdir(), "absh-adopt-"));
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    try {
      const r = await page.evaluate((d) => chrome.runtime.sendMessage({ type: "jobAdopt", devicePath: d }),
                                    base);
      expect(r.ok).toBe(false);
      expect(existsSync(join(base, ".absh"))).toBe(false);
    } finally {
      await page.close();
      rmSync(base, { recursive: true, force: true });
    }
  });

  test("books queued one at a time are counted as one run, not each as 1 of N", async () => {
    // Clicking cover after cover queues one job per book. The footer counted
    // only what was running and waiting, so a finished book left the count:
    // "Copying 1 of 34", then "1 of 33", and it ended at "Copied 1".
    for (const f of deviceFiles(env.dev)) rmSync(join(env.dev, "AUDIOBOOKS", f), { recursive: true });
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    await page.evaluate(async (books) => {
      for (const b of books) {
        await chrome.runtime.sendMessage({ type: "jobAdd", op: "pull", player: "test",
          items: [{ key: b.id, ref: b.id, title: b.title, bytes: 2048 }] });
      }
    }, BOOKS);
    await page.close();
    await expect.poll(() => deviceFiles(env.dev).length, { timeout: 30_000 }).toBe(BOOKS.length);

    const pop = await env.ctx.newPage();
    await pop.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await expect(pop.locator("#jobBox")).toContainText(`Copied ${BOOKS.length} to`, { timeout: 20_000 });
    await pop.close();
  });
});

/* What the background makes of a job's answer: a book that failed is not
 * counted as done, whichever way it failed. */
test.describe("a job's failures", () => {
  test.skip(({ browserName }) => browserName !== "chromium",
            "chromium project only - needs --load-extension and a native host");
  let env;
  test.beforeAll(async () => {
    const { srv, port } = await startAbs();
    const { lib, dev } = makeLibrary();
    const absUrl = `http://127.0.0.1:${port}${BASE}`;
    process.env.ABSH_DEVICE_ROOTS = dev;
    const ctx = await launch(makeProfile(`${absUrl}/*`));
    env = { ctx, srv, lib, dev, absUrl };
    await (await configure(ctx, env)).close();
  });
  test.afterAll(async () => {
    await env?.ctx?.close();
    env?.srv?.close();
  });

  const run = async (job) => {
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    const last = await page.evaluate(async (job) => {
      const { data: added } = await chrome.runtime.sendMessage({ type: "jobAdd", player: "test", ...job });
      const id = Math.max(...[added.current, ...added.queue].filter(Boolean).map((j) => j.id));
      for (;;) {
        const { data } = await chrome.runtime.sendMessage({ type: "jobState" });
        if (data.last && data.last.id === id) return data.last;
        await new Promise((r) => setTimeout(r, 200));
      }
    }, job);
    await page.close();
    return Object.fromEntries(last.items.map((i) => [i.ref, [i.state, i.error || ""]]));
  };

  test("a book the page's library does not have fails, and the rest copy from that library",
    async () => {
    for (const f of deviceFiles(env.dev)) rmSync(join(env.dev, "AUDIOBOOKS", f), { recursive: true });
    const got = await run({ op: "pull", libraryId: "lib2",
      items: BOOKS.map((b) => ({ key: b.id, ref: b.id, title: b.title, bytes: 2048 })) });
    expect(got).toEqual({ bk1: ["failed", "not in this library"], bk2: ["done", ""] });
    expect(deviceFiles(env.dev)).toEqual(["Louis Sachar - Holes.m4a"]);
  });

  /* Removed from a book's own page, a book goes through the queue like one
   * removed in the popup: in turn behind a running copy, paused with it, and
   * told to the popup and the toolbar icon. */
  test("a removal from a book's page is queued, and the page shows how it went", async () => {
    for (const f of deviceFiles(env.dev)) rmSync(join(env.dev, "AUDIOBOOKS", f), { recursive: true });
    await run({ op: "pull", items: [{ key: "bk2", ref: "bk2", title: "Holes", bytes: 2048 }] });
    expect(deviceFiles(env.dev)).toEqual(["Louis Sachar - Holes.m4a"]);
    const page = await env.ctx.newPage();
    try {
      await page.goto(`${env.absUrl}/item/bk2`);
      const box = page.locator("#absh-item");
      await box.locator("button", { hasText: "Remove from" }).click({ timeout: 20_000 });
      await box.locator("button", { hasText: "Yes, remove" }).click();
      await expect(box.locator("button", { hasText: "Copy to" })).toBeVisible({ timeout: 20_000 });
      expect(deviceFiles(env.dev)).toEqual([]);
      const opts = await env.ctx.newPage();
      await opts.goto(`chrome-extension://${EXT_ID}/options.html`);
      const { data } = await opts.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" }));
      await opts.close();
      expect(data.last).toMatchObject({ op: "remove",
        items: [{ ref: "Louis Sachar - Holes.m4a", state: "done" }] });
    } finally {
      await page.close();
    }
  });

  /* Both backends read no ids as "the whole library", so a job that names no
   * book must never reach them. */
  test("a job that names no book, or no known kind of work, is refused", async () => {
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    try {
      const add = (job) => page.evaluate((j) => chrome.runtime.sendMessage({ type: "jobAdd", ...j }), job);
      for (const job of [{ op: "pull", items: [] }, { op: "pull" },
                         { op: "pull", items: [{ key: "a", ref: "" }] },
                         { op: "remove", items: [{ key: "a" }] },
                         { op: "push", items: [{ key: "a", ref: 7 }] },
                         { op: "wipe", items: [{ key: "a", ref: "bk1" }] }]) {
        const r = await add(job);
        expect(r.ok, JSON.stringify(job)).toBe(false);
      }
      const st = await page.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" }));
      expect(st.data.current).toBeNull();
      expect(st.data.queue).toEqual([]);
    } finally {
      await page.close();
    }
  });

  test("a removal that fails is not reported as removed", async () => {
    for (const f of deviceFiles(env.dev)) rmSync(join(env.dev, "AUDIOBOOKS", f), { recursive: true });
    writeFileSync(join(env.dev, "AUDIOBOOKS", "Louis Sachar - Holes.m4a"), "audio");
    const got = await run({ op: "remove", items: [
      { key: "x", ref: "Nobody - Missing.m4a", title: "Missing" },
      { key: "bk2", ref: "Louis Sachar - Holes.m4a", title: "Holes" }] });
    expect(got).toEqual({ "Nobody - Missing.m4a": ["failed", "not on the device"],
                          "Louis Sachar - Holes.m4a": ["done", ""] });
    expect(deviceFiles(env.dev)).toEqual([]);
  });
});

/* Every library page now names its library when it reads the player, so the
 * shelf kept for the popup - the one it shows when it opens mid-copy - must
 * still follow a page that reads the popup's own library, and only that. */
test.describe("the popup's cached shelf", () => {
  test.skip(({ browserName }) => browserName !== "chromium",
            "chromium project only - needs --load-extension and a native host");
  let env;
  test.beforeAll(async () => {
    const { srv, port } = await startAbs();
    const { lib, dev } = makeLibrary();
    const absUrl = `http://127.0.0.1:${port}${BASE}`;
    process.env.ABSH_DEVICE_ROOTS = dev;
    const ctx = await launch(makeProfile(`${absUrl}/*`));
    env = { ctx, srv, lib, dev, absUrl };
    await (await configure(ctx, env)).close();
  });
  test.afterAll(async () => {
    await env?.ctx?.close();
    env?.srv?.close();
  });

  test("keeps a page's read of the popup's library, and not another's", async () => {
    const page = await env.ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    const kept = (libraryId) => page.evaluate(async (libraryId) => {
      await chrome.runtime.sendMessage({ type: "status", libraryId });
      const { data } = await chrome.runtime.sendMessage({ type: "lastStatus" });
      return data && data.libraryId;
    }, libraryId);
    // None saved: the popup shows the helper's default, the first library.
    expect(await kept("lib2")).toBeFalsy();
    expect(await kept("lib1")).toBe("lib1");
    expect(await kept("lib2")).toBe("lib1");
    // Saved: the popup shows that one.
    await page.evaluate(() => chrome.storage.local.set({ libraryId: "lib2" }));
    expect(await kept("lib2")).toBe("lib2");
    expect(await kept("lib1")).toBe("lib2");
    // Unsaved again: the shelf kept was the old saved library's, not the
    // popup's now, and it must not stand in for the first library.
    await page.evaluate(() => chrome.storage.local.remove("libraryId"));
    await expect.poll(() => page.evaluate(async () =>
      (await chrome.runtime.sendMessage({ type: "lastStatus" })).data)).toBeNull();
    expect(await kept("lib1")).toBe("lib1");
    expect(await kept("lib2")).toBe("lib1");
    await page.close();
  });
});

/* A device that is not plugged in must say so. The host reports a refused
 * command as ok:false rather than by failing, so it is easy to render that as
 * "nothing on the device" - which is a lie, and the exact kind that sends
 * someone hunting through their player's folders. */
test.describe("when the device is not mounted", () => {
  test.skip(({ browserName }) => browserName !== "chromium",
            "chromium project only - needs --load-extension and a native host");

  let ctx, srv, absUrl, lib;

  test.beforeAll(async () => {
    ({ srv } = await startAbs());
    absUrl = `http://127.0.0.1:${srv.address().port}${BASE}`;
    ({ lib } = makeLibrary());
    ctx = await launch(makeProfile(`${absUrl}/*`));
    await (await configure(ctx, {
      absUrl, lib, dev: join(tmpdir(), "absh-not-a-real-device-xyz")
    })).close();
  });

  test.afterAll(async () => { await ctx?.close(); srv?.close(); });

  test("the popup says the device is missing rather than showing it empty", async () => {
    const page = await ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/popup.html`);
    // It opens the player strip on it, saying so, so picking another is a click.
    await expect(page.locator("#playerPanel")).toBeVisible({ timeout: 20_000 });
    await expect(page.locator("#playerNote")).toContainText("isn't plugged in");
    await expect(page.locator("#playerNote")).toHaveClass(/err/);
    await expect(page.locator("#playerName")).toHaveClass(/missing/);
    // And it must not claim an empty player - or claim anything about one:
    // the shelf below used to say everything was already on the device.
    await expect(page.locator("#n-device")).toHaveText("");
    await expect(page.locator("#list")).toHaveText("Choose your player to see what is on it.");
    await page.close();
  });
});

/* The whole point of the mount watcher: plug the player in and the page that is
 * already open catches up on its own. */
test.describe("when the player is plugged in while the page is open", () => {
  test.skip(({ browserName }) => browserName !== "chromium",
            "chromium project only - needs --load-extension and a native host");

  let ctx, srv, absUrl, lib, dev;

  test.beforeAll(async () => {
    ({ srv } = await startAbs());
    absUrl = `http://127.0.0.1:${srv.address().port}${BASE}`;
    ({ lib } = makeLibrary());
    // A device that is not there yet. The helper watches for it, so this is
    // also what it is told to look at - see absh/mounts.py on why a named root
    // is watched by looking rather than through the mount table.
    dev = join(mkdtempSync(join(tmpdir(), "absh-unplugged-")), "player");
    process.env.ABSH_DEVICE_ROOTS = dev;
    ctx = await launch(makeProfile(`${absUrl}/*`));
    await (await configure(ctx, { absUrl, lib, dev })).close();
  });

  test.afterAll(async () => {
    await ctx?.close();
    srv?.close();
    delete process.env.ABSH_DEVICE_ROOTS;
  });

  test("the page catches up on its own, with no reload and no minute-long wait",
       async () => {
    const page = await ctx.newPage();
    await page.goto(`${absUrl}/library/lib1`);
    // With no player, the covers say nothing about one; the toolbar button
    // says why.
    await expect(page.locator("#absh-sync-btn")).toContainText("Player not connected",
                                                               { timeout: 20_000 });
    await expect(page.locator(".absh-badge")).toHaveCount(0);

    // Plug it in. Nothing touches the page, and nothing asks it to look again.
    mkdirSync(join(dev, "AUDIOBOOKS"), { recursive: true });

    // The backstop is five minutes away, so arriving inside twenty seconds can
    // only be the event.
    await expect(page.locator("button.absh-badge.absh-copy").first())
      .toBeVisible({ timeout: 20_000 });
    await expect(page.locator("#absh-sync-btn")).toHaveText(/ · \d+ of \d+ on it$/);
    await page.close();
  });
});

/* First run, before the user has granted anything: the add-on has to explain
 * itself rather than fail with a bare network error. */
test.describe("when the helper's files are gone", () => {
  test.skip(({ browserName }) => browserName !== "chromium",
            "chromium project only - needs --load-extension");

  let ctx;

  test.beforeAll(async () => {
    // What install.py's launcher does when the folder it points at is gone:
    // say so on stderr, and exit before a word on stdout. A release used to
    // run from wherever it was unzipped, so tidying Downloads did exactly this.
    const gone = join(mkdtempSync(join(tmpdir(), "absh-gone-")), "absh_host.sh");
    writeFileSync(gone, "#!/bin/sh\necho 'Audiobookshelf Helper: its files are gone' >&2\nexit 1\n");
    chmodSync(gone, 0o755);
    ctx = await launch(makeProfile(null, gone));
  });

  test.afterAll(async () => { await ctx?.close(); });

  test("Settings says it quit at once, and how to put it back", async () => {
    const page = await ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    await expect(page.locator("#sum-helper")).toHaveText("Not starting", { timeout: 20_000 });
    await expect(page.locator("#sec-helper")).toContainText("quit as soon as it started");
    await expect(page.locator("#sec-helper")).toContainText("install it again");
    await expect(page.locator("#sec-helper")).not.toContainText("native helper disconnected");
    // On Linux, beside the install steps: read this first if the browser is a
    // Snap or a Flatpak. The runners are Linux; elsewhere it is not shown.
    if (process.platform === "linux") {
      await expect(page.locator("#helperSandbox"))
        .toHaveAttribute("href", /README\.md#sandboxed-browsers-on-linux$/);
    }
    await page.close();
  });
});

/* Chrome's folder mode - copying to a folder chosen in Settings, without the
 * helper - is gone. Someone who had it set up must not be left on a blank or
 * broken screen: what it left behind is cleared, and the popup and Settings
 * say why the helper is needed now, until the helper answers. */
test.describe("after Chrome's folder mode was taken out", () => {
  test.skip(({ browserName }) => browserName !== "chromium",
            "chromium project only - needs --load-extension");

  let profile, ctx;
  const shot = async (loc, name) => {
    if (!process.env.ABSH_SHOTS) return;
    await loc.page().emulateMedia({ colorScheme: "light" });
    await loc.screenshot({ path: join(process.env.ABSH_SHOTS, `${name}.png`) });
    await loc.page().emulateMedia({ colorScheme: "dark" });
    await loc.screenshot({ path: join(process.env.ABSH_SHOTS, `${name}-dark.png`) });
    await loc.page().emulateMedia({ colorScheme: "light" });
  };
  /** What folder mode left, as one of the extension's own pages sees it. */
  const leftovers = (page) => page.evaluate(async () => ({
    stored: await chrome.storage.local.get(["folderMode", "folderActions", "folderModeEnded",
                                            "jobsSaved", "absUrl"]),
    dbs: (await indexedDB.databases()).map((d) => d.name),
  }));

  test.beforeAll(async () => {
    // No native host registered at all: the helper is not installed.
    profile = mkdtempSync(join(tmpdir(), "absh-e2e-nofolder-"));
    ctx = await launch(profile);
    const page = await optionsPage(ctx);
    // A fresh install has nothing to clear and nothing to say.
    const fresh = await leftovers(page);
    expect(fresh.stored.folderModeEnded).toBeUndefined();
    // What the last version with folder mode kept: its two settings, the
    // chosen folder's handle in IndexedDB, a removal queued for that folder,
    // one copy queued for the helper's player and one for that player that
    // the old version stamped with the folder all the same.
    await page.evaluate(async () => {
      const handle = await navigator.storage.getDirectory();
      await new Promise((res, rej) => {
        const r = indexedDB.open("absh-folder", 1);
        r.onupgradeneeded = () => r.result.createObjectStore("handles");
        r.onerror = () => rej(r.error);
        r.onsuccess = () => {
          const t = r.result.transaction("handles", "readwrite");
          t.objectStore("handles").put(handle, "device");
          t.objectStore("handles").put("stamp-1", "stamp");
          t.oncomplete = () => { r.result.close(); res(); };
          t.onerror = () => rej(t.error);
        };
      });
      const item = (ref) => ({ ref, title: ref, state: "waiting", done: 0, total: 0 });
      await chrome.storage.local.set({
        absUrl: "http://127.0.0.1:9/abs",
        folderMode: "auto",
        folderActions: ["2026-12-01 remove PLAYER/AUDIOBOOKS/Old.m4a"],
        jobsSaved: {
          queue: [
            { id: 1, op: "remove", player: "PLAYER", items: [item("Old.m4a")],
              target: { devicePath: "", subdir: "AUDIOBOOKS", folder: "stamp-1" } },
            { id: 2, op: "pull", player: "CLIP", items: [item("bk1")],
              target: { devicePath: "/media/CLIP", subdir: "AUDIOBOOKS" } },
            { id: 3, op: "pull", player: "CLIP", items: [item("bk2")],
              target: { devicePath: "/media/CLIP", subdir: "AUDIOBOOKS", folder: "stamp-1" } },
          ],
          batch: null,
          paused: { why: "folder", player: "PLAYER", since: 1 },
        },
      });
    });
    await page.close();
    // The next start of this version is what clears it.
    await ctx.close();
    ctx = await launch(profile);
  });

  test.afterAll(async () => { await ctx?.close(); });

  test("what it left behind is cleared once, and nothing else", async () => {
    const page = await optionsPage(ctx);
    // Asked through the background, so the clearing has run by the answer.
    await page.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" }));
    const after = await leftovers(page);
    expect(after.stored.folderMode).toBeUndefined();
    expect(after.stored.folderActions).toBeUndefined();
    expect(after.dbs).not.toContain("absh-folder");
    expect(after.stored.folderModeEnded).toBe(true);
    // Unrelated settings stay.
    expect(after.stored.absUrl).toBe("http://127.0.0.1:9/abs");
    // The removal for the folder is dropped - the helper cannot reach that
    // folder - and both copies for the helper's player are kept, waiting for
    // their player rather than for a folder: the old version stamped every
    // job with the folder once one was chosen, even when the helper copied.
    const job = () => page.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" }))
      .then((r) => r.data);
    await expect.poll(async () => (await job()).queue.map((j) => j.id)).toEqual([2, 3]);
    expect((await job()).paused).toMatchObject({ why: "player" });
    const kept = (await leftovers(page)).stored.jobsSaved.queue;
    expect(kept.map((j) => j.target)).toEqual([
      { devicePath: "/media/CLIP", subdir: "AUDIOBOOKS" },
      { devicePath: "/media/CLIP", subdir: "AUDIOBOOKS" }]);
    await page.close();
  });

  test("the popup says Chrome now needs the helper, and how to install it", async () => {
    const pop = await ctx.newPage();
    await pop.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await expect(pop.locator("#setupTitle")).toHaveText("Install the helper app", { timeout: 20_000 });
    await expect(pop.locator("#setupNote")).toContainText("Chrome now needs the helper app");
    await expect(pop.locator("#setupGet")).toBeVisible();
    await expect(pop.locator("#setupSteps")).toContainText("python3 install.py");
    // Nothing points at a folder in Settings any more.
    await expect(pop.locator("body")).not.toContainText("choose your player's folder");
    await shot(pop.locator("body"), "popup-folder-mode-ended");
    await pop.close();
  });

  test("Settings says the same above the install steps", async () => {
    const page = await optionsPage(ctx);
    await expect(page.locator("#sum-helper")).toHaveText("Not installed", { timeout: 20_000 });
    await expect(page.locator("#folderGone")).toContainText("Chrome now needs the helper app");
    await expect(page.locator("#helperGet")).toBeVisible();
    await expect(page.locator("#sec-folder")).toHaveCount(0);
    await shot(page.locator("#sec-helper"), "options-folder-mode-ended");
    await page.close();
  });

  test("once the helper answers, the note goes", async () => {
    // Install the helper into this same profile, then start again.
    await ctx.close();
    const dir = join(profile, "NativeMessagingHosts");
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, `${HOST_NAME}.json`), JSON.stringify({
      name: HOST_NAME, description: "Audiobookshelf Helper native host (test)",
      path: resolve(root, "native/absh_host.py"), type: "stdio",
      allowed_origins: [`chrome-extension://${EXT_ID}/`],
    }));
    ctx = await launch(profile);
    const page = await optionsPage(ctx);
    await expect(page.locator("#sum-helper")).not.toHaveText(/Asking|Not installed/, { timeout: 20_000 });
    await expect(page.locator("#folderGone")).toHaveText("");
    await expect.poll(async () => (await leftovers(page)).stored.folderModeEnded).toBeUndefined();
    await page.close();
  });

  test("a version with no folder mode to clear says nothing of it", async () => {
    const other = await launch(mkdtempSync(join(tmpdir(), "absh-e2e-plain-")));
    try {
      const pop = await other.newPage();
      await pop.goto(`chrome-extension://${EXT_ID}/popup.html`);
      await expect(pop.locator("#setupTitle")).toHaveText("Install the helper app", { timeout: 20_000 });
      await expect(pop.locator("#setupNote")).toHaveText("");
      await expect(pop.locator("#setupNote")).toBeHidden();
    } finally {
      await other.close();
    }
  });
});

/* The old version opened absh-folder on every ping, folder chosen or not, so
 * nearly every Chrome install has the database, empty. That alone is no sign
 * folder mode was used: it is cleared without a word. */
test.describe("after Chrome's folder mode was taken out, for someone who never used it", () => {
  test.skip(({ browserName }) => browserName !== "chromium",
            "chromium project only - needs --load-extension");

  let ctx;

  test.beforeAll(async () => {
    const profile = mkdtempSync(join(tmpdir(), "absh-e2e-emptydb-"));
    ctx = await launch(profile);
    const page = await optionsPage(ctx);
    // What the old folder.js's ping left: the database and its store, no folder.
    await page.evaluate(() => new Promise((res, rej) => {
      const r = indexedDB.open("absh-folder", 1);
      r.onupgradeneeded = () => r.result.createObjectStore("handles");
      r.onerror = () => rej(r.error);
      r.onsuccess = () => { r.result.close(); res(); };
    }));
    expect(await page.evaluate(async () => (await indexedDB.databases()).map((d) => d.name)))
      .toContain("absh-folder");
    await page.close();
    await ctx.close();
    ctx = await launch(profile);
  });

  test.afterAll(async () => { await ctx?.close(); });

  test("the empty database goes, and nothing is said", async () => {
    const page = await optionsPage(ctx);
    await page.evaluate(() => chrome.runtime.sendMessage({ type: "jobState" }));
    const after = await page.evaluate(async () => ({
      ended: (await chrome.storage.local.get("folderModeEnded")).folderModeEnded,
      dbs: (await indexedDB.databases()).map((d) => d.name),
    }));
    expect(after.dbs).not.toContain("absh-folder");
    expect(after.ended).toBeUndefined();
    await expect(page.locator("#sum-helper")).toHaveText("Not installed", { timeout: 20_000 });
    await expect(page.locator("#folderGone")).toHaveText("");
    const pop = await ctx.newPage();
    await pop.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await expect(pop.locator("#setupTitle")).toHaveText("Install the helper app", { timeout: 20_000 });
    await expect(pop.locator("#setupNote")).toBeHidden();
    await pop.close();
    await page.close();
  });
});

test.describe("before access is granted", () => {
  test.skip(({ browserName }) => browserName !== "chromium",
            "chromium project only - needs --load-extension");

  let ctx, srv, absUrl, dev, lib;

  test.beforeAll(async () => {
    ({ srv } = await startAbs());
    absUrl = `http://127.0.0.1:${srv.address().port}${BASE}`;
    ({ lib, dev } = makeLibrary());
    ctx = await launch(makeProfile(null));      // no seeded grant
    await (await configure(ctx, { absUrl, dev, lib })).close();
  });

  test.afterAll(async () => { await ctx?.close(); srv?.close(); });

  test("the options page says access is missing and offers the button", async () => {
    const page = await ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    await expect(page.locator("#permState")).toContainText("Not granted yet");
    await expect(page.locator("#permState")).toContainText(new URL(absUrl).origin);
    await expect(page.locator("#grant")).toBeEnabled();
    await page.close();
  });

  test("the popup still works: the helper talks to the server, not the page", async () => {
    // Reading the library needs no browser permission at all now - the helper
    // holds the Audiobookshelf client. The grant is only for the in-page UI.
    const page = await ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await expect(page.locator("#status")).toContainText("helper ok", { timeout: 20_000 });
    await expect(page.locator("#list li")).toHaveCount(BOOKS.length);
    await page.close();
  });

  test("no content script is registered without the grant", async () => {
    const page = await ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    const scripts = await page.evaluate(() =>
      chrome.scripting.getRegisteredContentScripts().catch(() => []));
    expect(scripts).toEqual([]);
    await page.close();
  });

  test("a saved naming template is what the page shows next time", async () => {
    // It carries a default in the markup, and the page used to fill only
    // empty fields from storage - so it showed the default on every load, and
    // the next Save wrote it back over what the user had chosen.
    const page = await ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    await page.waitForFunction(
      () => (document.getElementById("permState")?.textContent || "") !== "",
      null, { timeout: 15_000 });
    // Naming works, so its row starts closed.
    await expect(page.locator("#sec-naming")).toHaveAttribute("data-state", "ok");
    await expect(page.locator("#folderTemplate")).toBeHidden();
    await page.click("#sec-naming .sec-head");
    await page.fill("#folderTemplate", "{title}");
    await page.click("#saveNaming");
    // Saying what changed, not just that something did.
    await expect(page.locator("#msgNaming")).toHaveText("Saved folder template.");
    await expect(page.locator("#sum-naming")).toHaveText("{title} · .m4b → .m4a · asks about embedding tags");

    await page.reload();
    await expect(page.locator("#folderTemplate")).toHaveValue("{title}");
    await page.close();
  });

  test("the folder on the player is set in the popup and kept", async () => {
    const page = await popupPage(ctx);
    if (await page.locator("#playerPanel").isHidden()) await page.click("#playerToggle");
    await page.fill("#subdir", "BOOKS");
    await expect.poll(() => stored(page, "subdir"), { timeout: 5_000 }).toBe("BOOKS");
    await page.close();
    const again = await popupPage(ctx);
    await expect(again.locator("#subdir")).toHaveValue("BOOKS");
    await again.close();
  });
});

/* ------------------------------------------------------------ helper updates
 *
 * A stand-in for GitHub's release endpoints - as much as the helper reads -
 * so what the options page shows is decided here rather than by whatever was
 * last published. Counts its requests, so a test can say what a visit costs.
 *
 * A release given a `dir` serves every file in it - the archive, SHA256SUMS
 * and its signature, as signedRelease() writes them. One without carries only
 * a placeholder archive, for a release that is looked at and never installed.
 * A release's `hold` keeps its archive's download waiting that many
 * milliseconds, as a slow line would. */
const REPO = /^REPO = "([^"]+)"/m.exec(readFileSync(resolve(root, "absh/update.py"), "utf8"))[1];
const ASSET = (tag) => `audiobookshelf-helper-app-${tag.replace(/^v/, "")}.zip`;

function startFeed(releases) {
  const requests = [];
  const filesOf = (r) => (r.dir ? readdirSync(r.dir) : [ASSET(r.tag)]);
  return new Promise((res) => {
    const srv = createServer((req, rep) => {
      requests.push(req.url);
      const json = (obj) => {
        rep.writeHead(200, { "Content-Type": "application/json" });
        rep.end(JSON.stringify(obj));
      };
      const host = req.headers.host;
      const release = (r) => ({
        tag_name: r.tag, prerelease: r.prerelease, draft: false,
        assets: filesOf(r).map((name) => ({
          name, browser_download_url: `http://${host}/dl/${r.tag}/${name}`
        }))
      });
      const path = req.url.split("?")[0];
      const base = `/repos/${REPO}/releases`;
      if (path === base) return json(releases.map(release));
      if (path.startsWith(`${base}/tags/`)) {
        const r = releases.find((x) => x.tag === path.slice(`${base}/tags/`.length));
        if (r) return json(release(r));
      }
      const [, tag, name] = /^\/dl\/([^/]+)\/([^/]+)$/.exec(path) || [];
      const r = releases.find((x) => x.tag === tag && x.dir);
      if (r && filesOf(r).includes(name)) {
        const body = readFileSync(join(r.dir, name));
        const serve = () => {
          rep.writeHead(200, { "Content-Type": "application/octet-stream",
                               "Content-Length": String(body.length) });
          rep.end(body);
        };
        if (r.hold && name === ASSET(r.tag)) return void setTimeout(serve, r.hold);
        return serve();
      }
      rep.writeHead(404); rep.end("no");
    });
    srv.listen(0, "127.0.0.1", () => res({
      srv, requests, api: `http://127.0.0.1:${srv.address().port}`,
      listings: () => requests.filter((u) => u.split("?")[0].endsWith("/releases")).length
    }));
  });
}

/** A signed release in `dir`, made with the Python suite's own helpers and a
 *  throwaway key, and the KEYS line an installation needs to trust it. The
 *  key never leaves the one python process that makes and uses it. */
function signedRelease(dir, tag) {
  mkdirSync(dir, { recursive: true });
  const out = execFileSync("python3", ["-c", `
import json, sys
from pathlib import Path
sys.path[:0] = ["tests/python", "."]
import test_update as T
from absh import signing
out, tag = Path(sys.argv[1]), sys.argv[2]
blob = T.build_native_zip(out / "build.zip", tag.lstrip("v")).read_bytes()
(out / "build.zip").unlink()
name = T.native_name(tag)
(out / name).write_bytes(blob)
manifest = signing.make_manifest(tag, {name: T.sha(blob)})
(out / signing.MANIFEST_NAME).write_bytes(manifest)
(out / signing.SIGNATURE_NAME).write_bytes(
    signing.sign_manifest((T.TRUSTED,), manifest).encode())
print(json.dumps(T.pin_line(T.TRUSTED)))
`, dir, tag], { cwd: root, encoding: "utf8" });
  return `KEYS = ${out.trim()}\n`;
}

/** What the installation at `dir` says about why it cannot update itself -
 *  asked of absh itself, so the test compares against the real sentence. */
function refuseReason(dir) {
  return execFileSync("python3", ["-c",
    "import sys; from pathlib import Path; from absh import update\n" +
    "print(update.refuse_reason(Path(sys.argv[1])))", dir],
  { cwd: root, encoding: "utf8" }).trim();
}

/** Set environment for the helpers a browser will spawn, and put it back. */
function withEnv(vars) {
  const saved = Object.fromEntries(Object.keys(vars).map((k) => [k, process.env[k]]));
  const apply = (vals) => {
    for (const [k, v] of Object.entries(vals)) {
      if (v === undefined) delete process.env[k]; else process.env[k] = v;
    }
  };
  apply(vars);
  return () => apply(saved);
}

async function optionsPage(ctx) {
  const page = await ctx.newPage();
  await page.goto(`chrome-extension://${EXT_ID}/options.html`);
  return page;
}

/* Access is for the server in use. When the URL moves to another origin, the
 * grant for the old one is given back and its page scripts go with it. */
test.describe("when the server URL changes", () => {
  test.skip(({ browserName }) => browserName !== "chromium",
            "chromium project only - needs --load-extension");

  let ctx, srv, absUrl;

  test.beforeAll(async () => {
    ({ srv } = await startAbs());
    absUrl = `http://127.0.0.1:${srv.address().port}${BASE}`;
    const { dev } = makeLibrary();
    ctx = await launch(makeProfile(`${new URL(absUrl).origin}/*`));
    await (await configure(ctx, { absUrl, dev })).close();
  });

  test.afterAll(async () => { await ctx?.close(); srv?.close(); });

  test("a path on the same server keeps the grant; another server gives it back", async () => {
    const origin = `${new URL(absUrl).origin}/*`;
    const page = await optionsPage(ctx);
    const state = () => page.evaluate(async () => ({
      origins: (await chrome.permissions.getAll()).origins,
      scripts: (await chrome.scripting.getRegisteredContentScripts()).map((s) => s.matches[0]),
    }));
    await expect.poll(state).toEqual({ origins: [origin], scripts: [`${absUrl}/*`, `${absUrl}/*`] });

    // Same origin, another path: still this server's access.
    const other = absUrl.replace(BASE, "/abs");
    await page.evaluate((u) => chrome.storage.local.set({ absUrl: u }), other);
    await expect.poll(state).toEqual({ origins: [origin], scripts: [`${other}/*`, `${other}/*`] });

    // Another origin: the old grant is removed, and nothing stays registered.
    await page.evaluate((u) => chrome.storage.local.set({ absUrl: u }),
                        `http://localhost:${srv.address().port}${BASE}`);
    await expect.poll(state).toEqual({ origins: [], scripts: [] });
    await page.close();
  });

  /* A pattern with no port covers every port in Chrome, and Firefox's match
   * patterns have no ports at all. So a grant for http://127.0.0.1/* is the
   * one a server at http://127.0.0.1:<port> runs on, and adding a port, or
   * changing it, must not give it back. */
  test("the same host with a port added or changed keeps the grant", async () => {
    const { dev } = makeLibrary();
    const portless = "http://127.0.0.1/*";
    const ctx2 = await launch(makeProfile(portless));
    try {
      await (await configure(ctx2, { absUrl: "http://127.0.0.1/abs", dev })).close();
      const page = await optionsPage(ctx2);
      const state = () => page.evaluate(async () => ({
        origins: (await chrome.permissions.getAll()).origins,
        scripts: (await chrome.scripting.getRegisteredContentScripts()).map((s) => s.matches[0]),
      }));
      await expect.poll(state).toEqual({ origins: [portless],
        scripts: ["http://127.0.0.1/abs/*", "http://127.0.0.1/abs/*"] });

      // A port added.
      await page.evaluate((u) => chrome.storage.local.set({ absUrl: u }), absUrl);
      await expect.poll(state).toEqual({ origins: [portless], scripts: [`${absUrl}/*`, `${absUrl}/*`] });

      // The port changed.
      const moved = absUrl.replace(`:${srv.address().port}`, ":13999");
      await page.evaluate((u) => chrome.storage.local.set({ absUrl: u }), moved);
      await expect.poll(state).toEqual({ origins: [portless], scripts: [`${moved}/*`, `${moved}/*`] });
      await page.close();
    } finally {
      await ctx2.close();
    }
  });

  /* A grant made with no port and one made with a port are both the old
   * server's. Giving back only the one the URL named kept the other for
   * good, and with it access to a server the extension no longer uses. */
  test("another host gives back every grant the old host had", async () => {
    const { dev } = makeLibrary();
    const port = srv.address().port;
    const held = ["http://127.0.0.1/*", `http://127.0.0.1:${port}/*`];
    const ctx2 = await launch(makeProfile(held));
    try {
      await (await configure(ctx2, { absUrl, dev })).close();
      const page = await optionsPage(ctx2);
      const origins = () => page.evaluate(async () => (await chrome.permissions.getAll()).origins.sort());
      await expect.poll(origins).toEqual(held.sort());
      await page.evaluate((u) => chrome.storage.local.set({ absUrl: u }), `http://localhost:${port}${BASE}`);
      await expect.poll(origins).toEqual([]);
      await page.close();
    } finally {
      await ctx2.close();
    }
  });
});

/* Plain http to a server on another machine is allowed - home networks are
 * full of them - but the API key then crosses the network readable. Both
 * places that name the server say so. */
test.describe("a server reached over plain http", () => {
  test.skip(({ browserName }) => browserName !== "chromium",
            "chromium project only - needs --load-extension");

  let ctx;
  const shot = async (loc, name) => {
    if (!process.env.ABSH_SHOTS) return;
    await loc.page().emulateMedia({ colorScheme: "light" });
    await loc.screenshot({ path: join(process.env.ABSH_SHOTS, `${name}.png`) });
    await loc.page().emulateMedia({ colorScheme: "dark" });
    await loc.screenshot({ path: join(process.env.ABSH_SHOTS, `${name}-dark.png`) });
    await loc.page().emulateMedia({ colorScheme: "light" });
  };

  test.beforeAll(async () => {
    ctx = await launch(makeProfile(null));
    const { dev } = makeLibrary();
    await (await configure(ctx, { absUrl: "http://media.example:13378", dev })).close();
  });

  test.afterAll(async () => { await ctx?.close(); });

  test("Settings and the popup say the key travels unencrypted", async () => {
    const page = await optionsPage(ctx);
    await expect(page.locator("#sum-server")).toContainText("key sent unencrypted");
    await expect(page.locator("#sec-server")).toHaveAttribute("data-state", "warn");
    await expect(page.locator("#clearWarn")).toContainText("unencrypted");
    await shot(page.locator("#sec-server"), "options-server-http");

    // Typing an https address takes the warning away before it is saved.
    await page.fill("#absUrl", "https://media.example");
    await expect(page.locator("#clearWarn")).toHaveText("");
    await page.fill("#absUrl", "http://localhost:13378");
    await expect(page.locator("#clearWarn")).toHaveText("");
    await page.close();

    const pop = await ctx.newPage();
    await pop.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await expect(pop.locator("#libPlain")).toHaveText("Unencrypted http", { timeout: 20_000 });
    await shot(pop.locator(".ends"), "popup-server-http");
    await pop.close();
  });

  test("a server on this computer, or on https, gets no warning", async () => {
    const page = await optionsPage(ctx);
    for (const absUrl of ["https://media.example", "http://127.0.0.1:13378"]) {
      await page.evaluate((u) => chrome.storage.local.set({ absUrl: u }), absUrl);
      const pop = await ctx.newPage();
      await pop.goto(`chrome-extension://${EXT_ID}/popup.html`);
      await expect(pop.locator("#libName")).toHaveText(new URL(absUrl).host);
      await expect(pop.locator("#libPlain")).toHaveText("");
      await pop.close();
    }
    await page.close();
  });
});

/* This repository is a git checkout, so the helper every other test runs is
 * one that must not update itself - the state every developer is in. */
test.describe("the helper's version, from a checkout", () => {
  test.skip(({ browserName }) => browserName !== "chromium",
            "chromium project only - needs --load-extension and a native host");

  let ctx, srv, feed, restoreEnv;

  test.beforeAll(async () => {
    ({ srv } = await startAbs());
    const absUrl = `http://127.0.0.1:${srv.address().port}${BASE}`;
    const { lib, dev } = makeLibrary();
    feed = await startFeed([{ tag: "v1.0.0-alpha.9", prerelease: true }]);
    // A named device root is watched by looking, on every platform - see
    // mounts.is_polling - which makes "this helper polls" deterministic here.
    restoreEnv = withEnv({ ABSH_UPDATE_API: feed.api, ABSH_DEVICE_ROOTS: dev });
    ctx = await launch(makeProfile(`${absUrl}/*`));
    await (await configure(ctx, { absUrl, dev, lib })).close();
  });

  test.afterAll(async () => {
    await ctx?.close();
    srv?.close();
    feed?.srv.close();
    restoreEnv?.();
  });

  test("the options page shows the version, and why it cannot update itself", async () => {
    const page = await optionsPage(ctx);
    await expect(page.locator("#helperVersion")).toHaveText("Helper version dev",
                                                            { timeout: 20_000 });
    // The helper's own reason, and what the latest release is regardless.
    await expect(page.locator("#updateState")).toContainText("git checkout");
    await expect(page.locator("#updateState")).toContainText("v1.0.0-alpha.9");
    // No button that could only fail.
    await expect(page.locator("#sum-helper")).toHaveText("dev · can't update itself");
    await page.click("#sec-helper .sec-head");
    await expect(page.locator("#update")).toBeHidden();
    await expect(page.locator("#checkUpdate")).toBeVisible();
    await page.close();
  });

  test("asks the release feed once a day, not once a visit", async () => {
    // configure() opened the page once already; that was the day's check.
    await expect.poll(() => feed.listings(), { timeout: 20_000 }).toBe(1);
    for (let i = 0; i < 2; i++) {
      const page = await optionsPage(ctx);
      await expect(page.locator("#updateState")).toContainText("v1.0.0-alpha.9",
                                                               { timeout: 20_000 });
      await page.close();
    }
    expect(feed.listings()).toBe(1);

    // Asking is always allowed.
    const page = await optionsPage(ctx);
    await expect(page.locator("#checkUpdate")).toBeEnabled({ timeout: 20_000 });
    await page.click("#sec-helper .sec-head");
    await page.click("#checkUpdate");
    await expect.poll(() => feed.listings(), { timeout: 20_000 }).toBe(2);
    await expect(page.locator("#checkedAt")).toContainText("Checked");
    await page.close();
  });

  test("says a newly plugged-in player can take a moment, when the helper polls", async () => {
    const page = await popupPage(ctx);
    await page.click("#playerToggle");
    await expect(page.locator("#pollNote")).toBeVisible({ timeout: 20_000 });
    await expect(page.locator("#pollNote")).toContainText("couple of seconds");
    await page.close();
  });
});

/* The whole update, through the browser: a real installed copy, a release
 * feed offering a newer one, the button, and then proof that the helper
 * answering afterwards is the new one - which only a fresh process can be,
 * since the old one holds the old code in memory. */
/* Longer than the background's PING_SECONDS, which is what a ping held behind
 * the update used to be given before the helper was dropped as stuck. */
const UPDATE_HOLD = 18_000;

test.describe("updating an installed helper from the options page", () => {
  test.skip(({ browserName }) => browserName !== "chromium",
            "chromium project only - needs --load-extension and a native host");

  let ctx, srv, feed, restoreEnv, install, pinned;

  test.beforeAll(async () => {
    ({ srv } = await startAbs());
    const absUrl = `http://127.0.0.1:${srv.address().port}${BASE}`;
    const { lib, dev } = makeLibrary();

    // The newer release, signed with a throwaway key...
    const base = mkdtempSync(join(tmpdir(), "absh-installed-"));
    const releaseDir = join(base, "v1.0.0-alpha.2");
    pinned = signedRelease(releaseDir, "v1.0.0-alpha.2");

    // ...and an installation as install.py leaves one, trusting that key: the
    // package beside the host script, stamped with the release it came from.
    install = join(base, "install");
    mkdirSync(join(install, "absh"), { recursive: true });
    copyFileSync(resolve(root, "native/absh_host.py"), join(install, "absh_host.py"));
    for (const f of readdirSync(resolve(root, "absh")).filter((n) => n.endsWith(".py"))) {
      copyFileSync(resolve(root, "absh", f), join(install, "absh", f));
    }
    writeFileSync(join(install, "absh", "version.py"),
                  'RELEASE = "1.0.0-alpha.1"\n\n\ndef release():\n    return RELEASE\n\n\n' +
                  'def is_release():\n    return RELEASE != "dev"\n');
    writeFileSync(join(install, "absh", "release_keys.py"), pinned);

    // Registered the way install.py registers one: the browser starts a
    // launcher that execs an absolute interpreter on the script.
    const python = execFileSync("python3", ["-c", "import sys; print(sys.executable)"],
                                { encoding: "utf8" }).trim();
    const launcher = join(base, "absh_host.sh");
    writeFileSync(launcher, `#!/bin/sh\nexec "${python}" "${join(install, "absh_host.py")}" "$@"\n`);
    chmodSync(launcher, 0o755);

    // Its download takes longer than the extension waits for a ping.
    feed = await startFeed([{ tag: "v1.0.0-alpha.2", prerelease: true, dir: releaseDir,
                              hold: UPDATE_HOLD },
                            { tag: "v1.0.0-alpha.1", prerelease: true }]);
    // No named device root: on Linux the helper is then told about mounts by
    // the kernel, so the polling note must stay away.
    restoreEnv = withEnv({ ABSH_UPDATE_API: feed.api, ABSH_DEVICE_ROOTS: undefined });
    ctx = await launch(makeProfile(`${absUrl}/*`, launcher));
    await (await configure(ctx, { absUrl, dev, lib })).close();
  });

  test.afterAll(async () => {
    await ctx?.close();
    srv?.close();
    feed?.srv.close();
    restoreEnv?.();
  });

  test("the popup mentions it in one line", async () => {
    const page = await ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await expect(page.locator("#updateHint"))
      .toHaveText("Helper v1.0.0-alpha.2 is available - update it in Settings",
                  { timeout: 20_000 });
    await page.close();
  });

  test("a copy that pins no signing key says so, in the helper's words, with no button",
       async () => {
    // What every copy built before the maintainer pins a key will show.
    const keys = join(install, "absh", "release_keys.py");
    writeFileSync(keys, "KEYS = []\n");
    try {
      const why = refuseReason(install);
      expect(why).toContain("pins no release-signing key");
      const page = await optionsPage(ctx);
      await expect(page.locator("#updateState"))
        .toHaveText(`v1.0.0-alpha.2 (prerelease) is available, but it can't be installed ` +
                    `from here: ${why}`, { timeout: 20_000 });
      await expect(page.locator("#update")).toBeHidden();
      await page.close();
    } finally {
      writeFileSync(keys, pinned);
    }
  });

  test("the options page offers it, installs it, and the new helper answers", async () => {
    test.setTimeout(120_000);
    const page = await ctx.newPage();
    // The update's port is one the background also tells about the copy
    // queue and the shelf, unasked, as it tells every open popup. Those
    // arrive here, mid-update, as they would when a copy is running.
    await page.addInitScript(() => {
      const connect = chrome.runtime.connect.bind(chrome.runtime);
      chrome.runtime.connect = (...args) => {
        const port = connect(...args);
        const heard = [];
        const listen = port.onMessage.addListener.bind(port.onMessage);
        port.onMessage.addListener = (fn) => { heard.push(fn); listen(fn); };
        const post = port.postMessage.bind(port);
        port.postMessage = (m) => {
          post(m);
          if (!m || m.type !== "update") return;
          setTimeout(() => {
            for (const fn of heard) {
              fn({ event: "job", job: { current: null, queue: [], last: null } }, port);
              fn({ event: "status", status: { both: [], serverOnly: [], deviceOnly: [] } }, port);
              fn({ ok: false, error: "an answer to someone else", rid: m.rid + 1000 }, port);
            }
          }, 0);
        };
        return port;
      };
    });
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    await expect(page.locator("#helperVersion")).toHaveText("Helper version 1.0.0-alpha.1",
                                                            { timeout: 20_000 });
    await expect(page.locator("#updateState"))
      .toContainText("v1.0.0-alpha.2 (prerelease) is available", { timeout: 20_000 });
    if (process.platform === "linux") await expect(page.locator("#pollNote")).toBeHidden();

    const btn = page.locator("#update");
    await expect(btn).toHaveText("Update to v1.0.0-alpha.2");
    await btn.click();

    await expect(page.locator("#updateSteps li").first()).toContainText("signed by trusted key");
    await expect(page.locator("#updateSteps")).toContainText("downloading");

    // Mid-update, the popup says so at once rather than sit at "Checking the
    // helper…", and a page asking about the helper meanwhile - which the
    // helper holds behind the update - gets its answer when the update is
    // done, from the new helper, instead of having the old one killed as
    // stuck halfway through replacing itself.
    const during = await ctx.newPage();
    await during.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await expect(during.locator("#setupTitle")).toHaveText("The helper is updating",
                                                           { timeout: 10_000 });
    await expect(during.locator("#setupRetry")).toBeVisible();
    if (process.env.ABSH_SHOTS) {
      await during.locator("body").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-helper-updating.png") });
      await during.emulateMedia({ colorScheme: "dark" });
      await during.locator("body").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-helper-updating-dark.png") });
      await during.emulateMedia({ colorScheme: "light" });
    }
    await during.evaluate(() => {
      window.asked = chrome.runtime.sendMessage({ type: "updateStatus", peek: true });
    });
    await expect(page.locator("#updateState"))
      .toContainText("Updated to v1.0.0-alpha.2", { timeout: 90_000 });
    const asked = await during.evaluate(() => window.asked);
    expect(asked.ok).toBe(true);
    expect(asked.data.helper.release).toBe("1.0.0-alpha.2");
    await during.close();
    // Reported by a helper started after the swap: the old process could only
    // ever have said alpha.1.
    await expect(page.locator("#helperVersion")).toHaveText("Helper version 1.0.0-alpha.2");
    await expect(page.locator("#update")).toBeHidden();
    expect(readFileSync(join(install, "absh", "version.py"), "utf8"))
      .toContain('"1.0.0-alpha.2"');

    // And the rest of the extension carries on against the new helper.
    const popup = await ctx.newPage();
    await popup.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await expect(popup.locator("#status")).toContainText("helper ok (1.0.0-alpha.2",
                                                         { timeout: 20_000 });
    await expect(popup.locator("#updateHint")).toBeHidden();
    await popup.close();
    await page.close();
  });
});
