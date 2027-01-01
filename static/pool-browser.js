/* Shared selection state for the existing pool browser. No generation draft writes. */
(() => {
  "use strict";
  let active = null, serial = 0;
  const copy = value => JSON.parse(JSON.stringify(value));
  // Chromium normally has six HTTP/1.1 connections to Studio. Keep a slot
  // for controls and never leave the old page's images in the browser queue.
  function createPreviewLoader(grid) {
    const visible = new Set(), nearby = new Set(), loading = new Set();
    let viewport, buffer;
    function cancel(image) {
      if (!loading.delete(image)) return;
      image.removeEventListener("load", finish);
      image.removeEventListener("error", finish);
      if (!image.complete) image.removeAttribute("src");
    }
    function stop() {
      viewport?.disconnect();
      buffer?.disconnect();
      viewport = buffer = null;
      visible.clear();
      nearby.clear();
      for (const image of loading) cancel(image);
    }
    function finish({ target: image }) {
      cancel(image);
      viewport?.unobserve(image);
      buffer?.unobserve(image);
      pump();
    }
    function pump() {
      for (const queue of [visible, nearby]) {
        for (const image of queue) {
          if (loading.size >= 5) return;
          visible.delete(image);
          nearby.delete(image);
          loading.add(image);
          image.addEventListener("load", finish);
          image.addEventListener("error", finish);
          image.src = image.dataset.preview;
        }
      }
    }
    function start() {
      stop();
      const images = grid.querySelectorAll("img[data-preview]");
      if (!images.length) return;
      function observe(queue, margin) {
        const observer = new IntersectionObserver(entries => {
          if (observer !== viewport && observer !== buffer) return;
          for (const { target: image, isIntersecting } of entries) {
            if (!isIntersecting) {
              queue.delete(image);
              if (queue === nearby) {
                visible.delete(image);
                cancel(image);
              }
            } else if (!image.hasAttribute("src")) queue.add(image);
          }
          pump();
        }, { root: grid, rootMargin: margin });
        for (const image of images) observer.observe(image);
        return observer;
      }
      viewport = observe(visible, "0px");
      buffer = observe(nearby, "240px 0px");
    }
    return { start, stop };
  }

  function createSession({ initialSelectedIds = [], alreadyBoundIds = [], selectionMode = "multiple", view = {} } = {}) {
    const alreadyBound = new Set(alreadyBoundIds);
    const single = selectionMode === "single";
    const initial = [...new Set(initialSelectedIds)].filter(id => !alreadyBound.has(id));
    const session = {
      id: ++serial, profile: "anima", section: "character", closed: false,
      selectionMode: single ? "single" : "multiple",
      view: copy(view), selection: { mode: "include", ids: single ? initial.slice(0, 1) : initial, excluded_ids: [] },
      alreadyBound, known: new Map(), selectedTotal: null, poolTotal: 0,
      collapsedFavorites: new Set(), collapsedCustom: new Set(), customInitialized: false,
      remember(items) { for (const item of items) if (item?.id) this.known.set(item.id, copy(item)); },
      toggle(id, checked) {
        if (this.closed || this.alreadyBound.has(id)) return;
        if (single && checked) { this.selection.ids = [id]; this.selectedTotal = null; return; }
        const ids = new Set(this.selection.ids); if (checked) ids.add(id); else ids.delete(id);
        if (ids.size > 4096) throw new Error("一次最多选择 4096 位人物，请缩小筛选范围");
        this.selection.ids = [...ids]; this.selectedTotal = null;
      },
      append(ids) {
        if (this.closed) return;
        const combined = [...new Set([...this.selection.ids, ...ids])].filter(id => !this.alreadyBound.has(id));
        if (single) { this.selection.ids = combined.slice(0, 1); this.selectedTotal = null; return; }
        if (combined.length > 4096) throw new Error("一次最多选择 4096 位人物，请缩小筛选范围");
        this.selection.ids = combined; this.selectedTotal = null;
      },
      clear() { if (!this.closed) { this.selection.ids = []; this.selectedTotal = null; } },
      result() { return this.selection.ids.map(id => copy(this.known.get(id) || { id, title: id })); },
    };
    return session;
  }
  const api = {
    createPreviewLoader,
    createSession,
    get active() { return active; },
    activate(session) { if (active && active !== session) throw new Error("人物选择器已打开"); active = session; },
    release(session) { session.closed = true; if (active === session) active = null; },
  };
  globalThis.PoolBrowser = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
