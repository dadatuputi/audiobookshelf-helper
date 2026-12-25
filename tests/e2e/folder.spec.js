/* Chrome without the helper: the extension writing to a folder itself.
 *
 * A headless browser cannot drive the native folder picker. What it can do
 * is hand the extension a real FileSystemDirectoryHandle from somewhere else
 * and let everything after the picker run for real:
 *
 *  - the origin private file system (navigator.storage.getDirectory()) is a
 *    real browser filesystem with the same handle API, and is always granted
 *    - the stand-in for a player whose folder the user picked and allowed;
 *  - a real directory dropped onto the options page (over CDP) gives a real
 *    local handle that Chrome has granted read access to and not write - the
 *    state a picked folder is in after Chrome restarts, which is the
 *    "allow access again" path.
 *
 * Either one is stored through ABSH_FOLDER.saveHandle, the very function the
 * Choose button calls with the picker's answer, so nothing in the shipped
 * extension exists for these tests: the only step skipped is the dialog.
 * That the Choose button does open Chrome's picker is checked separately,
 * through CDP's file-chooser interception.
 *
 * And the helper is the reference: the same books go through the real helper
 * into a real directory, and through the folder backend into the browser's
 * filesystem, and the two results are compared file for file. */
import { test, expect, chromium } from "@playwright/test";
import { createServer } from "node:http";
import {
  mkdtempSync, mkdirSync, writeFileSync, readFileSync, readdirSync, statSync, existsSync
} from "node:fs";
import { tmpdir } from "node:os";
import { resolve, join, dirname, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { createHash } from "node:crypto";

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, "../..");
const distChrome = resolve(root, "extension/dist/chrome");
const identity = JSON.parse(readFileSync(resolve(root, "extension/identity.json"), "utf8"));
const HOST_NAME = identity.hostName;
const EXT_ID = (() => {
  const hex = createHash("sha256").update(Buffer.from(identity.chromeKey, "base64"))
    .digest("hex").slice(0, 32);
  return [...hex].map((c) => String.fromCharCode(97 + parseInt(c, 16))).join("");
})();
const LAUNCH = process.env.ABSH_CHROMIUM_PATH
  ? { executablePath: process.env.ABSH_CHROMIUM_PATH }
  : { channel: "chromium" };
// No test reaches GitHub; see extension.spec.js.
process.env.ABSH_UPDATE_API = "http://127.0.0.1:9";

const RUNNER = readFileSync(resolve(root, "tests/js/parity-runner.js"), "utf8");
const fixture = (n) => JSON.parse(readFileSync(resolve(root, "tests/fixtures/parity", n), "utf8"));

const OPTIONS = `chrome-extension://${EXT_ID}/options.html`;
const POPUP = `chrome-extension://${EXT_ID}/popup.html`;
const BASE = "/audiobookshelf";

/* ----------------------------------------------------------- the server */

function m4aWithTags(title, author) {
  const atom = (name, payload) => {
    const head = Buffer.alloc(8);
    head.writeUInt32BE(payload.length + 8, 0);
    head.write(name, 4, "latin1");
    return Buffer.concat([head, payload]);
  };
  const data = (text) => {
    const pre = Buffer.alloc(8);
    pre.writeUInt32BE(1, 0);
    return atom("data", Buffer.concat([pre, Buffer.from(text, "utf8")]));
  };
  const ilst = Buffer.concat([atom("\xa9nam", data(title)), atom("aART", data(author))]);
  const meta = atom("meta", Buffer.concat([Buffer.alloc(4), atom("ilst", ilst)]));
  return Buffer.concat([atom("ftyp", Buffer.from("M4A ")), atom("moov", atom("udta", meta))]);
}

const padded = (title, author, n = 2048) => {
  const t = m4aWithTags(title, author);
  return Buffer.concat([t, Buffer.alloc(n - t.length, 7)]);
};

/* A book's audio files, as the server lists them (paths in the book's own
 * folder) and serves them, one download each. A book with no parts is one
 * tagged .m4b. */
const HOBBIT = [
  ["Disc 1/01 - An Unexpected Party.m4b", Buffer.from(Array.from({ length: 2304 }, (_, i) => i % 256))],
  ["Disc 1/02 - Roast Mutton.m4b", Buffer.from(Array.from({ length: 1400 }, (_, i) => i % 200))],
  ["Disc 2/10 - A Warm Welcome.m4b", Buffer.alloc(3000, "x")],
];

const BOOKS = [
  { id: "bk1", title: "Redwall", author: "Brian Jacques" },
  { id: "bk2", title: "Holes", author: "Louis Sachar" },
  { id: "bk3", title: "The Hobbit", author: "J.R.R. Tolkien", parts: HOBBIT },
];

const partsOf = (b) => b.parts || [[`${b.title}.m4b`, padded(b.title, b.author)]];

/** GET /api/items/:id?expanded=1, as far as a copy reads it: each audio
 *  file with its inode, and the library files, a cover among them. */
