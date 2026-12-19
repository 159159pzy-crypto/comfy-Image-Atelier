/**
 * Coordinates are always relative to the shared canvas. The original extent
 * is an editing hint only and must never be applied to generation settings.
 * @typedef {{width:number,height:number}} Extent
 * @typedef {{label:"text"|"character"|"object",bbox:number[],caption:string,text?:string}} Region
 * @typedef {{items:Region[],summary?:Record<string,unknown>}} Layout
 * @typedef {{caption:string,layout:Layout,frame?:Extent,pieces?:unknown[]}} Version
 * @typedef {{action:"clear"}|{action:"swap"}|{action:"replace",value:Version}} Operation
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

/** Compute first. The caller must confirm replacing an existing comparison
 * before committing either half of the result.
 * @param {Version} current @param {Version|null} previous @param {Operation} operation
 */
export function planLayout(current, previous, operation) {
  if (operation.action === "swap") {
    if (!previous) return null;
    return {current: copy(previous), previous: copy(current), replacePrevious: false};
  }
  if (operation.action === "clear" && !current.layout.items.length) return null;
  const next = copy(operation.action === "clear" ? {...current, layout:{items:[]}} : operation.value);
  if (content(current) === content(next)) return null;
  return {current: next, previous: copy(current), replacePrevious: Boolean(previous)};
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
  if (!caption.trim()) throw new Error("请先填写画面描述。");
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
  if (!record(result) || result.method !== "text" || result.format !== target.output_format ||
      !description(result.caption) || !record(result.layout) || !Array.isArray(result.layout.items) ||
      !result.layout.items.length || result.layout.items.length > 128 || !result.layout.items.every(completeRegion)) {
    throw new Error("文字布局不完整或坐标无效，请重新扩写。");
  }
  return {caption:result.caption, layout:{items:structuredClone(result.layout.items)}};
}
