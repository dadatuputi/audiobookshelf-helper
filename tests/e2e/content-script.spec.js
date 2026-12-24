/* The content script's DOM contract, and what the built bundles must contain.
 *
 * The content script is no longer declared in the manifest - it is registered
 * at runtime for the one origin the user grants. extension.spec.js drives that
 * whole path in a real Chromium, including the injection itself; these tests
 * pin the DOM assumptions the script makes, in both browsers.
 *
 * There used to be a Firefox test here that installed the built add-on through
 * playwright-webextext. It cannot run against this manifest:
 * playwright-webextext@0.0.5 crashes on any MV3 add-on with no content_scripts,
 * because overridePermissions() short-circuits into
 * `manifest.optional_permissions.length` when that key is absent
 * (dist/firefox_browser.js, and it means optional_host_permissions anyway).
 * Firefox manifest validation is covered by web-ext lint, which is Mozilla's
 * own addons-linter and the same check AMO runs on submission.
 */
import { test, expect } from "@playwright/test";
import { readFileSync, existsSync } from "node:fs";
import { resolve, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, "../..");
const distChrome = resolve(root, "extension/dist/chrome");
const distFirefox = resolve(root, "extension/dist/firefox");
const contentJs = resolve(root, "extension/src/content.js");

/* The content script only needs #toolbar to exist on a /library/ URL. */
const PAGE = `<!doctype html><html><body>
  <div id="app">
    <div id="toolbar" role="toolbar" aria-label="Library Toolbar"></div>
    <div id="shelf"></div>
  </div>
</body></html>`;

const stubRoute = (target) =>
  target.route("**/library/**", (r) =>
    r.fulfill({ status: 200, contentType: "text/html", body: PAGE }));

/* A content script always has the extension APIs beside it - the polyfill is
 * injected with it, by registration and by the fallback alike. These tests
 * inject the file into a bare page instead, so the page has to supply the
 * little of that surface the script touches, or the script dies on the first
 * line that reaches for it and the DOM contract goes untested. */
const stubBrowser = (target) => target.addInitScript(() => {
  window.browser = {
    runtime: {
      sendMessage: () => Promise.reject(new Error("no helper in this harness")),
      onMessage: { addListener() {} },
    },
  };
});

/* These run under both projects and do not need the extension installed -
 * they pin the DOM contract the content script relies on. */
