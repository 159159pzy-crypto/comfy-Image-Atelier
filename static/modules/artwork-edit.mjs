import { artworkFacts } from "./artwork-details.mjs";

/** @typedef {Record<string, unknown>} Fields
 * @typedef {"settings" | "single" | "reference"} Action
 * @typedef {{pending?: boolean, problem?: string, changed?: boolean,
 *   head?: {database_id?: string, revision?: number} | null}} Session
 */

/** @param {unknown} value @returns {Fields} */
function fields(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? /** @type {Fields} */ (value) : {};
}

/** @param {unknown} value @param {number} maximum */
function seed(value, maximum) {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 && value <= maximum
    ? value : undefined;
}

/**
 * Read evidence before normalization can supply editor defaults. Keep both
 * original-file permissions and replay eligibility out of pure text edits.
 * @param {Fields} record @param {Action} action @param {Fields} settings
 */
export function plan(record, action, settings) {
  const source = settings.workbench ?? record.workbench ?? "random";
  if (source !== "single" && source !== "random") throw new Error("无法确定历史作品来自哪个工作台。");
  const mode = action === "settings" ? source : "single";
  const facts = artworkFacts({ ...record, settings });
  const runtime = source === "single" ? fields(record.single_runtime) : {};
  const single = source === "single" ? fields(settings.single) : {};
  const sampleSeed = seed(record.sample_seed, 2 ** 50);
  const promptSeed = seed(record.prompt_seed, 2 ** 31 - 1);
  const notes = [];
  if (sampleSeed === undefined) notes.push("图像种子缺失或无效，已改用随机种子");
  if (promptSeed === undefined) notes.push("提示词种子缺失或无效，保留目标稿的值");
  const positive = [runtime.positive, facts.positive, single.processed_prompt_override, single.positive_prompt]
    .find(value => typeof value === "string");
  if (action !== "settings" && positive === undefined) {
    throw new Error("记录缺少可恢复的正面提示词，仍可单独载入设置。");
  }
  if (action !== "settings" && facts.negative === undefined) notes.push("缺少负面提示词，已留空");
  const missing = [];
  if (!settings.model_name) missing.push("主模型名称");
  if (settings.width == null || settings.height == null) missing.push("底图尺寸");
  if (settings.steps == null) missing.push("步数");
  if (settings.cfg == null) missing.push("CFG");
  if (!settings.sampler_name) missing.push("采样器");
  if (!settings.scheduler) missing.push("调度器");
  if (missing.length) notes.push("记录缺少" + missing.join("、") + "，请核对编辑用的默认值");
  let inputId = "";
  if (action === "settings" && source === "single") {
    const imageMode = settings.generation_mode === "img2img";
    const guide = settings.model_profile === "moss_image";
    const ids = new Set([single.input_image_id, runtime.input_image_id].filter(id => id != null && id !== ""));
    const first = ids.values().next().value;
    if ((imageMode || guide || settings.generation_mode === undefined)
        && ids.size === 1 && typeof first === "string" && /^[a-f0-9]{64}$/.test(first)) inputId = first;
    if (!inputId && (imageMode || ids.size)) notes.push("参考图缺失或关联不一致，未载入旧参考图");
  }
  return { mode, source, action, sampleSeed, promptSeed, notes, inputId, positive,
    negative: facts.negative ?? "", encoded: facts.positive, body: runtime.positive,
    encoders: {primary: facts.pipelinePrompt("primary"), secondary: facts.pipelinePrompt("secondary")} };
}

/**
 * Validate just the fields used by this edit. Random pool controls come from
 * the destination, even when the original uses a retired pool format.
 * @param {Fields} settings @param {ReturnType<typeof plan>} intent @param {string[]} sections
 */
export function settingsForEdit(settings, intent, sections) {
  /** @type {Fields} */
  const result = { ...settings, workbench: intent.source };
  for (const field of ["count", "krea_prompt_pool", "krea_cast", "pools", "custom_pools"]) delete result[field];
  const original = Array.isArray(settings.custom_pools) ? settings.custom_pools.map(item => fields(item).id)
    .filter(id => typeof id === "string" && /^pool-[a-f0-9]{32}$/.test(id)) : [];
  for (const section of [...sections, "expression", ...original]) {
    for (const key of ["random_" + section, "random_" + section + "_count", "fixed_" + section]) delete result[key];
  }
  if (intent.source === "random") delete result.single;
  if (intent.action !== "settings") result.generation_mode = "txt2img";
  if (result.single || intent.inputId) {
    result.single = { ...fields(result.single), input_image_id: intent.inputId, prompt_job_id: "", processed_prompt_override: null };
  }
  return result;
}

/**
 * A typed JSON caption remains text. Only unpack a compiled layout when the
 * saved regions or actual encoder evidence show that the graph owned it.
 * @param {Fields} settings @param {ReturnType<typeof plan>} intent
 */
export function compiledLayout(settings, intent) {
  if (intent.source !== "single" || settings.model_profile !== "moss_image" || typeof intent.encoded !== "string") return;
  const saved = fields(settings.moss_layout).items;
  const compiled = Object.values(intent.encoders).includes(intent.encoded) && intent.encoded !== intent.body;
  if (Array.isArray(saved) ? !saved.length : !compiled) return;
  let layout;
  try { layout = JSON.parse(intent.encoded); } catch { return; }
  if (layout?.bbox_coord_space !== "abs_centralized" || layout.bbox_format !== "yxyx") return;
  if (!Array.isArray(layout.items) || !layout.items.length || typeof layout.summary?.caption !== "string"
      || !Number.isInteger(settings.width) || !Number.isInteger(settings.height)) {
    throw new Error("历史布局缺少有效区域或画布尺寸，请先核对作品。");
  }
  return layout;
}

/** @param {unknown} value */
export function validateInput(value) {
  const image = fields(value);
  if (typeof image.id !== "string" || !/^[a-f0-9]{64}$/.test(image.id)
      || !Number.isSafeInteger(image.width) || !Number.isSafeInteger(image.height)
      || Number(image.width) < 1 || Number(image.height) < 1) {
    throw new Error("导入的参考图信息无效，请核对原图后重试。");
  }
}

/**
 * Pin the actual target, including an inactive editor. Comparing the visible
 * source form alone cannot detect a saved revision from a second window.
 * @param {"random" | "single"} mode
 * @param {() => {session?: Session, draft?: unknown}} target
 * @param {boolean} dirty @param {(question: string) => boolean} confirm
 */
export function protect(mode, target, dirty, confirm) {
  const { session, draft } = target();
  const version = session?.head;
  const revision = version?.revision, database = version?.database_id;
  const pending = session?.pending, problem = session?.problem;
  const changed = session?.changed;
  const before = JSON.stringify(draft);
  if (dirty || pending || problem || changed) {
    const name = mode === "single" ? "单图" : "随机";
    if (!confirm(name + "工作台有尚未保存的修改，或另一窗口已更新草稿。用这件作品的内容替换目标草稿吗？取消将保留当前输入。")) return null;
  }
  return () => {
    const current = target();
    return current.session === session && database === session?.head?.database_id && revision === session?.head?.revision
      && pending === session?.pending && problem === session?.problem && changed === session?.changed
      && JSON.stringify(current.draft) === before;
  };
}
