import {singleDraftValue} from "./single-drafts.mjs";

/**
 * Coordinates are always relative to the shared canvas. The original extent
 * is an editing hint only and must never be applied to generation settings.
 * @typedef {{width:number,height:number}} Extent
 * @typedef {{label:"text"|"character"|"object",bbox:number[],caption:string,text?:string}} Region
 * @typedef {{items:Region[],summary?:Record<string,unknown>}} Layout
 * @typedef {{caption:string,layout:Layout,frame?:Extent,pieces?:unknown[]}} Version
 * @typedef {{action:"clear"}|{action:"append"|"replace",value:Version}} Operation
 */

/** @param {Version} state */
function content(state) {
  return JSON.stringify([state.caption, state.layout], (_, value) =>
    value && typeof value === "object" && !Array.isArray(value)
      ? Object.fromEntries(Object.keys(value).sort().map(key => [key, value[key]])) : value);
}

/** @param {Version} value @returns {Version} */
function copy(value) {
  const {caption, layout, frame, pieces} = value;
  const hasRegions = layout.items.length > 0;
  return structuredClone({caption, layout: hasRegions ? layout : {items:[]},
    ...(hasRegions && frame ? {frame} : {}), ...(pieces?.length ? {pieces} : {})});
}

/** Plan a single edit of the description and all its regions.
 * @param {Version} current @param {Operation} operation
 */
export function planLayout(current, operation) {
  if (operation.action === "append") {
    const incoming = operation.value;
    const prefix = current.caption.trimEnd();
    const caption = (prefix ? prefix + "\n\n" : "") + incoming.caption.trim();
    if (Array.from(caption).length > 20000) throw new Error("追加后画面描述超过 20,000 个字符，请精简后再试。");
    if (current.layout.items.length + incoming.layout.items.length > 128) throw new Error("追加后区域超过 128 个，请减少区域后再试。");
    return copy({...current, caption,
      frame: current.frame ?? incoming.frame,
      layout: {...current.layout, items:[...current.layout.items, ...incoming.layout.items]}});
  }
  const next = copy(operation.action === "clear" ? {...current, layout:{items:[]}} : operation.value);
  return content(current) === content(next) ? null : next;
}

/** The editor can paste more JSON than the text service returns. Count the
 * UTF-8 bytes of the proposed draft including its undo, before changing the UI.
 * @param {import("./single-drafts.mjs").Entry} current @param {Version} next
 * @param {Version & {action:"replace"|"append"}} undo
 */
export function checkLayoutDraft(current, next, undo) {
  const draft = singleDraftValue(current);
  const single = /** @type {Record<string,unknown>} */ (draft.settings.single);
  single.positive_prompt = next.caption;
  draft.settings.moss_layout = next.layout;
  draft.layoutFrame = next.frame;
  draft.layoutUndo = undo;
  if (new TextEncoder().encode(JSON.stringify(draft)).length > 2 * 1024 * 1024) {
    throw new Error("包含撤销记录的草稿超过 2 MiB，请精简区域或描述后再试。");
  }
}

/** @param {Pick<Version,"layout"|"frame">} value @param {Extent} canvas */
export function aspectChanged(value, canvas) {
  return Boolean(value.layout.items.length && value.frame && canvas.width && canvas.height
    && value.frame.width * canvas.height !== value.frame.height * canvas.width);
}

/** Build an explicit allowlist. A reference is local to the canvas, even when present.
 * @param {Extent & {caption:string, service:string, model:string}} input
 */
export function textLayoutRequest({caption, width, height, service, model}) {
  if (!caption.trim()) throw new Error("请先填写重写输入。");
  if (!service || !model) throw new Error("请选择可用的文本服务和模型。");
  if (![width, height].every(size => Number.isInteger(size) && size >= 16 && size <= 4096 && size % 16 === 0)) {
    throw new Error("MOSS 画布宽高须为 16 到 4096 之间的 16 的倍数。");
  }
  return {kind:"rewrite", model_profile:"moss_image", output_format:"moss_layout_v1",
    source_text:caption, width, height, service_id:service, model_name:model};
}

/** @param {unknown} value @returns {value is Record<string,unknown>} */
function record(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** @param {unknown} value @returns {value is string} */
function description(value) {
  return typeof value === "string" && Boolean(value.trim()) && Array.from(value).length <= 20000;
}

/** @param {unknown} item @returns {item is Region} */
function completeRegion(item) {
  if (!record(item) || !description(item.caption)) return false;
  const {label, text, bbox} = item;
  if (label === "text" ? !description(text) : label !== "character" && label !== "object") return false;
  return Object.keys(item).length === (label === "text" ? 4 : 3) && Array.isArray(bbox) && bbox.length === 4
    && bbox.every(n => Number.isFinite(n) && n >= 0 && n <= 1)
    && bbox[0] < bbox[2] && bbox[1] < bbox[3];
}

/** The service and the editable preview must pass the same region checks.
 * @param {unknown} caption @param {unknown} layout
 * @returns {Pick<Version,"caption"|"layout">}
 */
function composition(caption, layout) {
  if (!description(caption)) throw new Error("请填写整体描述，最多 20,000 个字符。");
  if (!record(layout) || Object.keys(layout).length !== 1 || !Array.isArray(layout.items)
      || !layout.items.length || layout.items.length > 128) {
    throw new Error("区域 JSON 需要包含 1 到 128 个区域的 items 数组。");
  }
  const invalid = layout.items.findIndex(item => !completeRegion(item));
  if (invalid !== -1) throw new Error(`第 ${invalid + 1} 个区域的类型、文字或坐标无效。`);
  return {caption, layout:{items:structuredClone(layout.items)}};
}

/** Keep each box on one line. A literal newline cannot occur in a JSON string.
 * @param {Layout} layout
 */
export function formatLayoutPreview(layout) {
  return JSON.stringify(layout, null, 2).replace(/\[\n[\d\s,.eE+-]+\]/g,
    coordinates => coordinates.replace(/\s/g, "").replaceAll(",", ", "));
}

/** @param {string} caption @param {string} json */
export function readLayoutPreview(caption, json) {
  let layout;
  try { layout = JSON.parse(json); }
  catch { throw new Error("区域 JSON 格式有误，请检查括号、引号和逗号。"); }
  return composition(caption, layout);
}

/** Validate the response envelope before it can enter the editor.
 * @param {ReturnType<typeof textLayoutRequest>} target @param {string} id @param {unknown} job
 * @returns {Pick<Version,"caption"|"layout">}
 */
export function textLayoutCandidate(target, id, job) {
  const settings = record(job) && job.settings;
  if (!record(job) || !id || job.id !== id || job.status !== "completed" || !record(settings) ||
      !Object.entries(target).every(([key, value]) => settings[key] === value)) {
    throw new Error("任务与本次布局请求不匹配，请重新扩写。");
  }
  const result = job.result;
  if (!record(result) || result.method !== "text" || result.format !== target.output_format) {
    throw new Error("文字布局不完整或坐标无效，请重新扩写。");
  }
  return composition(result.caption, result.layout);
}