const fullItem = (b) => {
  const meta = (rel, body) => ({ filename: rel.split("/").pop(), relPath: rel, size: body.length,
                                 mtimeMs: 1700000000000, path: `/audiobooks/${b.title}/${rel}` });
  const parts = partsOf(b);
  return {
    id: b.id,
    media: { audioFiles: parts.map(([rel, body], i) => ({ ino: `${b.id}-${i}`, index: i + 1,
                                                           metadata: meta(rel, body) })) },
    libraryFiles: parts.map(([rel, body], i) => ({ ino: `${b.id}-${i}`, fileType: "audio",
                                                   metadata: meta(rel, body) }))
      .concat([{ ino: `${b.id}-cover`, fileType: "image", metadata: meta("cover.jpg", Buffer.from("jpeg")) }]),
  };
};

/** Milliseconds to hold a book's download, by id. */
const DOWNLOAD_DELAY = {};

function startAbs() {
  const uploads = [];
  return new Promise((res) => {
    const srv = createServer((req, rep) => {
      const send = (obj) => {
        rep.writeHead(200, { "Content-Type": "application/json" });
        rep.end(JSON.stringify(obj));
      };
      if (!req.url.startsWith(BASE)) { rep.writeHead(404); return rep.end("no"); }
      const url = req.url.slice(BASE.length) || "/";
      if (req.method === "POST" && url.startsWith("/api/upload")) {
        const chunks = [];
        req.on("data", (c) => chunks.push(c));
        req.on("end", () => {
          const raw = Buffer.concat(chunks).toString("binary");
          const field = (n) => (new RegExp(`name="${n}"\\r\\n\\r\\n([^\\r]*)`).exec(raw) || [])[1];
          uploads.push({ names: [...raw.matchAll(/filename="([^"]+)"/g)].map((m) => m[1]),
                         title: field("title"), author: field("author"),
                         library: field("library"), folder: field("folder") });
          send({ id: "li_new" });
        });
        return;
      }
      if (url.startsWith("/api/me")) return send({ username: "tester" });
      const item = /^\/api\/items\/([^/?]+)(?:\?|\/file\/([^/?]+)\/download)/.exec(url);
      if (item) {
        const book = BOOKS.find((b) => b.id === item[1]);
        if (!book) { rep.writeHead(404); return rep.end("no"); }
        if (item[2] === undefined) return send(fullItem(book));
        const n = partsOf(book).findIndex((_, i) => `${book.id}-${i}` === item[2]);
        if (n < 0) { rep.writeHead(404); return rep.end("no"); }
        const [rel, body] = partsOf(book)[n];
        const go = () => {
          rep.writeHead(200, {
            "Content-Type": "audio/mp4",
            "Content-Disposition": `attachment; filename="${rel.split("/").pop()}"`,
            "Content-Length": String(body.length),
          });
          rep.end(body);
        };
        return DOWNLOAD_DELAY[book.id] ? void setTimeout(go, DOWNLOAD_DELAY[book.id]) : go();
      }
      const entity = (b) => ({ id: b.id, relPath: `${b.author}/${b.title}`, size: 2048,
                               media: { numTracks: 1, metadata: { title: b.title, authorName: b.author } } });
      if (url.includes("/personalized")) {
        return send([{ id: "recent", label: "Recent", type: "book", entities: BOOKS.map(entity), total: 3 }]);
      }
      if (url.includes("/items")) return send({ results: BOOKS.map(entity) });
      // A collection of every book, and the page that shows it: the heading
      // row the app draws, which is where the one button goes.
      if (url.startsWith("/api/collections/")) return send({ id: "col1", books: BOOKS.map(entity) });
      if (url.startsWith("/collection/")) {
        rep.writeHead(200, { "Content-Type": "text/html" });
        return rep.end('<!doctype html><html><body><div id="page-wrapper"><div class="row">' +
                       '<h1>Everything</h1><button>Play All</button></div></div></body></html>');
      }
      if (url.startsWith("/api/libraries/")) {
        return send({ library: { id: "lib1", folders: [{ id: "fol1", fullPath: "/audiobooks" }] } });
      }
      if (url.startsWith("/api/libraries")) {
        return send({ libraries: [{ id: "lib1", name: "Audiobooks", mediaType: "book" }] });
      }
      if (url.startsWith("/library/")) {
        rep.writeHead(200, { "Content-Type": "text/html" });
        const card = (b, i) => `<div class="shelf"><div id="book-card-${i}">` +
                               `<img alt="${b.title}, Cover" src="${BASE}/x.jpg"></div></div>`;
        return rep.end('<!doctype html><html><body><div id="app"><div id="toolbar"></div>' +
                       BOOKS.map(card).join("") + "</div><script>" +
                       `fetch(${JSON.stringify(BASE)} + "/api/libraries/lib1/personalized")` +
                       ".then(r => r.json());</script></body></html>");
      }
      rep.writeHead(404); rep.end("no");
    });
    srv.listen(0, "127.0.0.1", () => res({
      srv, uploads, absUrl: `http://127.0.0.1:${srv.address().port}${BASE}` }));
  });
}

/* ---------------------------------------------------------- the browser */

/** A profile with the server's origin granted (seeded: headless Chromium
 *  draws no permission bubble). The helper is registered only when asked -
 *  most of this file is about a machine that does not have it. */
