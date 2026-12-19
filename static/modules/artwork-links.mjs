/**
 * Use the identity delivered with this history row. Looking up today's row by
 * numeric id here could select a different library after a restore.
 * @typedef {{id: number, artwork_ref?: string, original?: {status?: string, reason?: string}}} Artwork
 */

const version = /^[0-9a-f]{32}\.[0-9a-f]{32}\.[0-9a-f]{64}$/;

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
export function unavailable(record) {
  if (!reference(record)) return "缺少作品版本，请刷新作品列表。";
  return record.original?.status === "verified" ? "" : record.original?.reason || "无法核实原图归属";
}

/** @param {Artwork} record @param {"image" | "thumbnail"} [size] */
export function image(record, size = "image") {
  if (unavailable(record)) return "";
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
  return { image_ids: records.map(row => row.id), artworks: Object.fromEntries(records.map(row => [row.id, required(row)])) };
}

/** @param {Artwork} record */
export function asInput(record) {
  const reason = unavailable(record);
  if (reason) throw new Error(reason);
  return { image_id: record.id, artwork: required(record) };
}
