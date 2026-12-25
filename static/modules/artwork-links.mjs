/**
 * Use the identity delivered with this history row. Looking up today's row by
 * numeric id here could select a different library after a restore.
 * @typedef {{status: string, prefer_local?: boolean, retryable?: boolean, reason?: string, source_width?: number, source_height?: number}} Preview
 * @typedef {{id: number, legacy_access?: boolean, artwork_ref?: string, original?: {status?: string, code?: string, reason?: string}, preview?: Preview}} Artwork
 */

const version = /^[0-9a-f]{32}\.[0-9a-f]{32}\.[0-9a-f]{64}$/;
const collection = /^[0-9a-f]{32}\.[0-9a-f]{32}$/;

/** @param {Artwork} record */
function reference(record) {
  const ref = record?.artwork_ref;
  return Number.isSafeInteger(record?.id) && record.id > 0 && typeof ref === "string" && version.test(ref) ? ref : "";
}

/** @param {Artwork} record */
function required(record) {
  const ref = reference(record);
  if (!ref) throw new Error("缺少作品版本，请刷新作品列表后重新选择。");
  return ref;
}

/** @param {Artwork} record */
export function canResolveLegacy(record) {
  return Boolean(reference(record) && record.legacy_access === true
    && record.original?.status === "unverified" && record.original.code === "legacy");
}

/** @param {Artwork} record */
export function unavailable(record) {
  if (canResolveLegacy(record)) return "";
  if (!reference(record)) return "缺少作品版本，请刷新作品列表。";
  if (record.original?.status === "unverified" && record.original.code === "legacy") return "无法确认原图";
  return record.original?.status === "verified" ? "" : record.original?.reason || "无法核实原图归属";
}

/** @param {Artwork} record @param {"view"|"status"|"retry"} [action] */
export function previewUrl(record, action = "view") {
  const suffix = action === "view" ? "" : "/" + action;
  return "/api/images/" + record.id + "/preview" + suffix + "?artwork=" + required(record);
}

/** @param {Artwork} record */
export function isLocalPreview(record) {
  return Boolean(reference(record) && record.preview?.status === "ready"
    && (record.preview.prefer_local || unavailable(record)));
}

/** Disposable thumbnails are display-only. They never change original access. @param {Artwork} record */
export function hasLegacyThumbnail(record) {
  return Boolean(reference(record) && record.original?.status === "unverified"
    && record.original.code === "legacy" && record.preview?.status !== "ready");
}

/** @param {Artwork} record */
export function isLegacyPreview(record) {
  return hasLegacyThumbnail(record) && (!canResolveLegacy(record) || Boolean(record.preview?.prefer_local));
}

/** @param {Artwork} record */
export function retryLegacyOriginal(record) {
  if (!canResolveLegacy(record) || !record.preview?.prefer_local) return false;
  record.preview = { ...record.preview, prefer_local: false };
  return true;
}

/** Change only the displayed source, never original identity or permissions. @param {Artwork} record */
export function useLocalPreview(record) {
  if (canResolveLegacy(record) && hasLegacyThumbnail(record)) {
    if (record.preview?.prefer_local) return false;
    record.preview = { status: "missing", ...record.preview, prefer_local: true };
    return true;
  }
  if (!reference(record) || record.preview?.status !== "ready" || isLocalPreview(record)) return false;
  record.preview = { ...record.preview, prefer_local: true };
  return true;
}

/** @param {Artwork & {filename?: string}} record @param {string} [label] @param {boolean} [alt] */
export function imageLabel(record, label = "", alt = false) {
  const name = label || record?.filename;
  if (isLegacyPreview(record)) return name || "图片预览";
  if (isLocalPreview(record)) return "本地预览 · " + (name || "当前图片");
  return alt ? "生成结果全尺寸预览 · " + (name || "当前图片") : name || "全尺寸图片预览";
}

/** @param {Artwork} record @param {"image" | "thumbnail"} [size] */
export function image(record, size = "image") {
  if (size === "thumbnail" ? hasLegacyThumbnail(record) : isLegacyPreview(record)) return "/api/images/" + record.id + "/legacy-preview?artwork=" + required(record);
  if (isLocalPreview(record)) {
    if (size === "image") return previewUrl(record);
  } else if (unavailable(record)) return "";
  const suffix = size === "thumbnail" ? "/thumbnail" : "";
  return "/api/images/" + record.id + suffix + "?artwork=" + required(record);
}

/** @param {Artwork} record @param {"record"|"file"|"reveal"} action */
export function history(record, action) {
  const ref = required(record);
  if (action !== "record" && unavailable(record)) throw new Error(unavailable(record));
  const suffix = action === "reveal" ? "/reveal?" : "?mode=" + action + "&";
  return "/api/history/" + record.id + suffix + "artwork=" + ref;
}

/** @param {Artwork[]} records */
export function selection(records) {
  /** @type {Map<number, string>} */
  const refs = new Map();
  for (const row of records) {
    const ref = required(row);
    if (refs.has(row.id) && refs.get(row.id) !== ref) throw new Error("作品版本已变化，请重新选择。");
    refs.set(row.id, ref);
  }
  return { image_ids: [...refs.keys()], artworks: Object.fromEntries(refs) };
}

/** @param {unknown} incoming @param {string} [current] */
export function collectionVersion(incoming, current = "") {
  if (typeof incoming !== "string" || !collection.test(incoming)
      || (current && current.slice(0, 32) !== incoming.slice(0, 32))) {
    throw new Error("无法核对当前资料库，请刷新作品收藏后再操作。");
  }
  return incoming;
}

/** @param {string} id @param {"POST"|"DELETE"|"PATCH"} method @param {object} [data] */
export function collectionWrite(id, method, data) {
  const headers = { "X-Atelier-Collection": collectionVersion(id) };
  return data ? { method, headers: { ...headers, "Content-Type": "application/json" }, body: JSON.stringify(data) }
    : { method, headers };
}

/**
 * A query may contain a row restored under an old numeric id. Apply patches
 * only to records that still have the exact version returned by the server.
 * @param {{collection_id:string, artworks?:Record<string,string>, items?:{id:number,folder_ids:string[]}[]}} data
 * @param {string} current
 */
export function membershipUpdates(data, current) {
  const id = collectionVersion(data.collection_id, current);
  /** @type {Map<string, {ref: string, folders: string[]}>} */
  const patches = new Map();
  for (const item of data.items || []) {
    const ref = required({ id: item.id, artwork_ref: data.artworks?.[item.id] });
    if (!ref.startsWith(id.slice(0, 33))) throw new Error("收藏资料库已变化，请刷新作品列表。");
    patches.set(String(item.id), { ref, folders: item.folder_ids.map(String) });
  }
  return { id, patches };
}

/** @param {Artwork} record */
export function asInput(record) {
  const reason = unavailable(record);
  if (reason) throw new Error(reason);
  return { image_id: record.id, artwork: required(record) };
}