function makeProfile(absUrl, { helper = false } = {}) {
  const profile = mkdtempSync(join(tmpdir(), "absh-folder-e2e-"));
  if (helper) {
    const dir = join(profile, "NativeMessagingHosts");
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, `${HOST_NAME}.json`), JSON.stringify({
      name: HOST_NAME, description: "test", path: resolve(root, "native/absh_host.py"),
      type: "stdio", allowed_origins: [`chrome-extension://${EXT_ID}/`] }));
  }
  const perms = { api: [], explicit_host: [`${new URL(absUrl).origin}/*`],
                  manifest_permissions: [], scriptable_host: [] };
  mkdirSync(join(profile, "Default"), { recursive: true });
  writeFileSync(join(profile, "Default", "Preferences"), JSON.stringify({
    extensions: { settings: { [EXT_ID]: { granted_permissions: perms, active_permissions: perms } } } }));
  return profile;
}

async function launch(profile) {
  const ctx = await chromium.launchPersistentContext(profile, {
    ...LAUNCH, headless: true,
    // Screenshots for the docs are taken at twice the pixels.
    ...(process.env.ABSH_SHOTS ? { deviceScaleFactor: 2 } : {}),
    args: [`--disable-extensions-except=${distChrome}`, `--load-extension=${distChrome}`] });
  if (!ctx.serviceWorkers().length) await ctx.waitForEvent("serviceworker", { timeout: 30_000 });
  return ctx;
}

async function optionsPage(ctx) {
  const page = await ctx.newPage();
  await page.goto(OPTIONS);
  await page.waitForFunction(() => (document.getElementById("permState")?.textContent || "") !== "",
                             null, { timeout: 15_000 });
  return page;
}

async function configure(ctx, absUrl, devicePath = "") {
  const page = await optionsPage(ctx);
  await page.fill("#absUrl", absUrl);
  await page.fill("#apiKey", "test-key");
  await page.click("#save");
  await expect(page.locator("#msg")).toContainText("Saved");
  // The helper's player path is chosen in the popup now; setup sets it directly.
  await page.evaluate((d) => chrome.storage.local.set({ devicePath: d }), devicePath);
  return page;
}

/** Store a folder of the origin private file system as the player's folder,
 *  through the same call the Choose button makes with the picker's answer. */
const useOpfsFolder = (page, name) => page.evaluate(async (name) => {
  const opfs = await navigator.storage.getDirectory();
  await ABSH_FOLDER.saveHandle(await opfs.getDirectoryHandle(name, { create: true }));
}, name);

const message = (page, msg) => page.evaluate((m) => chrome.runtime.sendMessage(m), msg);

/** {files: {path: size}, index: entries without timestamps} for an OPFS folder. */
const opfsState = (page, name) => page.evaluate(async (name) => {
  const opfs = await navigator.storage.getDirectory();
  const dev = await opfs.getDirectoryHandle(name, { create: true });
  const files = {};
  let index = null;
  const walk = async (d, parts) => {
    for await (const [n, h] of d.entries()) {
      const p = parts.concat(n);
      if (h.kind === "directory") await walk(h, p);
      else if (p.join("/") === ".absh/index.json") index = JSON.parse(await (await h.getFile()).text());
      else files[p.join("/")] = (await h.getFile()).size;
    }
  };
  await walk(dev, []);
  return { files, index };
}, name);

/** The same for a real directory, written by the helper. */
function dirState(dir) {
  const files = {};
  let index = null;
  const walk = (d) => {
    for (const n of readdirSync(d)) {
      const p = join(d, n);
      const rel = relative(dir, p).split(sep).join("/");
      if (statSync(p).isDirectory()) walk(p);
      else if (rel === ".absh/index.json") index = JSON.parse(readFileSync(p, "utf8"));
      else files[rel] = statSync(p).size;
    }
  };
  if (existsSync(dir)) walk(dir);
  return { files, index };
}

const entriesOf = (index) => Object.fromEntries(Object.entries((index && index.entries) || {})
  .map(([k, { syncedAt, ...rest }]) => [k, rest]));     // eslint-disable-line no-unused-vars

const opfsWrite = (page, name, rel, b64) => page.evaluate(async ([name, rel, b64]) => {
  let d = await (await navigator.storage.getDirectory()).getDirectoryHandle(name, { create: true });
  const parts = rel.split("/");
  for (const p of parts.slice(0, -1)) d = await d.getDirectoryHandle(p, { create: true });
  const w = await (await d.getFileHandle(parts[parts.length - 1], { create: true })).createWritable();
  await w.write(Uint8Array.from(atob(b64), (c) => c.charCodeAt(0)));
  await w.close();
}, [name, rel, b64]);

/* ===================================================================== */