test.describe("content script behaviour", () => {
  // Screenshots for the docs are taken at twice the pixels.
  test.use({ deviceScaleFactor: process.env.ABSH_SHOTS ? 2 : 1 });

  test("injects exactly once, even after the toolbar re-renders", async ({ page }) => {
    await stubRoute(page);
    await stubBrowser(page);
    await page.goto("https://abs.test/library/main");
    await page.addScriptTag({ content: readFileSync(contentJs, "utf8") });
    await expect(page.locator("#absh-sync-btn")).toHaveCount(1);

    // Vue replaces the toolbar on navigation; the MutationObserver should put
    // the button back without ever duplicating it.
    await page.evaluate(() => {
      document.getElementById("toolbar")
        .replaceWith(Object.assign(document.createElement("div"), { id: "toolbar" }));
    });
    await expect(page.locator("#absh-sync-btn")).toHaveCount(1);
  });

  test("does nothing when there is no toolbar", async ({ page }) => {
    await page.route("**/library/**", (r) =>
      r.fulfill({ status: 200, contentType: "text/html", body: "<html><body></body></html>" }));
    await stubBrowser(page);
    await page.goto("https://abs.test/library/empty");
    await page.addScriptTag({ content: readFileSync(contentJs, "utf8") });
    await expect(page.locator("#absh-sync-btn")).toHaveCount(0);
  });

  /* A collection page: the heading row the app draws, and a helper that
   * answers the few messages the page asks. 12 books of 1GB, none on it. */
  const GB = 1024 ** 3;
  const groupPage = async (page, free, tags = null) => {
    await page.route("**/collection/**", (r) => r.fulfill({ status: 200, contentType: "text/html",
      body: `<!doctype html><html><body><div id="page-wrapper"><div class="row">
               <h1>Twelve</h1><button>Play All</button></div></div></body></html>` }));
    await page.addInitScript(({ GB, free, tags }) => {
      const ids = Array.from({ length: 12 }, (_, i) => `li_${i}`);
      window.SENT = [];
      const answer = (m) => {
        if (m.type === "status") {
          return { backend: "native", both: [], deviceOnly: [], free: { free },
                   serverOnly: ids.map((id) => ({ id, title: id, size: GB })) };
        }
        if (m.type === "group") return ids;
        if (m.type === "tagsAsk") return tags;
        if (m.type === "jobAdd") return { current: null, queue: [], last: null };
        return null;
      };
      window.browser = { runtime: {
        sendMessage: (m) => { window.SENT.push(m); return Promise.resolve({ ok: true, data: answer(m) }); },
        onMessage: { addListener() {} },
      } };
    }, { GB, free, tags });
    await page.goto("https://abs.test/collection/col_1");
    await page.addScriptTag({ content: readFileSync(contentJs, "utf8") });
  };

  test("a collection's books copy in one click, asked once more when there are many",
    async ({ page }) => {
    await groupPage(page, 40 * GB);
    const box = page.locator("#absh-group");
    const go = box.locator("button", { hasText: "Copy collection to" });
    await expect(go).toHaveText("Copy collection to the player · 12 books, 12GB");
    // In the heading's own row, beside the page's buttons.
    expect(await box.evaluate((el) => el.parentElement.querySelector(":scope > h1") !== null))
      .toBe(true);
    expect(await page.evaluate(() => SENT.find((m) => m.type === "group")))
      .toMatchObject({ kind: "collection", id: "col_1" });

    // More than ten: asked in place, and No leaves it alone.
    await go.click();
    await expect(box).toContainText("Copy 12 books, 12GB to the player?");
    await box.locator("button", { hasText: "No" }).click();
    await expect(go).toBeVisible();
    expect(await page.evaluate(() => SENT.some((m) => m.type === "jobAdd"))).toBe(false);

    await go.click();
    await box.locator("button", { hasText: "Yes, copy 12 books" }).click();
    const add = await page.evaluate(() => SENT.find((m) => m.type === "jobAdd"));
    expect(add.op).toBe("pull");
    expect(add.items.map((i) => i.ref)).toEqual(Array.from({ length: 12 }, (_, i) => `li_${i}`));
  });

  test("asks about tags before a copy, and a let-go question copies nothing", async ({ page }) => {
    await groupPage(page, 40 * GB, { ask: true, write: false });
    const box = page.locator("#absh-group");
    const go = box.locator("button", { hasText: "Copy collection to" });
    await go.click();
    await box.locator("button", { hasText: "Yes, copy 12 books" }).click();
    const ask = page.locator("#absh-ask");
    await expect(ask).toContainText("Embed Metadata");
    await page.keyboard.press("Escape");
    await expect(ask).toHaveCount(0);
    expect(await page.evaluate(() => SENT.some((m) => m.type === "jobAdd"))).toBe(false);

    await go.click();
    await box.locator("button", { hasText: "Yes, copy 12 books" }).click();
    await ask.locator("input[type=checkbox]").check();
    await ask.locator("button", { hasText: "Embed tags" }).click();
    const add = await page.evaluate(() => SENT.find((m) => m.type === "jobAdd"));
    expect(add.writeTags).toBe(true);
    expect(await page.evaluate(() => SENT.find((m) => m.type === "tagsRemember")))
      .toMatchObject({ value: "always" });
  });

  test("a book changed on the server since it was copied offers an update", async ({ page }) => {
    await page.route("**/item/**", (r) => r.fulfill({ status: 200, contentType: "text/html",
      body: `<!doctype html><html><body><div class="row"><button class="abs-btn bg-success">Play</button></div></body></html>` }));
    await page.addInitScript(() => {
      window.SENT = [];
      const answer = (m) => {
        if (m.type === "status") {
          return { backend: "native", serverOnly: [], deviceOnly: [], free: {},
                   both: [{ name: "A - B.m4a", itemId: "li_1", title: "B", stale: true,
                            item: { id: "li_1", title: "B" } }] };
        }
        if (m.type === "tagsAsk") return { ask: false, write: true };
        if (m.type === "jobAdd") return { current: null, queue: [], last: null };
        return null;
      };
      window.browser = { runtime: {
        sendMessage: (m) => { window.SENT.push(m); return Promise.resolve({ ok: true, data: answer(m) }); },
        onMessage: { addListener() {} },
      } };
    });
    await page.goto("https://abs.test/item/li_1");
    await page.addScriptTag({ content: readFileSync(contentJs, "utf8") });
    const item = page.locator("#absh-item");
    await expect(item).toContainText("changed in Audiobookshelf since it was copied");
    await item.locator("button", { hasText: "Update on" }).click();
    await expect.poll(() => page.evaluate(() => SENT.find((m) => m.type === "jobAdd")))
      .toMatchObject({ op: "pull", writeTags: true, items: [{ ref: "li_1" }] });
    expect((await page.evaluate(() => SENT.find((m) => m.type === "jobAdd"))).force).toBeUndefined();
  });

  test("a book already on the player can be copied again from its page", async ({ page }) => {
    await page.route("**/item/**", (r) => r.fulfill({ status: 200, contentType: "text/html",
      body: `<!doctype html><html><body><div class="row"><button class="abs-btn bg-success">Play</button></div></body></html>` }));
    await page.addInitScript(() => {
      window.SENT = [];
      const answer = (m) => {
        if (m.type === "status") {
          return { backend: "native", serverOnly: [], deviceOnly: [], free: {},
                   both: [{ name: "A - B.m4a", itemId: "li_1", title: "B", stale: false,
                            item: { id: "li_1", title: "B" } }] };
        }
        if (m.type === "tagsAsk") return { ask: false, write: true };
        if (m.type === "jobAdd") return { current: null, queue: [], last: null };
        return null;
      };
      window.browser = { runtime: {
        sendMessage: (m) => { window.SENT.push(m); return Promise.resolve({ ok: true, data: answer(m) }); },
        onMessage: { addListener() {} },
      } };
    });
    await page.goto("https://abs.test/item/li_1");
    await page.addScriptTag({ content: readFileSync(contentJs, "utf8") });
    const item = page.locator("#absh-item");
    await expect(item).toContainText("✓ On");
    await expect(item.locator("button", { hasText: "Update on" })).toHaveCount(0);
    await item.locator("button", { hasText: "Force copy" }).click();
    await expect.poll(() => page.evaluate(() => SENT.find((m) => m.type === "jobAdd")))
      .toMatchObject({ op: "pull", force: true, items: [{ ref: "li_1", title: "B" }] });
  });

  test("a helper error that names a folder stays off the page", async ({ page }) => {
    await page.route("**/item/**", (r) => r.fulfill({ status: 200, contentType: "text/html",
      body: `<!doctype html><html><body><div class="row"><button class="abs-btn bg-success">Play</button></div></body></html>` }));
    await page.addInitScript(() => {
      window.browser = { runtime: {
        sendMessage: (m) => m.type === "status"
          ? Promise.resolve({ ok: false, error: "device not mounted at /Volumes/MUSICSD" })
          : Promise.resolve({ ok: true, data: null }),
        onMessage: { addListener() {} },
      } };
    });
    await page.goto("https://abs.test/item/li_1");
    await page.addScriptTag({ content: readFileSync(contentJs, "utf8") });
    await expect(page.locator("#absh-item")).toContainText("open the extension to see why");
    // Not in the text, and not in any attribute the page's scripts could read.
    expect(await page.evaluate(() => document.documentElement.outerHTML)).not.toContain("MUSICSD");
  });

  /* A server address or an API path is not a folder on this computer, and
   * hiding the errors that name one hid the useful ones: a wrong key, a
   * server that does not answer. A local path still never reaches the page,
   * whatever else the error holds. */
  const itemError = async (page, error) => {
    await page.route("**/item/**", (r) => r.fulfill({ status: 200, contentType: "text/html",
      body: `<!doctype html><html><body><div class="row"><button class="abs-btn bg-success">Play</button></div></body></html>` }));
    await page.addInitScript((error) => {
      window.browser = { runtime: {
        sendMessage: (m) => m.type === "status"
          ? Promise.resolve({ ok: false, error })
          : Promise.resolve({ ok: true, data: null }),
        onMessage: { addListener() {} },
      } };
    }, error);
    // Served under a path, as many reverse-proxied servers are.
    await page.goto("https://abs.test/audiobookshelf/item/li_1");
    await page.addScriptTag({ content: readFileSync(contentJs, "utf8") });
    return page.locator("#absh-item");
  };

  for (const error of [
    "Audiobookshelf /api/me responded 401 - check the API key",
    "cannot reach Audiobookshelf at https://abs.test/audiobookshelf",
    "GET https://abs.test/audiobookshelf/api/items/li_1 responded 500",
    "cannot reach Audiobookshelf at http://192.168.1.20:13378 (timed out)",
    // The deepest routes the helper and the extension call.
    "GET https://abs.test/audiobookshelf/api/items/li_1/file/123/download responded 404",
    "Audiobookshelf /api/libraries/lib_1/items responded 500",
    "POST /api/tools/item/li_1/embed-metadata responded 403",
  ]) {
    test(`an error with no local path is shown: ${error}`, async ({ page }) => {
      await expect(await itemError(page, error)).toContainText(error);
    });
  }

  for (const [error, secret] of [
    ["cannot open file:///home/ann/player/AUDIOBOOKS", "/home/ann"],
    ["GET https://abs.example.com/api/items failed; wrote /Volumes/MUSICSD/x.m4a", "MUSICSD"],
    ["device not mounted at E:\\AUDIOBOOKS", "AUDIOBOOKS"],
    ["Audiobookshelf /api/../../Users/ann responded 404", "Users/ann"],
    ["cannot reach http://abs.test/x?dir=/home/bob/player", "/home/bob"],
    // Joined onto an address, a path is still a path: one after the API's
    // own, or one after the server's that is not the page's own path.
    ["copy failed: http://h/api/items/x:/Users/ann/Music", "Users/ann"],
    ["upload to http://h/abs/Volumes/MUSICSD failed", "MUSICSD"],
    ["copy failed: https://abs.test/audiobookshelf/api/items/x:/Users/ann/Music", "Users/ann"],
    ["copy failed: https://abs.test/audiobookshelf/api/items/x,/Users/ann/Music", "Users/ann"],
    ["upload to https://abs.test/audiobookshelf/Volumes/MUSICSD failed", "MUSICSD"],
    ["upload to https://abs.test/Volumes/MUSICSD failed", "MUSICSD"],
    ["upload to https://abs.test/audiobookshelf/MUSICSD/.. failed", "MUSICSD"],
    // After /api, only the routes Audiobookshelf has: anything deeper or
    // unknown is a path like any other, on the page's own server or not.
    ["GET https://abs.test/audiobookshelf/api/Users/bradford/Music failed", "bradford"],
    ["GET http://h:13378/abs/api/Users/bradford/Music failed", "bradford"],
    ["Audiobookshelf /api/Users/bradford/Music responded 404", "bradford"],
    ["GET https://abs.test/audiobookshelf/api/items/li_1/Users/ann failed", "Users/ann"],
    // A path percent-encoded in a query is still a path.
    ["cannot reach http://abs.test/x?dir=%2Fhome%2Fbob%2Fplayer", "bob"],
    ["GET https://abs.test/audiobookshelf/api/me?next=%2fhome%2fbob failed", "bob"],
    ["copy failed for C:%5CUsers%5Cann", "Users%5Cann"],
  ]) {
    test(`an error naming a local path stays off the page: ${error}`, async ({ page }) => {
      await expect(await itemError(page, error)).toContainText("open the extension to see why");
      expect(await page.evaluate(() => document.documentElement.outerHTML)).not.toContain(secret);
    });
  }

  /* A shelf with one cover, and a helper that has two books neither on the
   * player. The page reuses that cover for another book as it scrolls. */
  const shelfPage = async (page, deviceOnly = []) => {
    await page.route("**/library/**", (r) => r.fulfill({ status: 200, contentType: "text/html",
      body: `<!doctype html><html><body><div id="toolbar"></div>
               <div id="book-card-0" data-absh-id="li_1"><div id="cover-area-0"></div></div>
             </body></html>` }));
    await page.addInitScript((deviceOnly) => {
      window.SENT = [];
      const answer = (m) => {
        if (m.type === "status") {
          return { backend: "native", both: [], free: {}, deviceOnly,
                   serverOnly: [{ id: "li_1", title: "One", size: 1 },
                                { id: "li_2", title: "Two", size: 2 }] };
        }
        if (m.type === "tagsAsk") return { ask: false, write: false };
        // A removal is done at once; an upload fails, the library refusing it.
        if (m.type === "jobAdd") {
          if (m.op === "pull") return { current: null, queue: [], last: null };
          const bad = m.op === "push";
          return { current: null, queue: [], added: 1, last: { id: 1, op: m.op, error: "",
            items: m.items.map((i) => ({ ...i, state: bad ? "failed" : "done",
                                         ...(bad ? { error: "The library refused it" } : {}) })) } };
        }
        return null;
      };
      window.browser = { runtime: {
        sendMessage: (m) => { window.SENT.push(m); return Promise.resolve({ ok: true, data: answer(m) }); },
        onMessage: { addListener() {} },
      } };
    }, deviceOnly);
    await page.goto("https://abs.test/library/main");
    await page.addScriptTag({ content: readFileSync(contentJs, "utf8") });
  };

  test("a cover reused for another book copies only that book", async ({ page }) => {
    await shelfPage(page);
    const strip = page.locator("#book-card-0 .absh-badge");
    await expect(strip).toHaveText("Copy to player");
    await expect(strip).toHaveAttribute("data-absh-id", "li_1");

    // The app hands the same element to the next book.
    await page.evaluate(() =>
      document.getElementById("book-card-0").setAttribute("data-absh-id", "li_2"));
    await expect(strip).toHaveAttribute("data-absh-id", "li_2");
    await strip.click();
    await expect.poll(() => page.evaluate(() => SENT.filter((m) => m.type === "jobAdd").length))
      .toBe(1);
    // Long enough for a second listener's copy to have been sent, if there were one.
    await page.waitForTimeout(300);
    const adds = await page.evaluate(() => SENT.filter((m) => m.type === "jobAdd"));
    expect(adds.map((a) => a.items.map((i) => i.ref))).toEqual([["li_2"]]);
  });

  test("a book only on the player is deleted from the panel only once confirmed",
    async ({ page }) => {
    await page.clock.install();
    await shelfPage(page, [{ name: "Ann - Lost.m4a", title: "Lost", author: "Ann", bytes: 3e8 }]);
    await page.addStyleTag({ content: readFileSync(resolve(root, "extension/src/content.css"), "utf8") });
    const panel = page.locator("#absh-panel");
    const row = panel.locator(".absh-panel-row", { hasText: "Lost" });
    const removes = () => page.evaluate(() =>
      SENT.filter((m) => m.type === "remove" || (m.type === "jobAdd" && m.op === "remove")));

    // The ✕ says what it deletes and from where; a bare "✕" says neither.
    const del = row.getByRole("button", { name: "Delete Lost from the player" });
    // One click asks, in the row; Keep lets it go.
    await del.click();
    await expect(row).toContainText("Delete from the player?");
    const keep = row.getByRole("button", { name: "Keep" });
    await expect(keep).toBeFocused();
    // The question is read with both answers, not left to be found.
    await expect(keep).toHaveAccessibleDescription("Delete from the player? The library doesn't have it.");
    await expect(row.getByRole("button", { name: "Yes, remove" }))
      .toHaveAccessibleDescription("Delete from the player? The library doesn't have it.");
    if (process.env.ABSH_SHOTS) {
      await panel.screenshot({ path: join(process.env.ABSH_SHOTS, "abs-panel-confirm.png") });
    }
    await keep.click();
    await expect(del).toBeVisible();
    // Focus goes back to the ✕ it came from, not to the top of the page.
    await expect(del).toBeFocused();
    expect(await removes()).toEqual([]);

    // Left alone, the question lapses by itself.
    await del.click();
    await expect(row.getByRole("button", { name: "Yes, remove" })).toBeVisible();
    await page.clock.runFor(7000);
    await expect(del).toBeVisible();
    await expect(del).toBeFocused();

    // Escape lets it go too.
    await del.click();
    await page.keyboard.press("Escape");
    await expect(del).toBeVisible();
    await expect(del).toBeFocused();
    expect(await removes()).toEqual([]);

    // Focus elsewhere in the page stays there when the question lapses.
    await del.click();
    await page.evaluate(() => {
      const b = document.createElement("button");
      b.id = "elsewhere";
      document.body.appendChild(b);
      b.focus();
    });
    await page.clock.runFor(7000);
    await expect(del).toBeVisible();
    await expect(page.locator("#elsewhere")).toBeFocused();

    // An upload that fails leaves the row as it was, its button usable again.
    await row.getByRole("button", { name: "Upload" }).click();
    await expect(page.locator("#absh-note")).toHaveText("The library refused it");
    await expect(row.getByRole("button", { name: "Upload" })).toBeEnabled();

    await del.click();
    await row.getByRole("button", { name: "Yes, remove" }).click();
    // Queued, as the popup queues one, not sent past the queue.
    await expect.poll(removes).toMatchObject([{ type: "jobAdd", op: "remove",
      items: [{ key: "Ann - Lost.m4a", ref: "Ann - Lost.m4a", title: "Lost" }] }]);
  });

  /* The page's own scripts share the DOM these buttons live in, and can
   * click them with .click(). Only a person's click, or Playwright's, which
   * the browser marks as trusted, may copy, upload, delete or save a choice. */
  test("a click the page's own script makes does nothing", async ({ page }) => {
    await shelfPage(page, [{ name: "Ann - Lost.m4a", title: "Lost", author: "Ann", bytes: 3e8 }]);
    const row = page.locator("#absh-panel .absh-panel-row", { hasText: "Lost" });
    const strip = page.locator("#book-card-0 .absh-badge");
    await expect(strip).toHaveText("Copy to player");
    const del = row.getByRole("button", { name: "Delete Lost from the player" });
    const scripted = (loc) => loc.evaluate((el) => el.click());

    await scripted(strip);
    await scripted(row.getByRole("button", { name: "Upload" }));
    await scripted(del);
    await expect(row).not.toContainText("Delete from the player?");
    // Asked by a person, then answered by the page: still nothing.
    await del.click();
    await scripted(row.getByRole("button", { name: "Yes, remove" }));
    await page.waitForTimeout(300);
    const acted = () => page.evaluate(() => SENT.filter((m) => !["status", "jobState", "playerName"].includes(m.type)));
    expect(await acted()).toEqual([]);

    // A person's click still works.
    await strip.click();
    await expect.poll(async () => (await acted()).map((m) => m.type)).toEqual(["tagsAsk", "jobAdd"]);
  });

  test("the page's own script cannot answer the tags question, or tick its box", async ({ page }) => {
    await groupPage(page, 40 * GB, { ask: true, write: false });
    const box = page.locator("#absh-group");
    await box.locator("button", { hasText: "Copy collection to" }).click();
    await box.locator("button", { hasText: "Yes, copy 12 books" }).click();
    const ask = page.locator("#absh-ask");
    await expect(ask).toContainText("Embed Metadata");
    // Ticked and answered by script: the question stays, nothing is sent.
    await ask.locator("input[type=checkbox]").evaluate((cb) => { cb.checked = true; });
    await ask.locator("button", { hasText: "Embed tags" }).evaluate((b) => b.click());
    await expect(ask).toBeVisible();
    // A person answers: the copy goes as they said, and the box the page
    // ticked is not taken as "don't ask again".
    await ask.locator("button", { hasText: "Copy as is" }).click();
    await expect.poll(() => page.evaluate(() => SENT.find((m) => m.type === "jobAdd")))
      .toMatchObject({ writeTags: false });
    expect(await page.evaluate(() => SENT.some((m) => m.type === "tagsRemember"))).toBe(false);
  });

  /* Two libraries, and a helper that answers each by the library asked
   * for: in lib_2, li_9 is on the player; in the default one, nothing is.
   * Pages without the library in their address (v2's /item, /collection)
   * learn it from the app. */
  const twoLibraries = async (page, path, body, appLibrary = null) => {
    await page.route(/abs\.test\/(library|item|collection)\//, (r) =>
      r.fulfill({ status: 200, contentType: "text/html", body }));
    await page.addInitScript(({ appLibrary }) => {
      window.SENT = [];
      window.HEARD = [];
      if (appLibrary) {
        // v2's app keeps the library it shows in its store; page-hook.js reads it.
        window.$nuxt = { $store: { state: { libraries: { currentLibraryId: appLibrary } } } };
      }
      const answer = (m) => {
        if (m.type === "status") {
          const lib = m.libraryId || "lib_1";
          const nine = { id: "li_9", title: "Nine", size: 9 };
          return lib === "lib_2"
            ? { backend: "native", libraryId: lib, free: {}, deviceOnly: [{ name: "X.m4a", title: "X" }],
                serverOnly: [{ id: "li_8", title: "Eight", size: 8 }],
                both: [{ name: "N - Nine.m4a", itemId: "li_9", title: "Nine", item: nine }] }
            : { backend: "native", libraryId: lib, free: {}, deviceOnly: [], both: [],
                serverOnly: [{ id: "li_1", title: "One", size: 1 }] };
        }
        // A group's books are the library's own: asked of another, another's.
        if (m.type === "group") return m.libraryId === "lib_2" ? ["li_8", "li_9"] : ["li_1"];
        if (m.type === "tagsAsk") return { ask: false, write: false };
        if (m.type === "jobAdd") return { current: null, queue: [], last: null };
        return null;
      };
      window.browser = { runtime: {
        sendMessage: (m) => { window.SENT.push(m); return Promise.resolve({ ok: true, data: answer(m) }); },
        onMessage: { addListener(fn) { window.HEARD.push(fn); } },
      } };
    }, { appLibrary });
    await page.goto(`https://abs.test${path}`);
    if (appLibrary) {
      await page.addScriptTag({ content: readFileSync(resolve(root, "extension/src/page-hook.js"), "utf8") });
    }
    await page.addScriptTag({ content: readFileSync(contentJs, "utf8") });
  };
  const sent = (page, type) => page.evaluate((t) => SENT.filter((m) => m.type === t), type);

  test("a library other than the first: the player is read, and books copied, for that library",
    async ({ page }) => {
    await twoLibraries(page, "/library/lib_2/items", `<!doctype html><html><body>
      <div id="toolbar"></div>
      <div id="book-card-0" data-absh-id="li_9"><div id="cover-area-0"></div></div>
      <div id="book-card-1" data-absh-id="li_8"><div id="cover-area-1"></div></div></body></html>`);
    await expect(page.locator("#book-card-0 .absh-badge")).toHaveText("✓ On the player");
    expect((await sent(page, "status")).every((m) => m.libraryId === "lib_2")).toBe(true);

    // What another page asked for - the first library - says nothing about this one.
    await page.evaluate(() => HEARD.forEach((fn) => fn({ type: "status",
      status: { libraryId: "lib_1", both: [], deviceOnly: [], serverOnly: [] } })));
    await page.waitForTimeout(300);
    await expect(page.locator("#book-card-0 .absh-badge")).toHaveText("✓ On the player");

    await page.locator("#book-card-1 .absh-badge").click();
    await expect.poll(() => sent(page, "jobAdd"))
      .toMatchObject([{ op: "pull", libraryId: "lib_2", items: [{ ref: "li_8" }] }]);
    // An upload from the panel goes to the library the page shows.
    await page.locator("#absh-panel").getByRole("button", { name: "Upload" }).click();
    await expect.poll(async () => (await sent(page, "jobAdd")).filter((m) => m.op === "push"))
      .toMatchObject([{ items: [{ ref: "X.m4a" }], libraryId: "lib_2" }]);

    // Moving to another library without a page load reads the player again, for it.
    await page.evaluate(() => {
      history.pushState({}, "", "/library/lib_1/items");
      document.body.appendChild(document.createElement("div"));
    });
    await expect.poll(async () => (await sent(page, "status")).at(-1).libraryId).toBe("lib_1");
    await expect(page.locator("#book-card-0 .absh-badge")).toHaveText("Copy to player");
  });

  /* The page's own scripts can post anything to the window. What the
   * content script believes comes from the helper's answer and from what
   * page-hook.js writes on the page, never from a message they could forge. */
  test("a message posted by the page does not choose the library", async ({ page }) => {
    await twoLibraries(page, "/item/li_9", `<!doctype html><html><body><div class="row">
      <button class="abs-btn bg-success">Play</button></div></body></html>`);
    await expect(page.locator("#absh-item")).toContainText("Not on the player yet");
    await page.evaluate(() => window.postMessage({ source: "ABSH_ITEMS",
      items: [{ id: "li_9", title: "Nine", author: "N", libraryId: "lib_2" }] }, location.origin));
    await page.waitForTimeout(400);
    await expect(page.locator("#absh-item")).toContainText("Not on the player yet");
    expect((await sent(page, "status")).every((m) => m.libraryId !== "lib_2")).toBe(true);
  });

  test("a book's page in v2 knows the app's library before the book arrives", async ({ page }) => {
    await twoLibraries(page, "/item/li_9", `<!doctype html><html><body><div class="row">
      <button class="abs-btn bg-success">Play</button></div></body></html>`, "lib_2");
    await expect(page.locator("#absh-item")).toContainText("✓ On the player");
    expect((await sent(page, "status")).every((m) => m.libraryId === "lib_2")).toBe(true);
  });

  test("a v2 collection's books are copied from the app's library", async ({ page }) => {
    await twoLibraries(page, "/collection/col_1", `<!doctype html><html><body>
      <div id="page-wrapper"><div class="row"><h1>Two</h1></div></div></body></html>`, "lib_2");
    const go = page.locator("#absh-group button", { hasText: "Copy collection to" });
    await expect(go).toHaveText(/1 left/);
    expect(await sent(page, "group")).toMatchObject([{ kind: "collection", id: "col_1", libraryId: "lib_2" }]);
    await go.click();
    await expect.poll(() => sent(page, "jobAdd"))
      .toMatchObject([{ op: "pull", libraryId: "lib_2", items: [{ ref: "li_8" }] }]);
  });

  test("a v2 collection waits for the app's library rather than asking the default one", async ({ page }) => {
    // page-hook.js stamps the app's library on its own schedule; on a slow
    // machine the content script is up and asking first.
    await twoLibraries(page, "/collection/col_1", `<!doctype html><html><body>
      <div id="page-wrapper"><div class="row"><h1>Two</h1></div></div></body></html>`);
    await page.waitForTimeout(400);
    expect(await sent(page, "group")).toEqual([]);
    await page.evaluate(() => {
      window.$nuxt = { $store: { state: { libraries: { currentLibraryId: "lib_2" } } } };
    });
    await page.addScriptTag({ content: readFileSync(resolve(root, "extension/src/page-hook.js"), "utf8") });
    const go = page.locator("#absh-group button", { hasText: "Copy collection to" });
    await expect(go).toHaveText(/1 left/);
    expect(await sent(page, "group")).toMatchObject([{ kind: "collection", id: "col_1", libraryId: "lib_2" }]);
    await go.click();
    await expect.poll(() => sent(page, "jobAdd"))
      .toMatchObject([{ op: "pull", libraryId: "lib_2", items: [{ ref: "li_8" }] }]);
  });

  test("a v2 collection whose library turns up late drops the books it was given without one",
    async ({ page }) => {
    await twoLibraries(page, "/collection/col_1", `<!doctype html><html><body>
      <div id="page-wrapper"><div class="row"><h1>Two</h1></div></div></body></html>`);
    // Nothing says which library for long enough: the helper's choice it is.
    await expect.poll(() => sent(page, "group"), { timeout: 5000 })
      .toMatchObject([{ kind: "collection", id: "col_1" }]);
    expect((await sent(page, "group"))[0].libraryId).toBeUndefined();
    await page.evaluate(() => {
      window.$nuxt = { $store: { state: { libraries: { currentLibraryId: "lib_2" } } } };
    });
    await page.addScriptTag({ content: readFileSync(resolve(root, "extension/src/page-hook.js"), "utf8") });
    await expect.poll(async () => (await sent(page, "group")).map((m) => m.libraryId))
      .toEqual([undefined, "lib_2"]);
    const go = page.locator("#absh-group button", { hasText: "Copy collection to" });
    await expect(go).toHaveText(/1 left/);
    await go.click();
    await expect.poll(() => sent(page, "jobAdd"))
      .toMatchObject([{ op: "pull", libraryId: "lib_2", items: [{ ref: "li_8" }] }]);
  });

  test("a collection too big for the player says so instead of starting", async ({ page }) => {
    await groupPage(page, 5 * GB);
    const box = page.locator("#absh-group");
    await expect(box).toContainText("Needs 12GB; the player has 5.0GB free");
    await expect(box.locator("button")).toBeDisabled();
  });
});

