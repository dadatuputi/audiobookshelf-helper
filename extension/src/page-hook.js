/* Runs in the PAGE's own world, not the content script's isolated one.
 *
 * To badge a book card we need its library item id, and the DOM never
 * carries it: Audiobookshelf keeps it on the card's component, which only
 * this world can see. So this copies it onto the card as data-absh-id, and
 * the library the app shows onto the page as data-absh-library, for the
 * content script to read. It reads what the app already holds and never
 * issues a request of its own.
 *
 * It used to wrap the page's fetch and XMLHttpRequest as well, to read the
 * items the app fetched and post them to the content script. Nothing needs
 * that now: the stamps below name every card in both clients, the helper's
 * answer has every title for the fallback, and the one thing only a response
 * held - which library a v2 book's page is in - the v2 app puts in its store
 * before it draws that page. The stamps are no harder for the page's own
 * scripts to forge than the message was; they are just less code.
 */
(function () {
  "use strict";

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
})();