test.describe("without the helper, the folder backend does what the helper does", () => {
  test.skip(({ browserName }) => browserName !== "chromium", "Chromium only - Firefox has no folder picker");

  let srv, uploads, absUrl, folderCtx, helperCtx, helperDev;

  test.beforeAll(async () => {
    ({ srv, uploads, absUrl } = await startAbs());
    // The reference: the real helper, into a real directory.
    helperDev = join(mkdtempSync(join(tmpdir(), "absh-folder-ref-")), "player");
    mkdirSync(helperDev);
    // The runner has nothing removable mounted, so name the temp device as the
    // volume to consider: the helper writes only to a place a player can be.
    process.env.ABSH_DEVICE_ROOTS = helperDev;
    helperCtx = await launch(makeProfile(absUrl, { helper: true }));
    await (await configure(helperCtx, absUrl, helperDev)).close();
    // The subject: no helper installed at all.
    folderCtx = await launch(makeProfile(absUrl));
    await (await configure(folderCtx, absUrl)).close();
  });

  test.afterAll(async () => {
    await folderCtx?.close();
    await helperCtx?.close();
    srv?.close();
    delete process.env.ABSH_DEVICE_ROOTS;
  });

  test("the options page offers it to Chrome users, and says what they give up", async () => {
    const page = await optionsPage(folderCtx);
    const box = page.locator("#folderBox");
    await expect(page.locator("#folder")).toHaveText("Folder");
    // Without the helper this is the only way to copy, so its row asks for you.
    await expect(page.locator("#sum-folder")).toHaveText("Not chosen · the helper isn't answering");
    await expect(box).toBeVisible();
    await expect(box).toContainText("If you can't install the helper, or would rather not");
    await expect(box).toContainText("Whenever the helper is installed and answering, it is used instead");
    await page.locator("#folderBox summary").first().click();
    for (const loss of ["Finding the player", "Plugging in and out", "Staying allowed",
                        "Free space", "command line"]) {
      await expect(box.locator("li", { hasText: loss })).toBeVisible();
    }
    // The helper reads the same tags folder mode does: no optional extra to name.
    await expect(box).not.toContainText("mutagen");
    if (process.env.ABSH_SHOTS) {
      const section = box.locator("..");
      await section.screenshot({ path: join(process.env.ABSH_SHOTS, "options-folder-without-helper.png") });
      await page.emulateMedia({ colorScheme: "dark" });
      await section.screenshot({ path: join(process.env.ABSH_SHOTS, "options-folder-without-helper-dark.png") });
      await page.emulateMedia({ colorScheme: "light" });
    }
    await expect(page.locator("#folderState")).toHaveText("No folder chosen.");
    await page.close();
  });

  test("Choose opens Chrome's own folder picker", async () => {
    const page = await optionsPage(folderCtx);
    // The dialog cannot be answered headless, but CDP can intercept it, which
    // proves the button reaches showDirectoryPicker from a real click.
    const cdp = await folderCtx.newCDPSession(page);
    await cdp.send("Page.enable");
    await cdp.send("Page.setInterceptFileChooserDialog", { enabled: true });
    const opened = new Promise((r) => cdp.once("Page.fileChooserOpened", r));
    await page.click("#folderPick");
    expect(await opened).toMatchObject({ mode: "selectSingle" });
    // Intercepting cancels it; a cancelled picker is not an error to show.
    await expect(page.locator("#folderState")).toHaveText("No folder chosen.");
    await page.close();
  });

  test("before a folder is chosen, the popup says the helper is missing and offers the folder",
       async () => {
    const page = await folderCtx.newPage();
    await page.goto(POPUP);
    // In place of a shelf that could do nothing: what to install, and where from.
    await expect(page.locator("#setupTitle")).toHaveText("Install the helper app", { timeout: 20_000 });
    await expect(page.locator("#shelfView")).toBeHidden();
    await expect(page.locator("#act")).toBeHidden();
    await expect(page.locator("#setupGet")).toHaveAttribute("href", /\/releases/);
    await expect(page.locator("a", { hasText: "choose your player's folder in Settings" })).toBeVisible();
    await page.close();
  });

  test("once a folder is chosen, the options page and popup say it is in use", async () => {
    const page = await optionsPage(folderCtx);
    await useOpfsFolder(page, "player");
    await page.reload();
    await expect(page.locator("#folderState")).toHaveText(
      "Using “player”. There is no AUDIOBOOKS folder in it yet; one is made on the first copy.");
    await expect(page.locator("#folderUse")).toHaveText(
      "The helper isn't answering, so books go to this folder.");
    await expect(page.locator("#folderAllow")).toBeHidden();

    const popup = await folderCtx.newPage();
    await popup.goto(POPUP);
    await expect(popup.locator("#status")).toHaveText(
      "using the folder “player”, not the helper (tags: builtin)", { timeout: 20_000 });
    await expect(popup.locator("#list li")).toHaveCount(BOOKS.length);
    await popup.close();
    await page.close();
  });

  test("a pull through the popup writes the exact names, renamed", async () => {
    const page = await folderCtx.newPage();
    await page.goto(POPUP);
    await expect(page.locator("#list li")).toHaveCount(BOOKS.length, { timeout: 20_000 });
    for (const t of ["Redwall", "The Hobbit"]) {
      await page.locator("#list li", { hasText: t }).locator("input[type=checkbox]").check();
    }
    await page.click("#act");
    await expect(page.locator("#jobBox")).toContainText("Copied 2 to", { timeout: 30_000 });

    const opts = await optionsPage(folderCtx);
    const st = await opfsState(opts, "player");
    expect(st.files).toEqual({
      "AUDIOBOOKS/Brian Jacques - Redwall.m4a": 2048,
      "AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/001 - 01 - An Unexpected Party.m4a": 2304,
      "AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/002 - 02 - Roast Mutton.m4a": 1400,
      "AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/003 - 10 - A Warm Welcome.m4a": 3000,
    });
    expect(Object.keys(st.index.entries).sort())
      .toEqual(["AUDIOBOOKS/Brian Jacques - Redwall.m4a", "AUDIOBOOKS/J.R.R. Tolkien - The Hobbit"]);
    // Copied file by file: each file's record names the server's inode.
    expect(st.index.entries["AUDIOBOOKS/J.R.R. Tolkien - The Hobbit"].files.map((f) => f.ino))
      .toEqual(["bk3-0", "bk3-1", "bk3-2"]);
    await opts.close();
    await page.close();
  });

  test("and the helper, given the same books, writes exactly the same", async () => {
    const page = await optionsPage(helperCtx);
    const r = await message(page, { type: "pull", ids: ["bk1", "bk3"] });
    expect(r.ok).toBe(true);
    await page.close();
    const opts = await optionsPage(folderCtx);
    const mine = await opfsState(opts, "player");
    const ref = dirState(helperDev);
    expect(mine.files).toEqual(ref.files);
    expect(entriesOf(mine.index)).toEqual(entriesOf(ref.index));
    await opts.close();
  });

  test("books only on the player are classified as the helper classifies them", async () => {
    const sideLoaded = {
      // The server has this one: matched by its tags, not offered for upload.
      "AUDIOBOOKS/Holes_rip.m4a": m4aWithTags("Holes", "Louis Sachar"),
      // The server has never heard of this one.
      "AUDIOBOOKS/Scruffy_rip.m4a": m4aWithTags("The Silmarillion", "J.R.R. Tolkien"),
      "AUDIOBOOKS/Clutter.db": Buffer.from("not a book"),
    };
    const opts = await optionsPage(folderCtx);
    for (const [rel, body] of Object.entries(sideLoaded)) {
      await opfsWrite(opts, "player", rel, body.toString("base64"));
      mkdirSync(dirname(join(helperDev, rel)), { recursive: true });
      writeFileSync(join(helperDev, rel), body);
    }
    const mine = await message(opts, { type: "status" });
    const ref = await message(await optionsPage(helperCtx), { type: "status" });
    expect(mine.ok && ref.ok).toBe(true);
    for (const k of ["both", "serverOnly", "deviceOnly", "onDeviceBytes"]) {
      expect(mine.data[k], k).toEqual(ref.data[k]);
    }
    expect(mine.data.deviceOnly.map((e) => e.name)).toEqual(["Scruffy_rip.m4a"]);
    expect(mine.data.both.map((b) => [b.name, b.matchedBy])).toEqual([
      ["Brian Jacques - Redwall.m4a", "id"], ["Holes_rip.m4a", "tags"],
      ["J.R.R. Tolkien - The Hobbit", "id"]]);
    // What Chrome cannot tell us is left empty rather than made up.
    expect(mine.data.free).toEqual({});

    const popup = await folderCtx.newPage();
    await popup.goto(POPUP);
    await expect(popup.locator("#n-device")).toHaveText("3", { timeout: 20_000 });
    await expect(popup.locator("#n-only")).toHaveText("1");
    await expect(popup.locator("#n-server")).toHaveText("0");
    await expect(popup.locator("#free")).toHaveText("");
    await popup.close();
    await opts.close();
  });

  test("a book only on the player uploads, with the rename undone", async () => {
    const page = await folderCtx.newPage();
    await page.goto(POPUP);
    await expect(page.locator("#n-only")).toHaveText("1", { timeout: 20_000 });
    await page.locator('.tab[data-tab="only"]').click();
    const row = page.locator("#list li").first();
    await expect(row).toContainText("The Silmarillion");
    await expect(row).toContainText("J.R.R. Tolkien");
    await row.locator("input[type=checkbox]").check();
    await page.click("#act");
    await expect(page.locator("#jobBox")).toContainText("Uploaded 1 to", { timeout: 30_000 });
    expect(uploads).toEqual([{ names: ["Scruffy_rip.m4b"], title: "The Silmarillion",
                               author: "J.R.R. Tolkien", library: "lib1", folder: "fol1" }]);
    await page.close();
  });

  test("the library page shows badges from the folder, with no helper", async () => {
    const lib = await folderCtx.newPage();
    await lib.goto(`${absUrl}/library/main`);
    // Redwall and The Hobbit as pulled, Holes by the tags of a side-loaded file.
    await expect(lib.locator(".absh-badge.absh-on")).toHaveCount(3, { timeout: 20_000 });
    await expect(lib.locator(".absh-badge.absh-on", { hasText: "✓ On " })).toHaveCount(3);
    await expect(lib.locator("#absh-panel")).toContainText("1 on your device, not in this library");
    await expect(lib.locator("#absh-folder-notice")).toHaveCount(0);
    await lib.close();
  });

  test("removing deletes from the folder, and the index forgets it", async () => {
    const page = await folderCtx.newPage();
    await page.goto(POPUP);
    await expect(page.locator("#n-device")).toHaveText("3", { timeout: 20_000 });
    await page.locator('.tab[data-tab="device"]').click();
    await page.locator("#list li", { hasText: "The Hobbit" }).locator("input[type=checkbox]").check();
    await expect(page.locator("#act")).toContainText("Remove 1 from ");
    // Once to ask, once more to be sure.
    await page.click("#act");
    await expect(page.locator("#act")).toContainText("Yes, remove 1 from ");
    await page.click("#act");
    await expect(page.locator("#jobBox")).toContainText("Removed 1 from", { timeout: 20_000 });

    const opts = await optionsPage(folderCtx);
    const mine = await opfsState(opts, "player");
    expect(Object.keys(mine.files).filter((f) => f.includes("Hobbit"))).toEqual([]);
    expect(Object.keys(mine.index.entries)).not.toContain("AUDIOBOOKS/J.R.R. Tolkien - The Hobbit");

    // Recorded as the helper's absh.log records it, and shown in Settings:
    // the removal, and the upload before it, newest first.
    const log = opts.locator("#folderLog");
    if (!(await opts.locator("#folderBox").isVisible())) await opts.locator("#sec-folder .sec-head").click();
    await expect(opts.locator("#folderBox")).toBeVisible();
    await log.locator("summary").click();
    const lines = log.locator("#folderActions li");
    await expect(lines.first()).toContainText(
      'remove player="player" name="AUDIOBOOKS/J.R.R. Tolkien - The Hobbit"');
    await expect(lines.nth(1)).toContainText(
      'push title="The Silmarillion" files=["Scruffy_rip.m4b"] library="lib1" folder="fol1"');
    if (process.env.ABSH_SHOTS) {
      await log.screenshot({ path: join(process.env.ABSH_SHOTS, "options-folder-record.png") });
      await opts.emulateMedia({ colorScheme: "dark" });
      await log.screenshot({ path: join(process.env.ABSH_SHOTS, "options-folder-record-dark.png") });
      await opts.emulateMedia({ colorScheme: "light" });
    }

    // The helper, asked the same, ends in the same place.
    const ref = await message(await optionsPage(helperCtx),
                              { type: "remove", names: ["J.R.R. Tolkien - The Hobbit"] });
    expect(ref.ok).toBe(true);
    expect(mine.files).toEqual(dirState(helperDev).files);
    expect(entriesOf(mine.index)).toEqual(entriesOf(dirState(helperDev).index));
    await opts.close();
  });

  test("a collection page copies what the folder lacks, with no helper", async () => {
    // The Hobbit has just been removed; the other two are there. The button
    // offers the one, and the folder backend answers the page's question of
    // what the collection holds, as the helper would.
    const page = await folderCtx.newPage();
    await page.goto(`${absUrl}/collection/col1`);
    const box = page.locator("#absh-group");
    const go = box.locator("button", { hasText: "Copy collection to" });
    await expect(go).toHaveText(/^Copy collection to .+ · 1 left, /, { timeout: 20_000 });
    await expect(box).toContainText(/^.*2 already on /);
    await go.click();
    await expect(box).toContainText("✓ All 3 on ", { timeout: 30_000 });
    await page.close();

    const opts = await optionsPage(folderCtx);
    const mine = await opfsState(opts, "player");
    expect(Object.keys(mine.files).filter((f) => f.includes("Hobbit")).sort()).toEqual([
      "AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/001 - 01 - An Unexpected Party.m4a",
      "AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/002 - 02 - Roast Mutton.m4a",
      "AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/003 - 10 - A Warm Welcome.m4a",
    ]);
    expect(Object.keys(mine.index.entries)).toContain("AUDIOBOOKS/J.R.R. Tolkien - The Hobbit");
    await opts.close();
  });

  /* Only one folder is stored, and a job used to write to whichever that
   * was when it ran: choosing another player's folder while a run waited sent
   * the rest of it there. */
  test("a run waits for the folder it was queued for when another is chosen", async () => {
    const page = await optionsPage(folderCtx);
    const [first, second] = BOOKS;
    DOWNLOAD_DELAY[first.id] = 3000;
    try {
      await useOpfsFolder(page, "player-a");
      // Queued as the popup queues a cover at a time: one job each.
      await page.evaluate(async (books) => {
        for (const b of books) {
          await chrome.runtime.sendMessage({ type: "jobAdd", op: "pull", player: "player-a",
            items: [{ key: b.id, ref: b.id, title: b.title, bytes: 2048 }] });
        }
      }, [first, second]);
      // Another player's folder, chosen while the first book downloads.
      await useOpfsFolder(page, "player-b");
      await expect.poll(() => message(page, { type: "jobState" })
        .then((r) => r.data.paused && r.data.paused.why), { timeout: 30_000 }).toBe("folder");
      expect(Object.keys((await opfsState(page, "player-a")).files))
        .toEqual(["AUDIOBOOKS/Brian Jacques - Redwall.m4a"]);
      expect((await opfsState(page, "player-b")).files).toEqual({});

      const pop = await folderCtx.newPage();
      await pop.goto(POPUP);
      await expect(pop.locator("#jobHead")).toHaveText("Paused · waiting for player-a",
                                                       { timeout: 20_000 });
      await expect(pop.locator("#jobSub"))
        .toHaveText("Choose that folder again in Settings to carry on · 1 book waiting");
      await expect(pop.locator("#jobCancel")).toBeVisible();
      if (process.env.ABSH_SHOTS) {
        await pop.setViewportSize({ width: 400, height: 600 });
        await pop.locator("#jobBox").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-paused-other-folder.png") });
        await pop.emulateMedia({ colorScheme: "dark" });
        await pop.locator("#jobBox").screenshot({ path: join(process.env.ABSH_SHOTS, "popup-paused-other-folder-dark.png") });
        await pop.emulateMedia({ colorScheme: "light" });
      }
      await pop.close();

      // The same folder chosen again: the run carries on there.
      await useOpfsFolder(page, "player-a");
      const back = await folderCtx.newPage();
      await back.goto(POPUP);
      await expect(back.locator("#jobBox")).toContainText("Copied 2 to player-a", { timeout: 30_000 });
      await back.close();
      expect(Object.keys((await opfsState(page, "player-a")).files).sort())
        .toEqual(["AUDIOBOOKS/Brian Jacques - Redwall.m4a", "AUDIOBOOKS/Louis Sachar - Holes.m4a"]);
      expect((await opfsState(page, "player-b")).files).toEqual({});
    } finally {
      delete DOWNLOAD_DELAY[first.id];
      await useOpfsFolder(page, "player");
      await page.close();
    }
  });

  /* A folder chosen before stamps were kept has the stamp "", and a run
   * queued for it waits for "". Choosing that folder again once used to give
   * it a new stamp, so the run waited for good. */
  test("a folder chosen before stamps were kept is still that folder when chosen again", async () => {
    const page = await optionsPage(folderCtx);
    try {
      await useOpfsFolder(page, "player-legacy");
      // As a version that kept no stamps left it: the folder, nothing else.
      await page.evaluate(() => new Promise((res, rej) => {
        const r = indexedDB.open("absh-folder", 1);
        r.onerror = () => rej(r.error);
        r.onsuccess = () => {
          const t = r.result.transaction("handles", "readwrite");
          t.objectStore("handles").delete("seen");
          t.objectStore("handles").delete("stamp");
          t.oncomplete = () => { r.result.close(); res(); };
          t.onerror = () => rej(t.error);
        };
      }));
      const stamp = () => page.evaluate(() => ABSH_FOLDER.loadStamp());
      expect(await stamp()).toBe("");
      // Forgotten before any other is chosen, then chosen again.
      await page.evaluate(() => ABSH_FOLDER.forgetHandle());
      await useOpfsFolder(page, "player-legacy");
      expect(await stamp()).toBe("");
      await useOpfsFolder(page, "player-other");
      expect(await stamp()).not.toBe("");
      await useOpfsFolder(page, "player-legacy");
      expect(await stamp()).toBe("");
    } finally {
      await useOpfsFolder(page, "player");
      await page.close();
    }
  });

  test("the parity fixtures hold against Chrome's real filesystem too", async () => {
    // tests/js/folder.test.js runs these against an in-memory stand-in; this
    // is the same runner, in the extension's own page, on the origin private
    // file system - real handles, real writables, real DecompressionStream.
    const page = await optionsPage(folderCtx);
    await page.evaluate(RUNNER);
    const naming = fixture("naming.json");
    const device = fixture("device.json");
    const got = await page.evaluate(async ({ naming, device }) => {
      const F = globalThis.ABSH_FOLDER;
      const P = globalThis.PARITY;
      const opfs = await navigator.storage.getDirectory();
      let n = 0;
      const fresh = () => opfs.getDirectoryHandle(`parity-${n++}`, { create: true });
      const out = {};
      for (const c of naming.pull) out[`pull: ${c.name}`] = await P.pull(F, await fresh(), c);
      for (const c of naming.push) out[`push: ${c.name}`] = await P.push(F, await fresh(), c);
      for (const c of naming.remove) out[`remove: ${c.name}`] = await P.remove(F, await fresh(), c);
      for (const c of device.cases) out[`device: ${c.name}`] = await P.device(F, await fresh(), c, c.server || device.server);
      return out;
    }, { naming, device });
    const want = {};
    for (const c of naming.pull) want[`pull: ${c.name}`] = c.expect;
    for (const c of naming.push) want[`push: ${c.name}`] = c.expect;
    for (const c of naming.remove) want[`remove: ${c.name}`] = c.expect;
    for (const c of device.cases) want[`device: ${c.name}`] = c.expect;
    for (const k of Object.keys(want)) expect.soft(got[k], k).toEqual(want[k]);
    expect(Object.keys(got).length).toBe(Object.keys(want).length);
    await page.close();
  });
});