test.describe("built artefacts", () => {
  test("both manifests are valid and browser-appropriate", () => {
    const ff = JSON.parse(readFileSync(resolve(distFirefox, "manifest.json"), "utf8"));
    const cr = JSON.parse(readFileSync(resolve(distChrome, "manifest.json"), "utf8"));
    expect(ff.manifest_version).toBe(3);
    expect(cr.manifest_version).toBe(3);
    expect(ff.background.scripts).toContain("background.js");
    expect(cr.background.service_worker).toBe("background.js");
    // AMO requires an explicit id for a signed add-on
    expect(ff.browser_specific_settings.gecko.id).toBeTruthy();
    expect(cr.browser_specific_settings).toBeUndefined();
  });

  test("neither manifest asks for host access up front", () => {
    // The single biggest store-review risk was <all_urls> plus a content
    // script matching every site. Both are now requested at runtime instead.
    for (const m of [
      JSON.parse(readFileSync(resolve(distFirefox, "manifest.json"), "utf8")),
      JSON.parse(readFileSync(resolve(distChrome, "manifest.json"), "utf8"))
    ]) {
      expect(m.host_permissions).toBeUndefined();
      expect(m.content_scripts).toBeUndefined();
      expect(m.optional_host_permissions).toEqual(["*://*/*"]);
      expect(m.permissions).toContain("scripting");
    }
  });

  test("no file of the extension can be loaded by a web page", () => {
    // page-hook.js reaches the page as a registered MAIN-world script, which
    // the browser injects itself. Listing it as web-accessible for every
    // site let any site load it by the extension's fixed id, and so tell
    // that the extension is installed.
    for (const m of [
      JSON.parse(readFileSync(resolve(distFirefox, "manifest.json"), "utf8")),
      JSON.parse(readFileSync(resolve(distChrome, "manifest.json"), "utf8"))
    ]) {
      expect(m.web_accessible_resources).toBeUndefined();
    }
  });

  test("both bundles ship the icons the stores require", () => {
    for (const dir of [distFirefox, distChrome]) {
      const m = JSON.parse(readFileSync(resolve(dir, "manifest.json"), "utf8"));
      for (const size of ["16", "48", "128"]) {
        expect(m.icons[size]).toBeTruthy();
        expect(existsSync(resolve(dir, m.icons[size]))).toBe(true);
      }
    }
  });
});
