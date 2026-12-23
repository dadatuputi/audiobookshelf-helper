/* Runs in the PAGE's own world, not the content script's isolated one.
 *
 * The problem: to badge a book card we need its library item id, and the DOM
 * never carries it - cards render as #book-card-{index} and the id lives in
 * Vue component state. Reading Vue internals would break on any Audiobookshelf
 * release.
 *
 * The reliable source is the data Audiobookshelf itself just fetched. This
 * wraps fetch and XMLHttpRequest, watches for library-item responses, and
 * forwards the id/title/author triples to the content script by postMessage.
 * We read what the page already asked for and never issue a request of our own.
 */
(function () {
  "use strict";
  const TAG = "ABSH_ITEMS";

  function harvest(url, body) {
    let data;
    try {
      data = typeof body === "string" ? JSON.parse(body) : body;
    } catch {
      return;
    }
    if (!data || typeof data !== "object") return;

    // /api/libraries/{id}/items and friends return {results:[...]}; a single
    // item comes back bare. Both are useful.
    // The library page's main request is /personalized, which returns a bare
    // ARRAY of shelves - {id,label,type,entities,total} - not {results}. Only
    // matching {results} meant the one endpoint the library page actually
    // calls produced nothing, so no card ever learned its item id.
    const shelves = (arr) =>
      arr.flatMap((sh) => (sh && Array.isArray(sh.entities) ? sh.entities : []));
    const list = Array.isArray(data.results) ? data.results
      : Array.isArray(data.libraryItems) ? data.libraryItems
      : Array.isArray(data.entities) ? data.entities
      : Array.isArray(data) ? shelves(data)
      : (data.id && data.media) ? [data] : null;
    if (!list || !list.length) return;

    const items = [];
    for (const it of list) {
      if (!it || !it.id) continue;
      const meta = (it.media && it.media.metadata) || {};
      const authors = meta.authorName ||
        (Array.isArray(meta.authors) ? meta.authors.map(a => a && a.name).filter(Boolean).join(", ") : "");
      items.push({ id: it.id, title: meta.title || it.relPath || "", author: authors || "",
                   // Which library it is in: a v2 book's page has no library
                   // in its address, and the player is read per library.
                   ...(it.libraryId ? { libraryId: String(it.libraryId) } : {}) });
    }
    if (items.length) {
      window.postMessage({ source: TAG, url: String(url || ""), items }, window.location.origin);
    }
  }

  const origFetch = window.fetch;
  if (typeof origFetch === "function") {
    window.fetch = function (...args) {
      return origFetch.apply(this, args).then((res) => {
        try {
          const u = (res && res.url) || String(args[0] || "");
          if (/\/api\/(libraries|items)/.test(u)) {
            // Clone so the page still gets to read its own body.
            res.clone().text().then((t) => harvest(u, t)).catch(() => {});
          }
        } catch { /* never break the page */ }
        return res;
      });
    };
  }

  /* Which book each cover is, written where the content script can read it.
   *
   * Audiobookshelf keeps the book on the cover's component and puts nothing
   * in the DOM. Only this world can see the component, so it copies the id
   * onto the element as data-absh-id. Matching covers by title, the fallback,
   * cannot tell two versions of one book apart. Covers are reused as the
   * shelf scrolls, so the id is rewritten whenever it changes, and removed
   * when there is no book to read.
   *
   * Two clients: v2's Vue one (#book-card-N, the component on el.__vue__) and
   * v3's React one ([cy-id="MediaCard"], the book in a parent fiber's props,
   * a couple of levels above the card's own div). */
  const CARDS = '[id^="book-card-"], [id^="item-card-"], [cy-id="MediaCard"]';
  function fiberOf(el) {
    for (const k in el) if (k.startsWith("__reactFiber$")) return el[k];
    return null;
  }
  function itemOf(el) {
    const vm = el && el.__vue__;
    if (vm) {
      const it = vm.libraryItem || (vm.$props && vm.$props.libraryItem);
      return it && it.id ? it.id : null;
    }
    let f = el && fiberOf(el);
    for (let d = 0; f && d < 6; d++, f = f.return) {
      const it = f.memoizedProps && f.memoizedProps.libraryItem;
      if (it && it.id) return it.id;
    }
    return null;
  }
  /* The library the app is showing, written on the page for the content
   * script. v3 has it in every address; v2 leaves it out of a book's,
   * an author's, a collection's and a playlist's, and keeps it in its store. */
  function currentLibrary() {
    const nuxt = window.$nuxt;
    const st = nuxt && nuxt.$store && nuxt.$store.state;
    const id = st && st.libraries && st.libraries.currentLibraryId;
    return id ? String(id) : "";
  }
  function stamp() {
    const lib = currentLibrary();
    const root = document.documentElement;
    if (lib && root.getAttribute("data-absh-library") !== lib) root.setAttribute("data-absh-library", lib);
    for (const el of document.querySelectorAll(CARDS)) {
      const id = itemOf(el);
      if (id && el.getAttribute("data-absh-id") !== id) el.setAttribute("data-absh-id", id);
      else if (!id && el.hasAttribute("data-absh-id")) el.removeAttribute("data-absh-id");
    }
  }
  let queued = false;
  const later = () => {
    if (queued) return;
    queued = true;
    requestAnimationFrame(() => { queued = false; try { stamp(); } catch { /* never break the page */ } });
  };
  const start = () => {
    new MutationObserver(later).observe(document.documentElement,
      { childList: true, subtree: true, attributes: true, attributeFilter: ["id"] });
    // At once as well as on the next frame: the content script waits on the
    // library stamp, and a frame is not always soon on a busy machine.
    try { stamp(); } catch { /* never break the page */ }
    later();
  };
  if (document.documentElement) start();
  else document.addEventListener("DOMContentLoaded", start, { once: true });

  const open = XMLHttpRequest.prototype.open;
  const send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this.__abshUrl = url;
    return open.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.send = function (...args) {
    this.addEventListener("load", () => {
      try {
        if (/\/api\/(libraries|items)/.test(String(this.__abshUrl || ""))) {
          harvest(this.__abshUrl, this.responseText);
        }
      } catch { /* never break the page */ }
    });
    return send.apply(this, args);
  };
})();