/* ===================================================================== */

test.describe("when Chrome has paused access to the folder", () => {
  test.skip(({ browserName }) => browserName !== "chromium", "Chromium only - Firefox has no folder picker");

  let srv, absUrl, ctx, real;

  test.beforeAll(async () => {
    ({ srv, absUrl } = await startAbs());
    ctx = await launch(makeProfile(absUrl));
    const page = await configure(ctx, absUrl);
    // A real directory, dropped onto the page: Chrome grants it read access
    // and not write, which is exactly where a chosen folder stands after a
    // restart. Measured, not simulated.
    real = mkdtempSync(join(tmpdir(), "absh-paused-"));
    mkdirSync(join(real, "AUDIOBOOKS"));
    await page.evaluate(() => {
      document.addEventListener("dragover", (e) => e.preventDefault());
      document.addEventListener("drop", (e) => {
        e.preventDefault();
        e.dataTransfer.items[0].getAsFileSystemHandle()
          .then((h) => ABSH_FOLDER.saveHandle(h).then(() => { window.__dropped = h.name; }));
      });
    });
    const cdp = await ctx.newCDPSession(page);
    const data = { items: [], files: [real], dragOperationsMask: 1 };
    for (const type of ["dragEnter", "dragOver", "drop"]) {
      await cdp.send("Input.dispatchDragEvent", { type, x: 200, y: 200, data });
    }
    await page.waitForFunction(() => window.__dropped, null, { timeout: 10_000 });
    expect(await page.evaluate(async () => {
      const h = await ABSH_FOLDER.loadHandle();
      return [await h.queryPermission({ mode: "read" }), await h.queryPermission({ mode: "readwrite" })];
    })).toEqual(["granted", "prompt"]);
    await page.close();
  });

  test.afterAll(async () => { await ctx?.close(); srv?.close(); });

  const folderName = () => real.split(sep).pop();

  test("the options page says so, and offers the one click that restores it", async () => {
    const page = await optionsPage(ctx);
    await expect(page.locator("#folderState")).toContainText(
      `Chrome has paused access to “${folderName()}”`);
    await expect(page.locator("#folderState")).toContainText("Click Allow access to carry on");
    await expect(page.locator("#folderAllow")).toBeVisible();
    await expect(page.locator("#folderAllow")).toHaveText(`Allow access to “${folderName()}”`);
    await expect(page.locator("#folderAllow")).toBeFocused();
    await page.close();
  });

  test("the popup says so, and sends you to Settings rather than failing", async () => {
    const page = await ctx.newPage();
    await page.goto(POPUP);
    // One card, saying why, with the one button that fixes it.
    await expect(page.locator("#setupTitle")).toHaveText("Allow access again", { timeout: 20_000 });
    await expect(page.locator("#setupWhy")).toHaveText(`Chrome paused access to “${folderName()}”.`);
    await expect(page.locator("#setupOpts")).toBeVisible();
    await expect(page.locator("#shelfView")).toBeHidden();
    // Nothing claims the player is empty.
    await expect(page.locator("#n-device")).toHaveText("");
    await page.close();
  });

  test("the library page says so, and its button opens Settings", async () => {
    const lib = await ctx.newPage();
    await lib.goto(`${absUrl}/library/main`);
    const notice = lib.locator("#absh-folder-notice");
    await expect(notice).toContainText(`Chrome needs your OK again to use the folder “${folderName()}”`,
                                       { timeout: 20_000 });
    const [opts] = await Promise.all([
      ctx.waitForEvent("page", { predicate: (p) => p.url().startsWith(OPTIONS) }),
      notice.locator("button", { hasText: "Open Settings" }).click(),
    ]);
    await expect(opts.locator("#folderAllow")).toBeVisible({ timeout: 15_000 });
    await opts.close();
    await lib.close();
  });

  test("a copy asked for anyway is refused with the reason, not half done", async () => {
    const page = await optionsPage(ctx);
    const r = await message(page, { type: "pull", ids: ["bk1"] });
    expect(r).toMatchObject({ ok: false, code: "folder-access" });
    expect(readdirSync(join(real, "AUDIOBOOKS"))).toEqual([]);
    await page.close();
  });
});

