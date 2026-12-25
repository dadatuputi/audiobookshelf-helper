/**
 * The in-page UI against a real Audiobookshelf.
 *
 * tests/e2e stubs the server, which is fine for the helper and the popup but
 * useless for the content script: a stub only renders what we already believe
 * the page renders. Both of the bugs that made badges never appear on a stock
 * install were invisible to it - the /personalized response shape, and card
 * ids repeating once there is more than one shelf.
 *
 * Run `node tests/real/setup.mjs` first. Without state.json these skip, so the
 * ordinary suite still runs anywhere.
 */
import { test, expect, chromium } from "@playwright/test";
import { existsSync, mkdtempSync, mkdirSync, writeFileSync, readFileSync } from "node:fs";
import { copyFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { execFileSync } from "node:child_process";
import { cardFor, deviceFiles, until, stripPlacement, underPlay,
         oneClickGroups, unplugMidRun, emptyDevice, answerTags, tagsOf } from "./shared.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, "../..");
const statePath = join(here, "state.json");
const HAVE = existsSync(statePath);
const state = HAVE ? JSON.parse(readFileSync(statePath, "utf8")) : null;

// identity.py owns the add-on id and host name; derive them from it rather
// than duplicating two strings that must never drift.
const identity = JSON.parse(execFileSync("python3", ["-c",
  "import sys, json; sys.path.insert(0, 'extension'); import identity; " +
  "d = identity.load(); " +
  "print(json.dumps({'ext': identity.chrome_ids()[0], 'host': d['hostName']}))",
], { cwd: root }).toString());
const EXT_ID = identity.ext;
const HOST_NAME = identity.host;
const distChrome = resolve(root, "extension/dist/chrome");

test.describe("against a real Audiobookshelf", () => {
  test.skip(!HAVE, "run: node tests/real/setup.mjs");
  test.skip(({ browserName }) => browserName !== "chromium",
            "chromium only - needs --load-extension");

  /** @type {import('@playwright/test').BrowserContext} */
  let ctx;

  test.beforeAll(async () => {
    const profile = mkdtempSync(join(tmpdir(), "absh-real-"));
    const nm = join(profile, "NativeMessagingHosts");
    mkdirSync(nm, { recursive: true });
    writeFileSync(join(nm, `${HOST_NAME}.json`), JSON.stringify({
      name: HOST_NAME,
      description: "Audiobookshelf Helper native host (real-server test)",
      path: resolve(root, "native/absh_host.py"),
      type: "stdio",
      allowed_origins: [`chrome-extension://${EXT_ID}/`],
    }, null, 2));

    // Headless Chromium draws no permission bubble, so permissions.request()
    // never resolves; seed the grant the way tests/e2e does.
    const pref = join(profile, "Default");
    mkdirSync(pref, { recursive: true });
    const origin = `${new URL(state.absUrl).origin}/*`;
    const perms = { api: [], explicit_host: [origin],
                    manifest_permissions: [], scriptable_host: [] };
    writeFileSync(join(pref, "Preferences"), JSON.stringify({
      extensions: { settings: { [EXT_ID]: {
        granted_permissions: perms, active_permissions: perms } } }
    }));

    // Nothing removable is mounted here, so name the temp device as the
    // volume to consider, as someone whose player mounts somewhere unusual
    // would: the helper writes only to a place a player can be. Chromium
    // passes this on to the helper it starts.
    process.env.ABSH_DEVICE_ROOTS = state.device;
    ctx = await chromium.launchPersistentContext(profile, {
      headless: true,
      // `playwright install chromium` also brings a headless shell, and that
      // shell cannot load MV3 extensions - the service worker never appears
      // and every test times out waiting for it. Ask for the full build by
      // channel, exactly as tests/e2e does.
      ...(process.env.ABSH_CHROMIUM_PATH
        ? { executablePath: process.env.ABSH_CHROMIUM_PATH }
        : { channel: "chromium" }),
      args: [`--disable-extensions-except=${distChrome}`,
             `--load-extension=${distChrome}`],
    });
    if (!ctx.serviceWorkers().length) {
      await ctx.waitForEvent("serviceworker", { timeout: 30_000 });
    }

    // Configure exactly as a user would.
    const opt = await ctx.newPage();
    await opt.goto(`chrome-extension://${EXT_ID}/options.html`);
    // See tests/e2e: the page fills its own fields from storage a moment
    // after load, and typing before that lands is thrown away.
    await opt.waitForFunction(
      () => (document.getElementById("permState")?.textContent || "") !== "",
      null, { timeout: 15_000 });
    await opt.fill("#absUrl", state.absUrl);
    await opt.fill("#apiKey", state.token);
    await opt.click("#save");
    await opt.waitForTimeout(1500);
    await opt.close();

    // The player is chosen from the toolbar popup. With none saved, it opens
    // its player strip by itself; type the path as a user would.
    const pop = await ctx.newPage();
    await pop.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await pop.locator("#playerPanel").waitFor({ state: "visible", timeout: 20_000 });
    await pop.fill("#devicePath", state.device);
    await pop.locator("#devicePath").press("Tab");
    await expect.poll(() => pop.evaluate(
      () => chrome.storage.local.get("devicePath").then((s) => s.devicePath)),
      { timeout: 10_000 }).toBe(state.device);
    await pop.close();
  });

  test.afterAll(async () => { await ctx?.close(); });

  /** Open the library, logging in first only if the session needs it.
   *  The context is shared, so after the first test the app is already
   *  authenticated and /login redirects away before any form exists. */
  async function libraryPage(url = `${state.absUrl}/library/${state.libraryId}`) {
    const page = await ctx.newPage();

    // Up to three passes, because two different things send this back to
    // /login: a context with no session yet, and a login whose token has not
    // been stored by the time we navigate away. The second cost a whole CI
    // run - the first library page of the job landed back on the login form
    // and the wait for book cards timed out there 45s later, while every
    // later test in the same job passed.
    // Bounded by the clock rather than a pass count, so a page that will
    // never come good still fails with a useful message inside the test's own
    // timeout instead of being cut off by it.
    const deadline = Date.now() + 90_000;
    const left = () => Math.max(1_000, Math.min(20_000, deadline - Date.now()));
    let cards = false;
    while (!cards && Date.now() < deadline) {
      await page.goto(url, { waitUntil: "domcontentloaded" });

      // The app may redirect to /login and render the form a moment later.
      // Sampling once for a password field raced that: on a slow load the
      // field was not there yet, login was skipped, and the run then waited
      // out its timeout for book cards on the login page.
      await page.locator('input[type="password"], [id^="book-card-"], [cy-id="MediaCard"]').first()
        .waitFor({ state: "attached", timeout: left() }).catch(() => {});

      if (await page.locator('input[type="password"]').count()) {
        await page.fill('input[type="text"]', state.username);
        await page.fill('input[type="password"]', state.password);
        await page.press('input[type="password"]', "Enter");
        // Let the app leave the form under its own steam; navigating while it
        // is still storing the session throws that session away.
        await page.locator('input[type="password"]').first()
          .waitFor({ state: "detached", timeout: left() }).catch(() => {});
        continue;
      }

      cards = await page.locator('[id^="book-card-"], [cy-id="MediaCard"]').first()
        .waitFor({ state: "attached", timeout: left() })
        .then(() => true).catch(() => false);
    }
    if (!cards) {
      throw new Error(`no book cards after signing in; ended on ${page.url()}`);
    }
    // A strip that says something - Copy to player, or On <player> - which a
    // cover gets only once its book is known and the player has answered.
    try {
      await page.locator(".absh-badge.absh-copy, .absh-badge.absh-on").first()
        .waitFor({ state: "attached", timeout: 45_000 });
    } catch (e) {
      // Say which half broke. A missing toolbar button means no content script
      // ran at all; a badge with no button means it ran but never got the
      // library. Guessing between those cost several rounds.
      const d = await page.evaluate(() => ({
        url: location.pathname,
        cards: document.querySelectorAll('[id^="book-card-"], [cy-id="MediaCard"]').length,
        script: !!document.getElementById("absh-sync-btn"),
        badges: document.querySelectorAll(".absh-badge").length,
        stamped: document.querySelectorAll("[data-absh-id]").length,
        note: document.getElementById("absh-note")?.textContent || "",
      })).catch(() => null);
      throw new Error(`no actionable badge; page state: ${JSON.stringify(d)}`);
    }
    return page;
  }

  test("the page UI registers for the whole server", async () => {
    const page = await ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/options.html`);
    const scripts = await page.evaluate(() =>
      chrome.scripting.getRegisteredContentScripts());
    expect(scripts.length).toBe(2);
    // The whole server: Audiobookshelf changes pages without loading them,
    // so a pattern for its library pages missed every library reached from
    // its home page, and every book's page. But only the server: it is
    // served under a path here, and the rest of that host is not its.
    for (const sc of scripts) {
      expect(sc.matches).toEqual([`${state.absUrl.replace(/\/+$/, "")}/*`]);
    }
    await page.close();
  });

  test("the toolbar button appears on the real library page", async () => {
    const page = await libraryPage();
    const btn = page.locator("#absh-sync-btn");
    await expect(btn).toBeVisible({ timeout: 20_000 });
    // How much of the library is on the player, counted as the popup counts.
    await expect(btn).toHaveText(new RegExp(` · \\d+ of ${state.titles.length} on it$`));
    await page.close();
  });

  test("every real book card gets a badge", async () => {
    const page = await libraryPage();
    await expect(page.locator(".absh-badge").first())
      .toBeVisible({ timeout: 20_000 });

    const cards = await page.locator('[id^="book-card-"], [cy-id="MediaCard"]').count();
    const badges = await page.locator(".absh-badge").count();
    expect(cards).toBeGreaterThan(0);
    expect(badges).toBe(cards);

    // Each says something: the button that copies it, or that it is there.
    expect(await page.locator("button.absh-badge.absh-copy, div.absh-badge.absh-on").count())
      .toBe(badges);
    await page.close();
  });

  test("a badge is attached to the book it belongs to", async () => {
    // The mapping is the part that was wrong: card ids repeat across shelves,
    // so an index-based match silently badged the wrong book.
    const page = await libraryPage();
    await expect(page.locator(".absh-badge").first())
      .toBeVisible({ timeout: 20_000 });

    const pairs = await page.evaluate(() =>
      [...document.querySelectorAll('[id^="book-card-"], [cy-id="MediaCard"]')].map((card) => {
        const img = card.querySelector("img[alt]");
        const badge = card.querySelector(".absh-badge");
        return {
          title: (img?.getAttribute("alt") || "").replace(/,\s*cover\s*$/i, ""),
          id: badge?.dataset?.abshId || null,
        };
      }));

    expect(pairs.length).toBeGreaterThan(0);
    for (const p of pairs) expect(p.id, `no id for ${p.title}`).toBeTruthy();
    // Distinct books must map to distinct items - the index bug produced
    // duplicates, because two shelves both start at book-card-0.
    const distinctTitles = new Set(pairs.map((p) => p.title));
    const distinctIds = new Set(pairs.map((p) => p.id));
    expect(distinctIds.size).toBe(distinctTitles.size);
    await page.close();
  });

  test("the popup lists the real library", async () => {
    const page = await ctx.newPage();
    await page.goto(`chrome-extension://${EXT_ID}/popup.html`);
    for (const title of state.titles) {
      await expect(page.locator("body")).toContainText(title, { timeout: 20_000 });
    }
    await page.close();
  });

  /* ------------------------------------------------------------------ *
   * The tests above prove the content script ran. These prove the thing *
   * actually works: each click drives the page, the content script, the *
   * background, the native host, the absh engine and the Audiobookshelf *
   * API, and is checked against the bytes that land on disk.            *
   * ------------------------------------------------------------------ */

  test("copying a book from its card really puts it on the device", async () => {
    const title = state.titles[0];
    const page = await libraryPage();
    const card = cardFor(page, title);
    await expect(card).toBeVisible({ timeout: 30_000 });

    expect(deviceFiles(state.device), "device should start empty").toEqual([]);

    // The strip is the button.
    const copy = card.locator("button.absh-badge.absh-copy");
    await expect(copy).toHaveText("Copy to player", { timeout: 30_000 });
    await copy.click();
    // Asked first; yes, and always for the rest of the run.
    await answerTags(page, expect, true);

    // The real assertion: a file on disk, put there through the native host.
    const files = await until(() => {
      const f = deviceFiles(state.device).filter((x) => !x.split("/").pop().startsWith("."));
      return f.length ? f : null;
    });
    expect(files, "nothing reached the device").not.toBeNull();
    expect(files.join(" ")).toContain(title);
    // .m4b becomes .m4a on the way. That rename is the whole point of the tool,
    // so assert it here rather than trusting the unit test alone.
    expect(files.some((f) => f.endsWith(".m4a")), `no .m4a in ${files}`).toBe(true);
    // And it carries the tags Audiobookshelf's own Embed Metadata wrote.
    const tags = tagsOf(join(state.device, "AUDIOBOOKS", files.find((f) => f.endsWith(".m4a"))));
    // The seed books have no track number; Embed Metadata writes one.
    expect(tags.track, "Audiobookshelf did not embed").toBe(1);
    expect(tags.title).toBe(title);

    // And the page catches up on its own, without a reload.
    await expect(card.locator("div.absh-badge.absh-on"))
      .toContainText("✓ On ", { timeout: 45_000 });

    expect(await stripPlacement(card)).toEqual({ inCover: true, clearOfTitle: true });
    await page.close();
  });

  test("removing it from the book's page really takes it off the device", async () => {
    const title = state.titles[0];
    const page = await libraryPage();
    const card = cardFor(page, title);
    const on = card.locator("div.absh-badge.absh-on");
    await expect(on).toContainText("✓ On ", { timeout: 45_000 });
    const id = await on.getAttribute("data-absh-id");

    // Reached the way people reach it: inside the app, with no page load. A
    // content script matched against the address a page loaded at never saw
    // a book's page, which is how this went missing on a real server.
    await page.evaluate((i) => (window.$nuxt ? window.$nuxt.$router : window.next.router).push(`/item/${i}`), id);
    const remove = page.locator("#absh-item button", { hasText: "Remove from" });
    await expect(remove).toBeVisible({ timeout: 30_000 });
    expect(await underPlay(page), "the buttons are not under Play").toBe(true);
    // Deleting asks once more, in place, and "Keep" leaves it alone.
    await remove.click();
    await page.locator("#absh-item button", { hasText: "Keep" }).click();
    await expect(remove).toBeVisible();
    expect(deviceFiles(state.device).length, "Keep removed it anyway").toBeGreaterThan(0);
    await remove.click();
    await expect(page.locator("#absh-item")).toContainText("The library keeps it.");
    await page.locator("#absh-item button", { hasText: "Yes, remove" }).click();

    const gone = await until(() => (deviceFiles(state.device).length === 0 ? true : null));
    expect(gone, `still on the device: ${deviceFiles(state.device)}`).toBe(true);

    // The page offers to copy it again, beside Play.
    await expect(page.locator("#absh-item button", { hasText: "Copy to" }))
      .toBeVisible({ timeout: 45_000 });
    await page.close();
  });

  test("Force copy, from the book's page and from the popup, puts a damaged copy right", async () => {
    const shots = process.env.ABSH_SHOTS;
    if (shots) mkdirSync(shots, { recursive: true });
    const title = state.titles[0];
    const page = await libraryPage();
    await page.setViewportSize({ width: 1280, height: 800 });
    const card = cardFor(page, title);
    await card.locator("button.absh-badge.absh-copy").click();
    const on = card.locator("div.absh-badge.absh-on");
    await expect(on).toContainText("✓ On ", { timeout: 60_000 });
    const file = join(state.device, "AUDIOBOOKS",
                      deviceFiles(state.device).find((f) => f.endsWith(".m4a")));
    const good = readFileSync(file);
    // Same size, wrong bytes in the middle: only checking finds it.
    const damage = () => {
      const bad = Buffer.from(good);
      bad.fill(0, bad.length >> 2, bad.length >> 1);
      writeFileSync(file, bad);
    };
    const restored = () => until(() => (readFileSync(file).equals(good) ? true : null));

    damage();
    const id = await on.getAttribute("data-absh-id");
    await page.evaluate((i) => (window.$nuxt ? window.$nuxt.$router : window.next.router).push(`/item/${i}`), id);
    const again = page.locator("#absh-item button", { hasText: "Force copy" });
    await expect(again).toBeVisible({ timeout: 30_000 });
    if (shots) await page.screenshot({ path: join(shots, "book-copy-again.png") });
    await again.click();
    expect(await restored(), "the book's page did not put it right").toBe(true);
    await page.close();

    damage();
    const pop = await ctx.newPage();
    await pop.setViewportSize({ width: 400, height: 600 });
    await pop.goto(`chrome-extension://${EXT_ID}/popup.html`);
    await pop.locator('.tab[data-tab="device"]').click();
    await expect(pop.locator("#list li")).toHaveCount(1, { timeout: 30_000 });
    await pop.locator("#all").check();
    await expect(pop.locator("#again")).toBeEnabled();
    if (shots) await pop.screenshot({ path: join(shots, "popup-copy-again.png") });
    await pop.click("#again");
    expect(await restored(), "the popup did not put it right").toBe(true);
    expect(deviceFiles(state.device).filter((f) => f.endsWith(".m4a")).length).toBe(1);
    await expect(pop.locator("#jobBox")).toBeVisible({ timeout: 30_000 });
    if (shots) await pop.screenshot({ path: join(shots, "popup-copy-again-done.png") });
    await pop.close();
    emptyDevice(state);
  });

  test("a series, an author, a playlist and a collection each copy what they list in one click",
    async () => {
    const page = await libraryPage();
    await oneClickGroups(page, state, expect);
    await page.close();
  });

  test("unplugging the player mid-run pauses it, and plugging it back in finishes", async () => {
    const page = await libraryPage();
    await unplugMidRun(page, state, expect);
    await page.close();
  });

  test("the covers have their strips when the library is reached from the home page", async () => {
    // Nobody types a library address. They open the server, and the app
    // routes to the library itself, without loading a page - which a content
    // script registered for <server>/library/* never matched. Opened through
    // libraryPage, which signs in again if the app asks: Firefox's run once
    // landed on the login form here, with no covers to put strips on.
    const page = await libraryPage(`${state.absUrl}/`);
    await expect(page.locator(".absh-badge.absh-copy, .absh-badge.absh-on").first())
      .toBeVisible({ timeout: 45_000 });
    await page.close();
  });



  test("a book only on the device is offered for upload, and really uploads", async () => {
    // Put a book on the device that the library has never seen. That is the
    // only state in which the panel and its Upload button exist, and it is the
    // one direction of the tool nothing had exercised end to end.
    const only = state.deviceOnly;
    const dst = join(state.device, "AUDIOBOOKS", only.folder);
    mkdirSync(dst, { recursive: true });
    copyFileSync(only.source, join(dst, only.file));

    const page = await libraryPage();
    const panel = page.locator("#absh-panel");
    await expect(panel).toBeVisible({ timeout: 60_000 });
    await expect(panel).toContainText(only.title);

    await panel.locator("button.absh-primary").first().click();

    // The assertion is the server's own library, not the page.
    const items = async () => {
      const r = await fetch(
        `${state.absUrl}/api/libraries/${state.libraryId}/items?limit=0&minified=1`,
        { headers: { Authorization: `Bearer ${state.token}` } });
      return (await r.json()).results || [];
    };
    const arrived = await until(async () => {
      const got = await items().catch(() => []);
      return got.find((i) => (i.media?.metadata?.title || "") === only.title) || null;
    }, { timeout: 60_000 });
    expect(arrived, `${only.title} never reached the server`).toBeTruthy();

    await page.close();

    // Put everything back, so the run is repeatable. Deleting the library item
    // alone is not enough: the upload also wrote a file into the library
    // folder, and leaving it there made the next run fail deterministically -
    // the upload had nowhere to land, and the book was no longer device-only.
    await fetch(`${state.absUrl}/api/items/${arrived.id}`, {
      method: "DELETE", headers: { Authorization: `Bearer ${state.token}` },
    }).catch(() => {});
    if (state.libraryFolder) {
      rmSync(join(state.libraryFolder, only.author), { recursive: true, force: true });
    }
    rmSync(dst, { recursive: true, force: true });
  });

  test("an embed that fails on the server stops that book's copy, and says why", async () => {
    // Audiobookshelf takes a failed embed off its task list in the same
    // moment it marks it failed, so the helper sees it go just as it sees a
    // finished one go. Here it really fails: its own check finds the book's
    // file is not writable. Driven through the engine the native host runs,
    // onto a player of its own, so the device the other tests use is left
    // alone.
    const H = { Authorization: `Bearer ${state.token}`, "Content-Type": "application/json" };
    const api = async (path, opts = {}) => {
      const r = await fetch(`${state.absUrl}${path}`, { headers: H, ...opts });
      expect(r.ok, `${path}: HTTP ${r.status}`).toBe(true);
      const text = await r.text();
      return text ? JSON.parse(text) : {};
    };
    const list = (await api(`/api/libraries/${state.libraryId}/items?limit=0&minified=1`)).results;
    const book = list.find((i) => i.media?.metadata?.title === "Redwall");
    const full = await api(`/api/items/${book.id}?expanded=1`);
    const file = full.media.audioFiles[0].metadata.path;
    const ino = full.media.audioFiles[0].ino;
    const genres = full.media.metadata.genres || [];
    // The embeds below write into Redwall's file on the server, and resetting
    // the genres in the database does not take them out again: an embed
    // keeps whatever a file holds that it is not given, so even embedding
    // the old details would leave the test's genre in a file that had none.
    // Left there, the next scan - the one each server start runs - reads it
    // into the book for good: a scan keeps a tag it once read even after the
    // file loses it (AudioMetaTags.isEqual compares only the keys the new
    // read has). So the file is put back as it was, byte for byte, before
    // anything scans it.
    const before = readFileSync(file);
    // A genre the file cannot already hold, so the embed has something to write.
    const patch = (g) => api(`/api/items/${book.id}/media`, {
      method: "PATCH", body: JSON.stringify({ metadata: { genres: g } }) });
    await patch([`Embed check ${Date.now()}`]);
    // Not writable to the server. It runs as this user; to root a file's mode
    // is no bar, so there it is made immutable instead.
    const root = process.getuid && process.getuid() === 0;
    const lock = (on) => root ? execFileSync("chattr", [on ? "+i" : "-i", file])
                              : execFileSync("chmod", [on ? "a-w" : "u+w", file]);
    const player = mkdtempSync(join(tmpdir(), "absh-embed-fail-"));
    const pull = () => JSON.parse(execFileSync("python3", ["-c", [
      "import json, sys",
      `sys.path.insert(0, ${JSON.stringify(resolve(here, "../.."))})`,
      "from absh.abs_api import Client",
      "from absh import sync",
      "a = json.load(sys.stdin)",
      "c = Client(a['url'], a['key'])",
      "items = [i for i in c.items(a['lib']) if i['id'] == a['id']]",
      "print(json.dumps(sync.pull(c, items, {'devicePath': a['dev'], 'subdir': 'AUDIOBOOKS',",
      "    'renameM4b': True, 'folderTemplate': '{author} - {title}', 'writeTags': True})))",
    ].join("\n")], { input: JSON.stringify({ url: state.absUrl, key: state.token, lib: state.libraryId,
                                              id: book.id, dev: player }) }).toString());
    try {
      lock(true);
      let rep;
      try {
        rep = pull();
      } finally {
        lock(false);
      }
      expect(rep.copied).toBe(0);
      expect(rep.failed[book.id]).toContain("Audiobookshelf could not write the tags");
      expect(rep.failed[book.id]).toContain("not copied");
      expect(deviceFiles(player), "a book whose embed failed reached the player").toEqual([]);
      // Writable again: the next copy embeds, and goes ahead.
      rep = pull();
      expect(rep.errors).toEqual([]);
      expect(rep.copied).toBe(1);
    } finally {
      writeFileSync(file, before);
      await patch(genres);
      // Rescanned, so the server's record of the file - its size and time,
      // and the tags it read from it - is the file's again.
      await api(`/api/items/${book.id}/scan`, { method: "POST" });
      rmSync(player, { recursive: true, force: true });
    }
    // What later tests, and the next run, find: the file as it was, and the
    // server saying so.
    const after = await api(`/api/items/${book.id}?expanded=1`);
    expect(after.media.metadata.genres || []).toEqual(genres);
    const af = after.media.audioFiles.find((a) => a.ino === ino);
    expect(af.metadata.size).toBe(before.length);
    const probed = (await api(`/api/items/${book.id}/ffprobe/${ino}`)).format?.tags || {};
    expect(JSON.stringify(probed)).not.toContain("Embed check");
  });

  /* Pictures of the page UI on a real server, for review. Off unless
   * ABSH_SHOTS names a folder; leaves the device as it found it. */
  test("screenshots of the page UI", async () => {
    test.skip(!process.env.ABSH_SHOTS, "set ABSH_SHOTS=<dir> to take them");
    const dir = process.env.ABSH_SHOTS;
    mkdirSync(dir, { recursive: true });
    const page = await libraryPage();
    await page.setViewportSize({ width: 1280, height: 800 });
    const card = cardFor(page, state.titles[0]);
    await card.locator("button.absh-badge.absh-copy").click();
    // Run alone (-g screenshots), nothing has answered the Embed Metadata
    // question yet, and the copy waits on it forever. In the full suite an
    // earlier test ticked "Don't ask again", so it does not come at all.
    // Wait for whichever comes first: the question, or the copy under way.
    const ask = page.locator("#absh-ask");
    await ask.or(card.locator(".absh-bar, div.absh-badge.absh-on")).first()
      .waitFor({ state: "visible", timeout: 30_000 });
    if (await ask.isVisible()) await answerTags(page, expect, true);
    await page.screenshot({ path: join(dir, "library-copying.png") });
    await expect(card.locator("div.absh-badge.absh-on"))
      .toContainText("✓ On ", { timeout: 45_000 });
    await page.screenshot({ path: join(dir, "library.png") });
    const id = await card.locator("div.absh-badge.absh-on").getAttribute("data-absh-id");
    await page.evaluate((i) => (window.$nuxt ? window.$nuxt.$router : window.next.router).push(`/item/${i}`), id);
    const remove = page.locator("#absh-item button", { hasText: "Remove from" });
    await expect(remove).toBeVisible({ timeout: 30_000 });
    await page.screenshot({ path: join(dir, "book-on.png") });
    await remove.click();
    await page.mouse.move(0, 0);
    await page.screenshot({ path: join(dir, "book-confirm.png") });
    await page.locator("#absh-item button", { hasText: "Yes, remove" }).click();
    await expect(page.locator("#absh-item button", { hasText: "Copy to" }))
      .toBeVisible({ timeout: 45_000 });
    await page.screenshot({ path: join(dir, "book-off.png") });

    // A collection and a series, each offering its books in one button.
    const auth = { Authorization: `Bearer ${state.token}`, "Content-Type": "application/json" };
    const ids = (await (await fetch(`${state.absUrl}/api/libraries/${state.libraryId}/items` +
      "?limit=0&minified=1", { headers: auth })).json()).results
      .filter((i) => state.titles.slice(0, 2).includes(i.media.metadata.title)).map((i) => i.id);
    const col = await (await fetch(`${state.absUrl}/api/collections`, { method: "POST",
      headers: auth, body: JSON.stringify({ libraryId: state.libraryId,
                                            name: "Shelf of two", books: ids }) })).json();
    await page.evaluate((p) => (window.$nuxt ? window.$nuxt.$router : window.next.router).push(p), `/collection/${col.id}`);
    await expect(page.locator("#absh-group button")).toBeVisible({ timeout: 30_000 });
    await page.screenshot({ path: join(dir, "collection.png") });
    await page.locator("#absh-group button").click();
    await expect(page.locator("#absh-group")).toContainText("✓ All 2", { timeout: 45_000 });
    await page.screenshot({ path: join(dir, "collection-done.png") });
    await fetch(`${state.absUrl}/api/collections/${col.id}`, { method: "DELETE", headers: auth });
    const series = (await (await fetch(`${state.absUrl}/api/libraries/${state.libraryId}/series` +
      "?limit=50", { headers: auth })).json()).results.find((x) => x.name === state.series.name);
    await page.evaluate((p) => (window.$nuxt ? window.$nuxt.$router : window.next.router).push(p),
                        `/library/${state.libraryId}/series/${series.id}`);
    await expect(page.locator("#absh-group button")).toBeVisible({ timeout: 30_000 });
    await page.screenshot({ path: join(dir, "series.png") });
    emptyDevice(state);
    await page.close();
  });

});
