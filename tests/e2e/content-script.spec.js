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
        if (m.type === "jobAdd") return { current: null, queue: [], last: null };
        if (m.type === "remove") return { errors: [] };
        if (m.type === "push") return { errors: ["The library refused it"] };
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
    const removes = () => page.evaluate(() => SENT.filter((m) => m.type === "remove"));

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
    await expect.poll(removes).toEqual([{ type: "remove", names: ["Ann - Lost.m4a"] }]);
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