/* ===================================================================== */

test.describe("with the helper installed, the helper is used", () => {
  test.skip(({ browserName }) => browserName !== "chromium", "Chromium only - needs a native host");

  let srv, absUrl, ctx, dev;

  test.beforeAll(async () => {
    ({ srv, absUrl } = await startAbs());
    dev = join(mkdtempSync(join(tmpdir(), "absh-both-")), "player");
    mkdirSync(dev);
    process.env.ABSH_DEVICE_ROOTS = dev;            // as above
    ctx = await launch(makeProfile(absUrl, { helper: true }));
    const page = await configure(ctx, absUrl, dev);
    await useOpfsFolder(page, "unused");
    await page.close();
  });

  test.afterAll(async () => {
    await ctx?.close();
    srv?.close();
    delete process.env.ABSH_DEVICE_ROOTS;
  });

  test("a pull goes through the helper to its device, not to the chosen folder", async () => {
    const page = await optionsPage(ctx);
    await expect(page.locator("#folderUse")).toHaveText(
      "The helper is installed and answering, so it is used, not this folder.", { timeout: 20_000 });
    const r = await message(page, { type: "pull", ids: ["bk1"] });
    expect(r.ok).toBe(true);
    expect(Object.keys(dirState(dev).files)).toEqual(["AUDIOBOOKS/Brian Jacques - Redwall.m4a"]);
    expect((await opfsState(page, "unused")).files).toEqual({});
    await page.close();

    const popup = await ctx.newPage();
    await popup.goto(POPUP);
    await expect(popup.locator("#status")).toContainText("helper ok", { timeout: 20_000 });
    await popup.close();
  });

  test("unless the user asks for the folder outright", async () => {
    const page = await optionsPage(ctx);
    // The helper answers, so the folder is not in use and its row starts closed.
    await expect(page.locator("#sum-folder")).toContainText("not used");
    await page.click("#sec-folder .sec-head");
    await page.check("#folderAlways");
    await expect(page.locator("#folderUse")).toHaveText(
      "Books go to this folder, as you chose, even though the helper may be installed.");
    const r = await message(page, { type: "pull", ids: ["bk2"] });
    expect(r.ok).toBe(true);
    expect((await opfsState(page, "unused")).files)
      .toEqual({ "AUDIOBOOKS/Louis Sachar - Holes.m4a": 2048 });
    expect(Object.keys(dirState(dev).files)).toEqual(["AUDIOBOOKS/Brian Jacques - Redwall.m4a"]);
    await page.uncheck("#folderAlways");
    await page.close();
  });
});
