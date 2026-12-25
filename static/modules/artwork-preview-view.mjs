import { canResolveLegacy, isLegacyPreview, isLocalPreview, previewUrl, unavailable, useLocalPreview } from "./artwork-links.mjs";

/**
 * One lifetime per visible detail record. A delayed retry must never refresh
 * the next work, even when both rows happen to have the same numeric id.
 * @param {import("./artwork-links.mjs").Artwork} record
 * @param {{root: HTMLElement, request: (url:string, options: RequestInit) => Promise<import("./artwork-links.mjs").Preview>,
 *          current: () => boolean, redraw: () => void, writable: () => boolean}} options
 */
export function attachPreviewView(record, { root, request, current, redraw, writable }) {
  const message = root.querySelector("span"), action = root.querySelector("button");
  root.hidden = true;
  if (!record.preview || !action || !message || isLegacyPreview(record) || canResolveLegacy(record)) return;
  const ref = record.artwork_ref;
  let disposed = false, failed = false, requested = false, refreshing = false, attempts = 0, error = "";
  /** @type {ReturnType<typeof setTimeout> | undefined} */
  let timer;
  const valid = () => !disposed && record.artwork_ref === ref && current();

  function paint() {
    if (!valid() || !message || !action) return;
    clearTimeout(timer);
    const info = record.preview, local = isLocalPreview(record);
    if (!info) return;
    const active = !error && info.status === "pending" && attempts < 8;
    const background = active && !failed && !requested;
    root.hidden = background || (!error && !local && info.status === "ready");
    message.textContent = error || (local
      ? "正在显示本地预览。导出、定位和用作参考仍需核对原图。"
      : info.reason || "正在核对本地预览");
    action.hidden = !error && (local ? Boolean(unavailable(record))
      : active || (info.status === "missing" && (!info.retryable || !writable())));
    action.textContent = error ? "刷新状态" : local ? "重试原图" : info.retryable ? "补齐预览" : "刷新状态";
    action.disabled = refreshing;
    if (active && !refreshing) timer = setTimeout(() => { void refresh(false); }, Math.min(2500, 350 * (attempts + 1)));
  }

  /** @param {boolean} retry @param {boolean} [inspectFailure] */
  async function refresh(retry, inspectFailure = false) {
    if (!valid() || refreshing) return;
    refreshing = true;
    attempts++;
    paint();
    try {
      const result = await request(previewUrl(record, retry ? "retry" : "status"), retry
        ? { method: "POST", body: "{}" } : { cache: "no-store" });
      if (!valid()) return;
      record.preview = result;
      error = "";
      if (result.status === "ready" && failed) {
        useLocalPreview(record);
        // A valid file can still fail in the browser decoder. Do not turn
        // that failure into an endless loop of loading the same bytes.
        if (inspectFailure) error = "本地预览无法读取，请刷新状态后再试。";
        else redraw();
      }
    } catch (cause) {
      if (valid()) error = cause instanceof Error ? cause.message : "本地预览状态读取失败";
    } finally {
      refreshing = false;
      paint();
    }
  }

  function click() {
    if (!valid() || refreshing) return;
    requested = true;
    attempts = 0;
    if (!error && isLocalPreview(record) && record.preview && !unavailable(record)) {
      failed = false;
      record.preview = { ...record.preview, prefer_local: false };
      paint();
      redraw();
      return;
    }
    void refresh(Boolean(!error && record.preview?.retryable && writable()));
  }
  action.addEventListener("click", click);
  paint();
  return {
    displayFailed() {
      if (!valid()) return;
      failed = true;
      if (useLocalPreview(record)) {
        paint();
        redraw();
      } else if (isLocalPreview(record)) {
        error = "正在核对本地预览状态";
        void refresh(false, true);
      } else if (record.preview?.status === "pending") {
        void refresh(false);
      }
    },
    dispose() {
      disposed = true;
      clearTimeout(timer);
      action.removeEventListener("click", click);
    },
  };
}
