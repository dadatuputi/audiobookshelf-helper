/* Puts the player on Audiobookshelf's own pages.
 *
 * Each cover gets a strip saying whether that book is on the player, being
 * copied, or not there yet - and then the strip is the button that copies it.
 * A book's own page gets "Copy to <player>" beside Play, with the player's
 * state under it. A series, author, collection or playlist page gets one
 * button that copies everything it lists. Books on the player that the
 * library does not have appear in a panel of their own, with an upload
 * button.
 *
 * Registered for the whole server, under its path if it has one (see
 * background.js syncContentScript):
 * Audiobookshelf changes pages without loading them, so this decides what is
 * on the page every time the page changes, and does nothing where there is
 * nothing for it.
 *
 * Which book a cover is comes from page-hook.js, which reads it from
 * Audiobookshelf's own component and writes it on the cover as data-absh-id.
 * Titles are the fallback, and cannot tell two versions of a book apart.
 *
 * Everything here is additive. If the mapping is unavailable the page is left
 * exactly as it was, rather than showing badges that might be wrong.
 */
(function () {
  // The background also injects this as a fallback (see syncContentScript):
  // a registered content script does not always run, so a second copy may
  // arrive. Running twice would double the observers and the badges.
  if (window.__abshLoaded) return;
  window.__abshLoaded = true;

  "use strict";

  const BTN_ID = "absh-sync-btn";
  const PANEL_ID = "absh-panel";
  const BADGE = "absh-badge";
  const RESTORE_ID = "absh-folder-notice";
  const TAG = "ABSH_ITEMS";

  /* id -> {title, author}, learned from the page's own API traffic. */
  const KNOWN = new Map();
  /* The copy queue, as the background last said. */
  let JOB = { current: null, queue: [], last: null };

  /* The background tells this tab when the copy queue moves. A tab it does
     not find, though, waits forever - Firefox's own test run did, with the
     book on the player and the cover still saying "Copying". So while a
     copy is running the tab asks as well, and reads the player again when
     it ends. */
  const running = (j) => !!(j && (j.current || (j.queue && j.queue.length)));
  let asking = null;
  /* What each box last showed, kept here rather than in a data- attribute:
   * the page's own scripts can read the DOM, and these hold error text that
   * can name a folder on this computer. */
  const SIGS = new WeakMap();
  /* Helper and copy errors can name a folder on this computer ("device not
   * mounted at /Volumes/..."), and the page's own scripts can read the page.
   * Text that looks like it holds a path stays in the popup, which they
   * cannot read; the page says where to look instead.
   *
   * A web address, or one of Audiobookshelf's own /api/ paths, is not a
   * folder, and testing for any slash hid the errors worth reading: a wrong
   * API key, a server that does not answer. Those are set aside before the
   * test, so any slash left over - file://, a path, a ".." - still hides it.
   *
   * But a path can be joined onto an address too ("upload to
   * http://h/abs/Volumes/PLAYER"), and no pattern can tell a server's own
   * path from a folder's. So an address is set aside only when it says
   * nothing this page does not: no path at all, or this page's own server
   * under a path this page is itself at, with an /api/ path after it at
   * most. Any other address stays in, and its slashes hide the text.
   *
   * "An /api/ path" means one of the routes the helper and this extension
   * call, not /api followed by anything: /api/home/me/Music is not one of
   * Audiobookshelf's routes, and was set aside whole. A path percent-encoded
   * into a query (?dir=%2Fhome) counts as a path too. */
  // Up to its query, or a ":" or "," after the host: a query, a backslash or
  // what follows such a mark could carry a path of its own.
  const WEB_ADDRESS = /\bhttps?:\/\/[a-z0-9.-]+(?::\d+)?(?:\/[^\s"'<>\\?#:,]*)?/gi;
  const ID = String.raw`[\w-]+`;
  const ROUTE = String.raw`\/api\/(?:me|tasks|upload|libraries(?:\/${ID}(?:\/items)?)?` +
    String.raw`|(?:authors|collections|playlists)\/${ID}` +
    String.raw`|items\/${ID}(?:\/(?:download|cover|file\/\d+\/download))?` +
    String.raw`|tools\/item\/${ID}\/embed-metadata)`;
  const API_PATH = new RegExp(String.raw`(^|[\s"'(])${ROUTE}(?=$|[\s"'),.:;])`, "g");
  const API_TAIL = new RegExp(`${ROUTE}$`);
  const pageOwn = (addr) => {
    let u;
    try { u = new URL(addr); } catch { return false; }
    // As written, not as URL resolves it: "/abs/Volumes/.." is /abs to URL,
    // and would be set aside with "Volumes" in it.
    const path = addr.replace(/^[a-z]+:\/\/[^/]*/i, "").replace(/\/+$/, "");
    if (!path) return true;
    if (u.origin !== location.origin) return false;
    const base = path.replace(API_TAIL, "");
    return !base || location.pathname === base || location.pathname.startsWith(base + "/");
  };
  const onPage = (text) => {
    const t = String(text || "");
    const rest = t.replace(WEB_ADDRESS, (a) => pageOwn(a) ? "" : a).replace(API_PATH, "$1");
    return /[\\/]|%2f|%5c/i.test(rest) ? "open the extension to see why" : t;
  };

  function setJob(job) {
    const was = running(JOB);
    JOB = job;
    settleEnds();
    scheduleRender();
    if (was && !running(job)) loadStatus();
    if (running(job) && !asking) {
      asking = setInterval(() => {
        send({ type: "jobState" }).then((j) => { if (j) setJob(j); }).catch(() => {});
      }, 1500);
    } else if (!running(job) && asking) {
      clearInterval(asking);
      asking = null;
    }
  }
  let PLAYER = "the player";
  const ITEM_ID = "absh-item";
  /* Normalised title -> item id. See idForCard for why not by index. */
  let TITLES = null;
  let STATUS = null;          // last known device status
  let refreshTimer = null;

  /* Audiobookshelf v3 replaced the Vue client with a React one, and nothing
     on the page kept its name. Each place this file attaches is looked up
     here, v2's way first, so both clients work from the one script. */
  const CARDS = '[id^="book-card-"], [id^="item-card-"], [cy-id="MediaCard"]';
  /* The bar above a shelf: v2's #toolbar holds its controls directly; v3's
     wraps them in one row, with the page's own controls last. */
  function toolbarRow() {
    const v2 = document.getElementById("toolbar");
    if (v2) return v2;
    const v3 = document.querySelector('[cy-id="library-toolbar"]');
    return v3 && (v3.firstElementChild || v3);
  }
  /* Put one of ours in a row, or put it back. v2: before the helper's own
     button if that is there, so the button stays last; otherwise at the end.
     v3: just after the toolbar's spacer, which keeps ours at the right end
     with the page's own controls after them. React inserts its own children
     relative to theirs when the page changes, which can leave ours on the
     wrong side, so in v3 this is checked on every render, not only once. */
  function seat(row, el) {
    const v3 = row.closest('[cy-id="library-toolbar"]');
    if (!v3) {
      if (el.parentElement === row) return;
      const mine = row.querySelector(":scope > #" + BTN_ID);
      if (mine && mine !== el) row.insertBefore(el, mine); else row.appendChild(el);
      return;
    }
    const grow = [...row.children].find((c) => c.classList.contains("grow"));
    const group = el.id === BTN_ID && row.querySelector(":scope > #" + GROUP_BOX);
    const after = group || grow;
    if (after) {
      if (el.parentElement !== row || el.previousElementSibling !== after) after.after(el);
    } else if (el.parentElement !== row) {
      row.appendChild(el);
    }
  }


  /* ------------------------------------------------------------ plumbing */
  /* Trusted clicks: every button here lives in the page's own DOM, where the
     page's scripts can find it and call .click(). The browser marks only a
     person's click - or keypress on a focused button - as trusted, so each
     handler that copies, uploads, deletes or saves a choice ignores any
     other. Otherwise the page could delete a book from the player, or set
     "always embed tags", with no one at the keyboard. */
  function send(msg) {
    return browser.runtime.sendMessage(msg).then((r) => {
      if (!r || !r.ok) {
        const e = new Error((r && r.error) || "no response");
        // Set only by Chrome's folder backend; says what would fix it.
        e.code = r && r.code;
        throw e;
      }
      return r.data;
    });
  }

  window.addEventListener("message", (ev) => {
    if (ev.source !== window || ev.origin !== window.location.origin) return;
    const d = ev.data;
    if (!d || d.source !== TAG || !Array.isArray(d.items)) return;
    for (const it of d.items) KNOWN.set(it.id, it);
    TITLES = null;                       // rebuilt lazily on the next render
    scheduleRender();
  });

  function scheduleRender() {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(render, 120);
  }

  /* ----------------------------------------------------------- device state */
  /* The status is where the card-to-book mapping comes from, so a failed call
     is not a cosmetic problem: it means no badges at all. Retry soon rather
     than waiting out the whole refresh interval - a transient failure used to
     leave the page bare for a full minute. */
  let statusRetry = 0;
  /* Chrome, writing to a chosen folder instead of through the helper. No
   * event says a player came or went, so the page looks again whenever the
   * user returns to it. Never true on Firefox. */
  let folderMode = false;
  /* The library the shelf was last asked for, so a move to another one asks
     again. undefined until the first ask. */
  let STATUS_LIB;
  async function loadStatus() {
    const lib = pageLibrary();
    if (lib !== STATUS_LIB) {
      // Another library's shelf would badge these covers wrongly; none until
      // this one's arrives.
      STATUS = null;
      statusRetry = 0;
    }
    STATUS_LIB = lib;
    try {
      const st = await send({ type: "status", readTags: true, ...(lib ? { libraryId: lib } : {}) });
      // The page moved to another library while this was asked: its own
      // answer is on the way, and this one is not for it.
      if (STATUS_LIB !== lib) return;
      STATUS = st;
      statusRetry = 0;
      folderMode = STATUS.backend === "folder";
      folderNotice(null);
    } catch (e) {
      if (STATUS_LIB !== lib) return;
      STATUS = { error: String(e.message || e), both: [], serverOnly: [], deviceOnly: [] };
      if (e.code && String(e.code).startsWith("folder-")) {
        folderMode = true;
        folderNotice(e);
      }
      // Keep trying rather than giving up after a few goes: the status is the
      // card-to-book mapping, so while it is failing the page has no badges at
      // all, and stopping left it dead. The long tail is only a backstop now -
      // the common cause of a failure here is an unplugged player, and that
      // comes back as an event the moment it is plugged in.
      const wait = [2000, 5000, 15000][statusRetry] || 120000;
      statusRetry += 1;
      clearTimeout(loadStatus.__t);
      loadStatus.__t = setTimeout(loadStatus, wait);
    }
    TITLES = null;                       // status feeds the mapping as well
    render();
  }

  /* Which library the page shows. The helper reads the player against one
     library at a time, and left to itself picks the first: on any other, no
     book was ever "on the player" and a copy found "no matching books".
     The address says, in v3 everywhere and in v2 on a library's own pages;
     a v2 book's page leaves it out, and the book itself says, once the page
     has fetched it; then the app's own (see page-hook.js), and then the last
     one this tab was on. null when nothing says: the helper's choice. */
  let LAST_LIB = null;
  function pageLibrary() {
    const m = /\/library\/([^/?#]+)/.exec(location.pathname);
    if (m) return (LAST_LIB = decodeURIComponent(m[1]));
    const item = /\/item\/([^/?#]+)/.exec(location.pathname);
    const book = item && KNOWN.get(decodeURIComponent(item[1]));
    if (book && book.libraryId) return book.libraryId;
    return document.documentElement.getAttribute("data-absh-library") || LAST_LIB;
  }
  const withLibrary = (msg) => {
    const lib = pageLibrary();
    return lib ? { ...msg, libraryId: lib } : msg;
  };

  function onDevice(id) {
    if (!STATUS || !Array.isArray(STATUS.both)) return null;
    return STATUS.both.find((b) => b.itemId === id) || null;
  }

  /* --------------------------------------------------------------- cards */
  function normTitle(s) {
    return String(s || "").toLowerCase().replace(/\s+/g, " ").trim();
  }

  /* Ambiguous titles map to null rather than to one of the candidates: a badge
     on the wrong book is worse than no badge, and this is the same rule the
     rest of the file follows when the mapping is unavailable.
   *
   * Built from the helper's status as well as the page hook. The hook only
   * sees /personalized if it is injected before the app requests it, and it
   * loses that race often enough to matter - the badges then never appear
   * until a reload, which is what the real-server suite kept catching. The
   * helper already fetched the same library through the API, so the mapping
   * does not need to depend on winning a race against the page. */
  function titleIndex() {
    const byTitle = new Map();
    const add = (id, title) => {
      const k = normTitle(title);
      if (!k || !id) return;
      if (byTitle.has(k) && byTitle.get(k) !== id) byTitle.set(k, null);
      else if (!byTitle.has(k)) byTitle.set(k, id);
    };
    for (const [id, it] of KNOWN) add(id, it.title);
    if (STATUS && !STATUS.error) {
      for (const i of STATUS.serverOnly || []) add(i.id, i.title);
      for (const b of STATUS.both || []) add(b.item && b.item.id, b.item && b.item.title);
    }
    return byTitle;
  }

  /* Audiobookshelf renders the title as alt="<title>, Cover" on the cover
     image, and again in the placeholder shown before the cover loads. */
  function cardTitle(el) {
    const img = el.querySelector("img[alt]");
    if (img) return (img.getAttribute("alt") || "").replace(/,\s*cover\s*$/i, "");
    const p = el.querySelector('[cy-id="placeholderTitleText"]');
    return p ? p.textContent : "";
  }

  function idForCard(el) {
    // What page-hook.js read from the cover's own component: exact, even for
    // two versions of one book.
    const stamped = el.getAttribute("data-absh-id");
    if (stamped) return stamped;
    // An id the page put in the DOM itself, if a future version does.
    const explicit = el.getAttribute("data-libraryitemid") || el.getAttribute("data-id");
    if (explicit && KNOWN.has(explicit)) return explicit;

    // Not by card index. Card ids are NOT unique - every shelf numbers its own
    // cards from zero, so a real library page carries several #book-card-0 -
    // and the index is per shelf, not into any one listing response. Indexing
    // a flat list was wrong on every page with more than one shelf, which is
    // the default page.
    if (!TITLES) TITLES = titleIndex();
    return TITLES.get(normTitle(cardTitle(el))) || null;
  }

  function button(label, title, cls, onClick) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "absh-mini " + (cls || "");
    b.textContent = label;
    b.title = title;
    b.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();   // do not open the book
      if (!e.isTrusted) return;   // a person's click only; see "Trusted clicks"
      onClick(b);
    });
    return b;
  }

  /* Where a book stands: on the player, in the copy queue, or neither. */
  function standing(id) {
    for (const j of [JOB.current, ...(JOB.queue || [])]) {
      const it = j && j.op === "pull" && j.items.find((i) => i.ref === id);
      if (it && (it.state === "waiting" || it.state === "copying")) return { it, job: j };
    }
    const last = JOB.last && JOB.last.op === "pull" && JOB.last.items.find((i) => i.ref === id);
    if (last && last.state === "failed") return { it: last, job: JOB.last };
    return null;
  }

  function serverItem(id) {
    const i = STATUS && (STATUS.serverOnly || []).find((x) => x.id === id);
    const b = !i && onDevice(id);
    if (b) return { id, title: b.title, ...(b.item || {}) };
    return i || (KNOWN.get(id) ? { id, ...KNOWN.get(id) } : { id });
  }

  function copy(id, force = false) {
    const i = serverItem(id);
    return queuePull([{ key: id, ref: id, title: i.title || "", bytes: i.size || 0 }], force);
  }

  /* Queue a copy, first asking about tags when the setting says to ask.
     Let go of the question and nothing is queued. */
  async function queuePull(items, force = false) {
    try {
      const writeTags = await askTags();
      if (writeTags === null) return;
      setJob(await send(withLibrary({ type: "jobAdd", op: "pull", player: PLAYER, items, writeTags,
                                      ...(force ? { force: true } : {}) })));
    } catch (e) {
      note(onPage(e.message || e), true);
    }
  }

  const ASK_ID = "absh-ask";

  /* true or false to write Audiobookshelf's tags into the copies, or null if
     the question was let go. Asked in a box beside the note, not a dialog. */
  async function askTags() {
    const t = (await send({ type: "tagsAsk" })) || {};
    if (!t.ask) return t.write;
    const old = document.getElementById(ASK_ID);
    if (old) old.__done(null);
    return new Promise((resolve) => {
      const box = document.createElement("div");
      box.id = ASK_ID;
      box.setAttribute("role", "dialog");
      box.setAttribute("aria-label", "Embed tags");
      const p = document.createElement("p");
      p.textContent = `Have Audiobookshelf embed each book's details (title, author, ` +
        `series, narrator, cover) into its files before copying to ${PLAYER}? This is its ` +
        `Embed Metadata tool: it changes the files in your library, and only works if your API key belongs to an admin.`;
      const keep = document.createElement("label");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      keep.append(cb, " Don't ask again");
      // Ticked by the person, not merely ticked: the page's script can set
      // .checked without any event at all.
      let kept = false;
      cb.addEventListener("change", (e) => { if (e.isTrusted) kept = cb.checked; });
      const done = (v) => {
        box.remove();
        document.removeEventListener("keydown", onKey, true);
        if (v !== null && kept && cb.checked) {
          send({ type: "tagsRemember", value: v ? "always" : "never" }).catch(() => {});
        }
        resolve(v);
      };
      const onKey = (e) => { if (e.key === "Escape") { e.stopPropagation(); done(null); } };
      box.__done = done;
      const yes = bigButton("Embed tags", "", () => done(true));
      const no = bigButton("Copy as is", "absh-ghost", () => done(false));
      const row = document.createElement("div");
      row.className = "absh-ask-row";
      row.append(yes, no, keep);
      box.append(p, row);
      document.body.appendChild(box);
      document.addEventListener("keydown", onKey, true);
      yes.focus({ preventScroll: true });
    });
  }

  /* The strip along the bottom of a cover. A state when there is nothing to
     do; the button itself when there is. */
  function decorate(card) {
    const id = idForCard(card);
    let strip = card.querySelector("." + BADGE);
    // No book, or no word from the player: nothing true to say, so say nothing
    // on the cover. The toolbar button carries why.
    if (!id || !STATUS || STATUS.error) {
      if (strip) strip.remove();
      return;
    }
    const here = onDevice(id);
    const st = standing(id);
    // A book the server changed since it was copied: an update, which
    // writes only what differs.
    const kind = st && st.it.state === "copying" ? "run"
      : st && st.it.state === "waiting" ? "wait"
      : here ? (here.stale ? "update" : "on") : st ? "failed" : "copy";
    if (strip && strip.dataset.abshId === id && strip.dataset.kind === kind && kind !== "run") return;

    // On the cover itself, not the card: the card also holds the title and
    // author under the cover, and a strip at its foot sat on top of them.
    const cover = card.querySelector('[id^="cover-area-"]')
      || card.querySelector(":scope > .box-shadow-book") || card;
    if (getComputedStyle(cover).position === "static") cover.style.position = "relative";
    const make = kind === "copy" || kind === "failed" || kind === "update" ? "button" : "div";
    if (!strip || strip.tagName.toLowerCase() !== make || strip.parentElement !== cover) {
      if (strip) strip.remove();
      strip = document.createElement(make);
      cover.appendChild(strip);
    }
    // Clear of the cover's own ⋮ menu and listening bar in its bottom corner,
    // which are sized in the cover's em and so grow with the shelf's zoom.
    if (cover !== card) {
      const em = parseFloat(getComputedStyle(cover).fontSize) || 16;
      strip.style.bottom = `${Math.round(2.1 * em)}px`;
    }
    strip.className = `${BADGE} absh-${kind}`;
    strip.dataset.abshId = id;
    strip.dataset.kind = kind;
    strip.textContent = "";
    strip.onclick = null;
    if (kind === "on") {
      strip.textContent = `✓ On ${PLAYER}`;
      strip.title = `On ${PLAYER}`;
    } else if (kind === "run") {
      const t = document.createElement("span");
      t.textContent = "Copying…";
      const bar = document.createElement("span");
      const files = st.it.total > 1;
      bar.className = "absh-bar" + (files ? "" : " absh-indeterminate");
      const i = document.createElement("i");
      if (files) i.style.width = `${Math.round(100 * st.it.done / st.it.total)}%`;
      bar.appendChild(i);
      strip.append(t, bar);
      strip.title = `Copying to ${PLAYER}`;
    } else if (kind === "wait") {
      strip.textContent = "Waiting to copy";
      strip.title = `Queued to copy to ${PLAYER}`;
    } else {
      strip.type = "button";
      strip.textContent = kind === "failed" ? "Copy failed · Try again"
        : kind === "update" ? "Update on player" : "Copy to player";
      strip.title = kind === "failed" && st.it.error ? onPage(st.it.error)
        : kind === "update" ? `Changed in Audiobookshelf since it was copied. Update it on ${PLAYER}`
        : `Copy to ${PLAYER}`;
      // Assigned, not added: the app hands this cover to another book as the
      // shelf scrolls, and the strip is kept. A listener added for each book
      // would stay, so one click would copy every book the cover has shown.
      strip.onclick = (e) => {
        e.preventDefault();
        e.stopPropagation();          // the cover would open the book
        if (!e.isTrusted) return;     // a person's click only; see "Trusted clicks"
        copy(id);
      };
    }
  }

  /* Remove and Upload go through the copy queue, as the popup's do: in turn
     behind a running copy rather than beside it (in Chrome's folder mode two
     at once would both rewrite the player's index), paused with it when the
     player goes, and told to the popup, the toolbar icon and the
     notifications. The button says it is working until its job is done, and
     a failure is said here, as before. */
  async function act(btn, op, entry, verb) {
    if (btn.disabled) return;
    const was = btn.textContent;
    btn.textContent = "···";
    btn.disabled = true;
    btn.title = verb + "…";
    try {
      const item = { key: entry.name, ref: entry.name, title: entry.title || entry.name,
                     bytes: Number(entry.bytes) || 0 };
      const ask = { type: "jobAdd", op, player: PLAYER, items: [item] };
      const snap = await send(op === "push" ? withLibrary(ask) : ask);
      const ended = jobEnd(snap && snap.added);
      setJob(snap);
      const job = await ended;
      const failed = job && job.items.find((i) => i.state === "failed");
      const why = job && (job.error || (failed && (failed.error || `${item.title}: failed`)));
      if (why) note(onPage(why), true);
      await loadStatus();
      // Still here when nothing changed, as after an error: the panel and the
      // book's box are rebuilt only when what they say changes.
      if (btn.isConnected) {
        btn.textContent = was;
        btn.disabled = false;
      }
    } catch (e) {
      note(onPage(e.message || e), true);
      btn.textContent = was;
      btn.disabled = false;
    }
  }

  /* Waiting for one job to leave the queue: its end, or null when the page
     cannot tell how it went - it paused, or ended unseen behind another. */
  const ENDS = new Map();                // job id -> resolve
  function jobEnd(id) {
    if (id == null) return Promise.resolve(null);
    return new Promise((resolve) => ENDS.set(id, resolve));
  }
  function settleEnds() {
    for (const [id, resolve] of ENDS) {
      if ([JOB.current, ...(JOB.queue || [])].some((j) => j && j.id === id)) continue;
      ENDS.delete(id);
      resolve(JOB.last && JOB.last.id === id ? JOB.last : null);
    }
  }

  /* ------------------------------------------------------- a book's page */
  /* "Copy to <player>" beside Play, and what the player has under it. Found
     by its shape, not its label: Audiobookshelf is translated, and "Play"
     is not always "Play". */
  function itemPage() {
    const m = /\/item\/([^/?#]+)/.exec(location.pathname);
    const box = document.getElementById(ITEM_ID);
    if (!m) {
      if (box) box.remove();
      return;
    }
    const id = decodeURIComponent(m[1]);
    // The app keeps a second, hidden Play in its select-many bar; the one
    // that matters is on the page and drawn.
    // abs-btn in v2, btn in v3.
    const play = [...document.querySelectorAll("button.abs-btn.bg-success, button.btn.bg-success")]
      .find((b) => b.getClientRects().length && !b.closest(".modal, .h-16"));
    const row = play && play.parentElement;
    if (!row) return;                       // not rendered yet; the next change brings it
    let el = box;
    if (!el || el.dataset.abshId !== id || el.previousElementSibling !== row) {
      if (el) el.remove();
      el = document.createElement("div");
      el.id = ITEM_ID;
      el.dataset.abshId = id;
      el.addEventListener("keydown", (e) => { if (e.key === "Escape" && CONFIRM) unconfirm(); });
      row.after(el);
    }
    const down = !STATUS || STATUS.error;
    const here = down ? null : onDevice(id);
    const st = down ? null : standing(id);
    const asking = !!(here && CONFIRM && CONFIRM.id === id);
    // The app changes the page all the time; rebuild only when what this box
    // says has changed, or a click lands on a button that is being replaced.
    // !!down too: with no shelf yet and with a shelf that lacks the book,
    // every other field can read the same, and the box stayed blank.
    const sig = JSON.stringify([id, PLAYER, !!down, down && STATUS && onPage(STATUS.error), here && here.name,
      here && here.stale,
      st && st.it.state, st && onPage(st.it.error), asking, STATUS && STATUS.free && STATUS.free.free]);
    if (SIGS.get(el) === sig) return;
    SIGS.set(el, sig);
    el.textContent = "";
    if (down) {
      el.append(line(STATUS && STATUS.error ? `Audiobookshelf Helper: ${onPage(STATUS.error)}` : "", true));
      return;
    }
    const actions = document.createElement("div");
    actions.className = "absh-item-actions";
    if (asking) {
      // Deleting from the player takes a second click, in place: no dialog,
      // and it lapses by itself. The library keeps the book either way.
      const keep = bigButton("Keep", "absh-ghost", () => unconfirm());
      actions.append(
        bigButton(`Yes, remove`, "absh-danger", (b) => {
          unconfirm(false);
          act(b, "remove", here, "removing");
        }),
        keep);
      el.append(actions, line(`Remove from ${PLAYER}? The library keeps it.`));
      keep.focus({ preventScroll: true });
    } else if (st && st.it.state !== "failed") {
      el.append(line(st.it.state === "copying" ? `Copying to ${PLAYER}…` : `Waiting to copy to ${PLAYER}`));
    } else if (here) {
      // Changed on the server: Update. Otherwise Force copy, for when the
      // copy is not trusted - checked file by file, only what differs written.
      actions.append(here.stale ? bigButton(`Update on ${PLAYER}`, "", () => copy(id))
        : bigButton("Force copy", "absh-ghost", () => copy(id, true)));
      actions.append(bigButton(`Remove from ${PLAYER}`, "absh-ghost absh-remove", () => {
        CONFIRM = { id, timer: setTimeout(() => unconfirm(), CONFIRM_SECONDS * 1000) };
        itemPage();
      }));
      el.append(actions, line(here.stale
        ? `On ${PLAYER} · changed in Audiobookshelf since it was copied` : `✓ On ${PLAYER}`));
    } else {
      actions.append(bigButton(`Copy to ${PLAYER}`, "", () => copy(id)));
      const free = STATUS.free && STATUS.free.free;
      el.append(actions, line(st ? `Copy failed: ${onPage(st.it.error) || "try again"}`
        : `Not on ${PLAYER} yet${free ? ` · ${sizeOf(free)} free` : ""}`, !!st));
    }
  }

  /* Remove, clicked once: which book, until when. */
  let CONFIRM = null;
  const CONFIRM_SECONDS = 6;
  function unconfirm(redraw = true) {
    if (CONFIRM) clearTimeout(CONFIRM.timer);
    CONFIRM = null;
    if (redraw) itemPage();
  }

  function line(text, bad) {
    const d = document.createElement("div");
    d.className = "absh-item-line" + (bad ? " absh-bad-line" : "");
    d.textContent = text;
    return d;
  }

  function bigButton(label, cls, onClick) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "absh-btn absh-big " + cls;
    b.textContent = label;
    b.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (!e.isTrusted) return;   // a person's click only; see "Trusted clicks"
      onClick(b);
    });
    return b;
  }

  /* ------------------------------------- a series, author or collection */
  /* One button for everything the page lists, in the page's own button row:
     "Copy series to <player> · 4 books, 2.1GB". Which books comes from the
     server, asked as the page asks, so it is exactly what is on screen and
     not only the covers drawn so far. More than CONFIRM_MANY asks again in
     place first. */
  const GROUP_BOX = "absh-group";
  const CONFIRM_MANY = 10;
  const GROUP_PAGES = [
    { re: /\/library\/([^/]+)\/series\/([^/?#]+)/, kind: "series", noun: "series" },
    // /author/{id} in v2, /library/{lib}/authors/{id} in v3.
    { re: /\/authors?\/([^/?#]+)/, kind: "authors", noun: "author's books" },
    { re: /\/collection\/([^/?#]+)/, kind: "collection", noun: "collection" },
    { re: /\/playlist\/([^/?#]+)/, kind: "playlist", noun: "playlist" },
  ];
  /* The page's books: {key, ids} once the server answers, or {key, error}. */
  let GROUP = null;
  let GCONFIRM = null;

  function groupHere() {
    for (const g of GROUP_PAGES) {
      const m = g.re.exec(location.pathname);
      if (!m) continue;
      const lib = m.length > 2 ? decodeURIComponent(m[1]) : null;
      const id = decodeURIComponent(m[m.length - 1]);
      return { ...g, id, lib, key: `${g.kind}:${id}` };
    }
    return null;
  }

  /* Where the page keeps its own buttons: a series page has the shelf's
     toolbar, the others a row with the heading in it. */
  function groupRow(g) {
    if (g.kind === "series") return toolbarRow();
    const h = document.querySelector("#page-wrapper h1") || document.querySelector("h1");
    return h && h.parentElement;
  }

  function ungroupConfirm(redraw = true) {
    if (GCONFIRM) clearTimeout(GCONFIRM.timer);
    GCONFIRM = null;
    if (redraw) groupPage();
  }

  function copyMany(ids) {
    const items = ids.map((id) => {
      const i = serverItem(id);
      return { key: id, ref: id, title: i.title || "", bytes: i.size || 0 };
    });
    return queuePull(items);
  }

  /* v2 leaves the library out of a collection's, a playlist's and an
     author's address, and page-hook.js writes the app's own onto the page on
     its own schedule. A content script that got there first asked the
     helper's default library for the books, which on any other library are
     the wrong ones or none. So with nothing yet saying which library, wait a
     little for page-hook.js; past that, ask without one and let the helper
     choose, and ask again if a library turns up. The stamp arriving is a
     mutation the observer below already renders on. */
  const LIBRARY_WAIT_MS = 2000;
  let LIBRARY_WAIT = null;
  function awaitingLibrary(page) {
    if (!LIBRARY_WAIT || LIBRARY_WAIT.page !== page) {
      LIBRARY_WAIT = { page, until: Date.now() + LIBRARY_WAIT_MS };
      setTimeout(scheduleRender, LIBRARY_WAIT_MS + 20);
    }
    return Date.now() < LIBRARY_WAIT.until;
  }

  function groupPage() {
    const g = groupHere();
    let box = document.getElementById(GROUP_BOX);
    if (!g) {
      if (box) box.remove();
      GROUP = null;
      if (GCONFIRM) ungroupConfirm(false);
      return;
    }
    // The books are asked for one library, and asked again when the page
    // turns out to be on another: the answer for the first is not this one.
    const lib = g.lib || pageLibrary();
    const want = `${g.key}@${lib || ""}`;
    if (!GROUP || GROUP.key !== want) {
      if (GCONFIRM) ungroupConfirm(false);
      if (!lib && awaitingLibrary(g.key)) {
        GROUP = { key: null };
      } else {
        GROUP = { key: want };
        send({ type: "group", kind: g.kind, id: g.id, libraryId: lib || undefined })
          .then((ids) => { if (GROUP && GROUP.key === want) GROUP.ids = ids || []; })
          .catch((e) => { if (GROUP && GROUP.key === want) GROUP.error = String(e.message || e); })
          .finally(scheduleRender);
      }
    }
    const row = groupRow(g);
    if (!row) return;                       // not rendered yet
    if (!box || box.parentElement !== row) {
      if (box) box.remove();
      box = document.createElement("div");
      box.id = GROUP_BOX;
      box.addEventListener("keydown", (e) => { if (e.key === "Escape" && GCONFIRM) ungroupConfirm(); });
    }
    // Before the helper's own toolbar button, so the page's actions stay
    // together and the player's standing stays at the end.
    seat(row, box);

    const ids = GROUP.ids;
    const down = !STATUS || STATUS.error;
    const on = [], active = [], left = [];
    for (const id of ids || []) {
      if (!down && onDevice(id)) { on.push(id); continue; }
      const st = standing(id);
      if (st && st.it.state !== "failed") active.push(id); else left.push(id);
    }
    const need = left.reduce((n, id) => n + (Number(serverItem(id).size) || 0), 0);
    const free = !down && STATUS.free && STATUS.free.free;
    const asking = !!(GCONFIRM && GCONFIRM.key === g.key);
    const sig = JSON.stringify([GROUP.key, PLAYER, ids && ids.length, onPage(GROUP.error), !!down,
      on.length, active.length, left.length, need, free, asking, JOB.paused]);
    if (SIGS.get(box) === sig) return;
    SIGS.set(box, sig);
    box.textContent = "";

    // Nothing to offer yet, or nothing on the page to copy.
    if (!ids || !ids.length) {
      if (GROUP.error) box.append(line(`Audiobookshelf Helper: ${onPage(GROUP.error)}`, true));
      return;
    }
    // As lib.js's countOf, which this script does not load.
    const books = (n) => `${new Intl.NumberFormat().format(n)} ${new Intl.PluralRules("en").select(n) === "one" ? "book" : "books"}`;
    // A run under way, or paused for its player, says so first: unplugged
    // mid-run, the shelf is gone too, and "not connected" alone hid that the
    // run waits to carry on.
    if (active.length) {
      const b = bigButton(`Copying to ${PLAYER}…`, "absh-ghost", () => {});
      b.disabled = true;
      // A paused run waits for the player it was queued for, which need not
      // be the one this page shows now.
      const p = JOB.paused;
      const its = (p && p.player) || PLAYER;
      box.append(b, line(!p ? (down ? `${active.length} waiting` : `${on.length} of ${ids.length} on ${PLAYER}`)
        : p.why === "helper" ? `Paused · the helper stopped · ${active.length} waiting`
        : p.why === "folder" ? `Paused · waiting for ${its} · ${active.length} waiting`
        // Only the toolbar popup can say the folder is the player. The
        // folder's path stays out of the page, whose scripts can read it.
        : p.why === "not-a-player" ? `Paused · open the extension to say whether this folder is the player`
        : `Paused · plug ${its} back in · ${active.length} waiting`));
      return;
    }
    if (down) {
      box.append(bigButton(`Copy ${g.noun} to player`, "", () => {}), line("Player not connected", true));
      box.firstChild.disabled = true;
      return;
    }
    if (!left.length) {
      const done = line(`✓ All ${ids.length} on ${PLAYER}`);
      done.classList.add("absh-ok-line");
      box.append(done);
      return;
    }
    const size = need ? `, ${sizeOf(need)}` : "";
    if (free && need > free) {
      const b = bigButton(`Copy ${g.noun} to ${PLAYER}`, "", () => {});
      b.disabled = true;
      box.append(b, line(`Needs ${sizeOf(need)}; ${PLAYER} has ${sizeOf(free)} free`, true));
      return;
    }
    if (asking) {
      const no = bigButton("No", "absh-ghost", () => ungroupConfirm());
      box.append(
        bigButton(`Yes, copy ${books(left.length)}`, "", () => {
          ungroupConfirm(false);
          copyMany(left);
        }),
        no,
        line(`Copy ${books(left.length)}${size} to ${PLAYER}?`));
      no.focus({ preventScroll: true });
      return;
    }
    const count = on.length ? `${left.length} left` : books(left.length);
    box.append(bigButton(`Copy ${g.noun} to ${PLAYER} · ${count}${size}`, "", () => {
      if (left.length <= CONFIRM_MANY) return copyMany(left);
      GCONFIRM = { key: g.key, timer: setTimeout(() => ungroupConfirm(), CONFIRM_SECONDS * 1000) };
      groupPage();
    }));
    if (on.length) box.append(line(`${on.length} already on ${PLAYER}`));
  }

  /* ---------------------------------------------------- device-only panel */
  function renderPanel() {
    const only = (STATUS && STATUS.deviceOnly) || [];
    let panel = document.getElementById(PANEL_ID);
    if (!only.length) {
      if (panel) panel.remove();
      return;
    }
    if (!panel) {
      panel = document.createElement("div");
      panel.id = PANEL_ID;
      panel.addEventListener("keydown", (e) => { if (e.key === "Escape" && PCONFIRM) unpanelConfirm(); });
      document.body.appendChild(panel);
    }
    // A book that has gone from the player takes its question with it.
    if (PCONFIRM && !only.some((e) => e.name === PCONFIRM.name)) unpanelConfirm(false);
    // The page changes all the time; rebuild only when what the panel says
    // has, or the focus on Keep and a click on a button would be lost to it.
    const sig = JSON.stringify([PLAYER, PCONFIRM && PCONFIRM.name,
      only.map((e) => [e.name, e.title, e.author, e.bytes])]);
    if (SIGS.get(panel) === sig) return;
    SIGS.set(panel, sig);
    panel.innerHTML = "";

    const head = document.createElement("div");
    head.className = "absh-panel-head";
    head.textContent = `${only.length} on your device, not in this library`;
    const close = button("✕", "Hide", "absh-quiet-btn", () => panel.remove());
    head.appendChild(close);
    panel.appendChild(head);

    let focusKeep = null;                 // once in the page, or focus() does nothing
    let focusX = null;
    for (const e of only) {
      const row = document.createElement("div");
      row.className = "absh-panel-row";
      const meta = document.createElement("div");
      meta.className = "absh-panel-meta";
      const t = document.createElement("span");
      t.className = "absh-panel-title";
      t.textContent = e.title || e.name;
      const a = document.createElement("span");
      a.className = "absh-panel-sub";
      a.textContent = [e.author, sizeOf(e.bytes)].filter(Boolean).join(" · ");
      meta.append(t, a);
      if (PCONFIRM && PCONFIRM.name === e.name) {
        // The library does not have this book, so the player's copy may be
        // the only one: deleting it takes a second click, in place, as on a
        // book's page, and lapses by itself.
        a.textContent = `Delete from ${PLAYER}? The library doesn't have it.`;
        a.classList.add("absh-bad-line");
        // Both answers point at the question, so a screen reader that lands
        // on Keep reads what Keep is the answer to.
        a.id = "absh-panel-ask";
        const keep = button("Keep", "Keep it on the player", "absh-keep", () => unpanelConfirm());
        const yes = button("Yes, remove", "Delete it from the player", "absh-danger absh-sure", (b) => {
          unpanelConfirm(false);
          act(b, "remove", e, "removing");
        });
        keep.setAttribute("aria-describedby", a.id);
        yes.setAttribute("aria-describedby", a.id);
        row.append(meta, yes, keep);
        if (PCONFIRM.focus) {
          PCONFIRM.focus = false;
          focusKeep = keep;
        }
      } else {
        // "✕" alone names neither the book nor where it is deleted from.
        const del = button("✕", "Delete from the device", "absh-danger", () => {
          unpanelConfirm(false);
          PCONFIRM = { name: e.name, focus: true,
                       timer: setTimeout(() => unpanelConfirm(), CONFIRM_SECONDS * 1000) };
          renderPanel();
        });
        del.setAttribute("aria-label", `Delete ${e.title || e.name} from ${PLAYER}`);
        row.append(meta,
          button("Upload", "Add this book to Audiobookshelf", "absh-primary",
            (b) => act(b, "push", e, "uploading")),
          del);
        if (PFOCUS === e.name) focusX = del;
      }
      panel.appendChild(row);
    }
    PFOCUS = null;
    if (focusKeep) focusKeep.focus({ preventScroll: true });
    if (focusX) focusX.focus({ preventScroll: true });
  }

  /* The panel's ✕, clicked once: which book, until when. */
  let PCONFIRM = null;
  /* The book whose ✕ takes the focus at the next redraw. The redraw replaces
   * Keep, so focus on it, or anywhere in the panel, would otherwise fall to
   * the top of the page when the question goes - by Keep, Escape or the
   * timer alike. Focus elsewhere in the page is left where it is. */
  let PFOCUS = null;
  function unpanelConfirm(redraw = true) {
    if (PCONFIRM) {
      clearTimeout(PCONFIRM.timer);
      const panel = document.getElementById(PANEL_ID);
      if (redraw && panel && panel.contains(document.activeElement)) PFOCUS = PCONFIRM.name;
    }
    PCONFIRM = null;
    if (redraw) renderPanel();
  }

  /* As lib.js's formatBytes, which this script does not load: the number
   * in the reader's locale, the units powers of 1024. */
  function sizeOf(n) {
    n = Number(n) || 0;
    const u = ["B", "KB", "MB", "GB"];
    let i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    const digits = n < 10 && i > 0 ? 1 : 0;
    return new Intl.NumberFormat(undefined,
      { minimumFractionDigits: digits, maximumFractionDigits: digits }).format(n) + u[i];
  }

  /* Why the folder cannot be used, and the way to fix it, kept on screen
   * until it is fixed - a passing note would be gone before anyone acted on
   * it. Restoring access takes a click on one of the extension's own pages,
   * so the button opens Options rather than trying from here. */
  function folderNotice(err) {
    let el = document.getElementById(RESTORE_ID);
    if (!err) {
      if (el) el.remove();
      return;
    }
    if (!el) {
      el = document.createElement("div");
      el.id = RESTORE_ID;
      document.body.appendChild(el);
    }
    el.innerHTML = "";
    const text = document.createElement("span");
    text.textContent = `Audiobookshelf Helper: ${err.message}`;
    el.appendChild(text);
    if (err.code !== "folder-missing") {
      el.appendChild(button("Open Settings", "Open the extension's settings", "absh-primary", () => {
        browser.runtime.sendMessage({ type: "openFolderOptions" }).catch(() => {});
      }));
    }
  }

  function note(text, bad) {
    let el = document.getElementById("absh-note");
    if (!el) {
      el = document.createElement("div");
      el.id = "absh-note";
      document.body.appendChild(el);
    }
    el.textContent = text;
    el.className = bad ? "absh-bad" : "";
    clearTimeout(el.__t);
    el.__t = setTimeout(() => el.remove(), 6000);
  }

  /* -------------------------------------------------------------- toolbar */
  /* The button's words follow the player: with none answering, the covers say
     nothing, so this is where the reason is. */
  /* The one place on the page that says how the player stands: which, and
     how much of the library is on it, by the same count as the popup. */
  function toolbarState(b) {
    const down = STATUS && STATUS.error;
    const on = STATUS && !down ? (STATUS.both || []).length : 0;
    const all = STATUS && !down ? on + (STATUS.serverOnly || []).length : 0;
    const text = down ? "Player not connected"
      : !STATUS ? "Looking for the player…"
      : running(JOB) ? `${PLAYER} · copying…`
      : `${PLAYER} · ${on} of ${all} on it`;
    const label = b.querySelector(".absh-label");
    if (label && label.textContent !== text) label.textContent = text;
    b.title = down ? `Audiobookshelf Helper: ${onPage(STATUS.error)}`
      : "Audiobookshelf Helper - choose books to copy";
    b.classList.toggle("absh-down", !!down);
  }

  function toolbarButton() {
    const have = document.getElementById(BTN_ID);
    const bar = toolbarRow();
    if (have) {
      if (bar && have.parentElement === bar) seat(bar, have);
      toolbarState(have);
      return;
    }
    if (!bar) return;
    const b = document.createElement("button");
    b.id = BTN_ID;
    b.type = "button";
    b.className = "absh-btn";
    b.title = "Audiobookshelf Helper - pick books and sync to your player";
    b.innerHTML = '<span class="absh-ico">⤓</span><span class="absh-label"></span>';
    b.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (!e.isTrusted) return;   // a person's click only; see "Trusted clicks"
      browser.runtime.sendMessage({ type: "openPicker" }).catch(() => {});
    });
    seat(bar, b);
    toolbarState(b);
  }

  function render() {
    // Moved to another library without a page load: read the player for it.
    if (STATUS_LIB !== undefined && pageLibrary() !== STATUS_LIB) loadStatus();
    toolbarButton();
    itemPage();
    groupPage();
    for (const card of document.querySelectorAll(CARDS)) {
      try {
        decorate(card);
      } catch { /* one bad card must not stop the rest */ }
    }
    renderPanel();
  }

  /* Did this mutation come from us? Draining the queue after a render was the
     obvious way to stop the observer feeding itself, and it was wrong: it also
     threw away Audiobookshelf's own mutations that landed mid-render, so about
     half of all page loads never learned the cards had appeared and sat with
     no badges at all. Judge each record instead. */
  function ownMutation(rec) {
    const own = `.${BADGE}, #${PANEL_ID}, #${BTN_ID}, #absh-note, #${RESTORE_ID}, #${ITEM_ID}, #${GROUP_BOX}`;
    const el = rec.target && rec.target.nodeType === 1
      ? rec.target : rec.target && rec.target.parentElement;
    if (el && el.closest && el.closest(own)) return true;
    const touched = [...rec.addedNodes, ...rec.removedNodes];
    return touched.length > 0 && touched.every((n) =>
      n.nodeType === 1 && n.matches && n.matches(own));
  }

  /* The app re-renders the shelf constantly; watch rather than run once.
   *
   * render() mutates the DOM, so without draining the queue afterwards the
   * observer sees its own work and schedules another render - a loop that ran
   * every 120ms for as long as the page was open. It burned CPU and left the
   * badges permanently "not stable", which is how a click could never land. */
  const observer = new MutationObserver((records) => {
    if (records.some((r) => !ownMutation(r))) scheduleRender();
  });
  // data-absh-id too: page-hook.js writes it just after a cover appears; and
  // data-absh-library, the app's library, when the app moves to another.
  observer.observe(document.documentElement,
    { childList: true, subtree: true, attributes: true,
      attributeFilter: ["data-absh-id", "data-absh-library"] });

  // The helper says when a volume comes or goes, so plugging the player in
  // updates the page at once instead of on the next tick. Guarded because
  // losing the whole in-page UI to a failed listener registration would be the
  // same silent nothing-on-the-page this project has already chased twice; the
  // timer below still covers it.
  try {
    browser.runtime.onMessage.addListener((msg) => {
      if (msg && msg.type === "host-event" && msg.event === "devices-changed") {
        loadStatus();
      }
      // The copy queue moved on, or a copy finished and the player changed.
      if (msg && msg.type === "job" && msg.job) setJob(msg.job);
      // The shelf the background read for everyone is for one library; a
      // page on another keeps its own. That needs status.libraryId: a helper
      // older than that field sends none, and its shelf is taken whatever
      // library this page is on.
      if (msg && msg.type === "status" && msg.status &&
          !(STATUS_LIB && msg.status.libraryId && msg.status.libraryId !== STATUS_LIB)) {
        STATUS = msg.status;
        TITLES = null;
        scheduleRender();
      }
    });
  } catch (e) { /* no live extension context; the backstop still runs */ }

  // The folder backend's stand-in for the helper's device events: coming back
  // to this tab - from plugging the player in, or from allowing access in
  // Options - is when something is likeliest to have changed.
  let lastLook = 0;
  const lookAgain = () => {
    if (!folderMode || document.visibilityState !== "visible") return;
    if (Date.now() - lastLook < 1000) return;      // focus and visibility arrive together
    lastLook = Date.now();
    loadStatus();
  };
  document.addEventListener("visibilitychange", lookAgain);
  window.addEventListener("focus", lookAgain);

  // What to call the player, and where the copy queue stands. Neither may
  // throw: anything that does here takes the whole page UI with it.
  // Asked of the background, not read from storage: storage holds the API
  // key, and is closed to this script where the browser allows it.
  try {
    send({ type: "playerName" }).then((name) => {
      if (name) PLAYER = String(name);
      scheduleRender();
    }).catch(() => {});
  } catch { /* no background here; "the player" it is */ }
  send({ type: "jobState" }).then((job) => { if (job) setJob(job); }).catch(() => {});

  render();
  loadStatus();
  // A backstop, not the mechanism. Mounting and unmounting arrive as events;
  // this is here for what they cannot cover - books added on the server, and a
  // helper that went away and came back while nothing was watching.
  setInterval(loadStatus, 300000);
})();
