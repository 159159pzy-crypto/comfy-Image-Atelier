/* Single and random workbenches share resources and favorites.
 * Only composition drafts belong to an individual workbench. */
const WORKBENCH_DRAFT_KEY = "anima-studio:workbenches:v1";
const singleWorkbenchState = {
  ready: false, mode: "random", drafts: { random: {}, single: {} }, single: {},
  generationMode: "txt2img", promptTarget: null, manualPromptPreviews: {}, manualUndoField: "",
  inputImage: null, previewRecord: null, promptJob: null, promptPoll: null, promptRevision: 0, inputRequest: 0,
  reading: false, restoring: false, initializing: false, changingDraft: false, resourceValues: {}, promptSeed: 0,
};
function singleWorkbenchActive() { return singleWorkbenchState.ready && singleWorkbenchState.mode === "single"; }
// Keep source offsets so removing an automatic tag does not rewrite user prose.
// Delimiters inside weights, brackets, quotes or escapes belong to the tag.
function singleWorkbenchTriggerTokens(value) {
  const text = String(value || ""), tokens = [], stack = [], pairs = { "(": ")", "[": "]", "{": "}" };
  const quotePairs = { '"': '"', "'": "'", "“": "”", "‘": "’", "「": "」", "『": "』" };
  let start = 0, quote = "", escaped = false;
  const push = end => { const word = text.slice(start, end).trim(); if (word) tokens.push({ word, start, end }); };
  for (let index = 0; index < text.length; index++) {
    const char = text[index];
    if (escaped) { escaped = false; continue; }
    if (char === "\\") { escaped = true; continue; }
    if (quote) { if (char === quote) quote = ""; continue; }
    const closeQuote = quotePairs[char];
    if (closeQuote && !(char === "'" && /[\p{L}\p{N}_]/u.test(text[index - 1] || ""))) {
      // Possessives/contractions and unfinished quotes are ordinary prose.
      let closing = index + 1;
      for (; closing < text.length; closing++) {
        if (text[closing] === "\\") { closing++; continue; }
        if (text[closing] === closeQuote) break;
      }
      if (closing < text.length) { quote = closeQuote; continue; }
    }
    if (pairs[char]) { stack.push(pairs[char]); continue; }
    if (stack.length && char === stack.at(-1)) { stack.pop(); continue; }
    if (!stack.length && ",，､\r\n".includes(char)) { push(index); start = index + 1; }
  }
  push(text.length);
  return tokens;
}
function singleWorkbenchRemoveTriggerWords(value, removed) {
  const tokens = singleWorkbenchTriggerTokens(value), ranges = [];
  for (let index = 0; index < tokens.length; index++) {
    if (!removed.has(triggerIdentity(tokens[index].word))) continue;
    const first = index;
    while (index + 1 < tokens.length && removed.has(triggerIdentity(tokens[index + 1].word))) index++;
    const next = tokens[index + 1];
    ranges.push(next ? [tokens[first].start, next.start] : [first ? tokens[first - 1].end : 0, value.length]);
  }
  for (const [start, end] of ranges.reverse()) value = value.slice(0, start) + value.slice(end);
  return value;
}
function singleWorkbenchForgetRemovedTriggers() {
  if (!singleWorkbenchActive()) return;
  const prefix = document.getElementById("single_prefix");
  if (!prefix) return;
  const present = new Set(singleWorkbenchTriggerTokens(prefix.value).map(token => triggerIdentity(token.word)));
  const single = singleWorkbenchState.single;
  single.lora_prefix_managed_triggers = normalizeTriggerWords(
    (single.lora_prefix_managed_triggers || []).filter(word => present.has(triggerIdentity(word))),
  );
}
function singleLoraFiles(stack) {
  return (stack || []).filter(item => item.enabled).map(item => item.filename.replaceAll("\\", "/").toLowerCase());
}
function singleWorkbenchCheckRestoredTriggers(single, primaryStack) {
  const restored = single.restored_lora_triggers;
  if (!restored) return;
  for (const [name, entry] of Object.entries(restored)) {
    const current = singleLoraFiles(name === "primary" ? primaryStack : single.loras_secondary);
    const saved = entry.files.map(path => path.replaceAll("\\", "/").toLowerCase());
    if (JSON.stringify(current) !== JSON.stringify(saved)) delete restored[name];
  }
  if (!Object.keys(restored).length) delete single.restored_lora_triggers;
}
function singleWorkbenchRenderRestoredTriggers() {
  const panel = document.getElementById("singleRestoredTriggers");
  if (!panel) return;
  const restored = singleWorkbenchState.single?.restored_lora_triggers || {};
  panel.hidden = !Object.keys(restored).length;
  if (panel.hidden) return;
  for (const name of ["primary", "secondary"]) {
    const field = document.getElementById("singleRestored-" + name);
    if (!field?.parentElement) continue;
    field.parentElement.hidden = !restored[name];
    field.value = (restored[name]?.words || []).join(", ");
  }
}

function singleWorkbenchReconcileLoraTriggers(addFor = []) {
  if (!singleWorkbenchActive() || !loraInventoryLoaded) return;
  const prefix = document.getElementById("single_prefix");
  if (!prefix) return;
  singleWorkbenchForgetRemovedTriggers();
  const single = singleWorkbenchState.single;
  singleWorkbenchCheckRestoredTriggers(single, draft.loras);
  singleWorkbenchRenderRestoredTriggers();
  if (single.restored_lora_triggers?.primary) return;
  const managed = new Map(single.lora_prefix_managed_triggers.map(word => [triggerIdentity(word), word]));
  const currentIds = new Set(["single_prefix", "single_positive_prompt", "single_suffix"].flatMap(id =>
    singleWorkbenchTriggerTokens(document.getElementById(id)?.value).map(token => triggerIdentity(token.word))));
  const required = new Set(), added = [];
  let metadataUnknown = false;
  for (const selection of draft.loras.filter(item => item.enabled)) {
    const item = loraItem(selection.filename);
    if (!item || item.trigger_metadata_available === false) metadataUnknown = true;
    for (const word of normalizeTriggerWords(item?.trigger_words || [])) required.add(triggerIdentity(word));
  }
  for (const selection of addFor) {
    if (!selection.enabled) continue;
    for (const word of normalizeTriggerWords(loraItem(selection.filename)?.trigger_words || [])) {
      const identity = triggerIdentity(word);
      required.add(identity);
      if (currentIds.has(identity)) continue;
      added.push(word);
      currentIds.add(identity);
      managed.set(identity, word);
    }
  }
  const removed = new Set([...managed.keys()].filter(identity => !metadataUnknown && !required.has(identity)));
  let next = singleWorkbenchRemoveTriggerWords(prefix.value, removed);
  if (added.length) next += (next.trim() && !/[,，､\r\n]\s*$/.test(next) ? ", " : "") + added.join(", ");
  single.lora_prefix_managed_triggers = [...managed].filter(([identity]) => !removed.has(identity)).map(([, word]) => word);
  single.prefix = next;
  if (prefix.value !== next) {
    prefix.value = next;
    if (typeof invalidatePromptNormalization === "function") invalidatePromptNormalization();
    if (typeof clearNormalizationUndo === "function") clearNormalizationUndo();
    prefix.dispatchEvent(new Event("input", { bubbles: true }));
  }
}
function singleWorkbenchClone(value) { return JSON.parse(JSON.stringify(value)); }
function singleWorkbenchMerge(base, value) {
  const result = singleWorkbenchClone(base || {});
  for (const [key, entry] of Object.entries(value || {})) {
    result[key] = entry && typeof entry === "object" && !Array.isArray(entry)
      ? singleWorkbenchMerge(result[key] && typeof result[key] === "object" ? result[key] : {}, entry)
      : singleWorkbenchClone(entry);
  }
  return result;
}
function singleWorkbenchDefaultSettings(profile = "anima", { legacy = false } = {}) {
  const settings = typeof profileSettingsDefaults === "function" ? singleWorkbenchClone(profileSettingsDefaults(profile)) : {};
  const encode = { tiled: true, tile_size: 512, overlap: 64, temporal_size: 64, temporal_overlap: 8 };
  const processing = { enabled: false, rule: "扩写-通用", custom_rule: false, custom_rule_content: "", user_prompt: "", llm_service: "", ollama_auto_unload: true, seed: 0 };
  const single = {
    positive_prompt: "", prefix: "", suffix: "", lora_prefix_managed_triggers: [], input_image_id: "", denoise: .65, resize_mode: "crop", unlock_resources: true, weight_dtype: "default",
    vae_encode: encode, vae_decode: encode, loras_secondary: [], secondary_managed_triggers: [], normal_pipeline: "primary",
    dual: { switch_step: 15, scale: 1.0, upscale_method: "sesqui", model_format: "Wan 2.1", half_precision: true, first_pipeline: "primary", second_pipeline: "primary", second_cfg: 8, second_sampler_name: "euler", second_scheduler: "simple", first_add_noise: true, second_add_noise: true, first_leftover_noise: true, second_leftover_noise: false },
    zero_negative: false, secondary_zero_negative: false,
    krea_variance: { enabled: false, randomize_percent: 50, auto_strength_factor: 1, strength: 20, noise_insert: "noise on beginning steps", steps_switchover_percent: 25, mask_starts_at: "beginning", mask_percent: 0, noise_distribution: "uniform", granularity: "values" },
    prompt_processing: { expand: processing, oc: { ...processing, custom_rule: true, character: "", features: "" } },
    prompt_job_id: "", processed_prompt_override: null,
    latent: { upscale_method: "sesqui", model_format: "Wan 2.1", half_precision: true, pipeline: "secondary" }, face_pipeline: "secondary",
    dlss: { enabled: false, style: "电影", intensity: 1, local_tone: 1, local_struct: 1, output_view: "处理", output_mix: 1, gpu_gen: "Auto" },
  };
  const mergedSingle = singleWorkbenchMerge(single, typeof config !== "undefined" ? config.single_defaults || config.defaults?.single : {});
  if (profile === "moss_image" && !legacy) Object.assign(mergedSingle.latent, { upscale_method: "bicubic", model_format: "Flux2" });
  const sampling = typeof sharedSamplingDefaults === "function" ? sharedSamplingDefaults("normal", profile) : {};
  delete sampling.seedMode; delete sampling.seed;
  if (!legacy) Object.assign(mergedSingle.dual, sampling.dual || profileConfig(profile).dual_defaults);
  return { ...settings, ...sampling, pipeline_version: 5, upscalers: typeof sharedUpscalerDefaults === "function" ? sharedUpscalerDefaults(profile, settings.upscalers) : typeof normalizeUpscalers === "function" ? normalizeUpscalers(settings.upscalers, null, profile, 5) : settings.upscalers, workbench: "single", generation_mode: "txt2img", model_profile: profile, count: 1, base_mode: "normal",
    clip_name: settings.clip_name || profileConfig(profile).clip_name || "", vae_name: settings.vae_name || profileConfig(profile).vae_name || "", clip_type: settings.clip_type || profileConfig(profile).clip_type || "",
    single: singleWorkbenchUnifiedDefaults(mergedSingle) };
}
function singleWorkbenchUnifiedDefaults(single) {
  single.normal_pipeline = single.dual.first_pipeline = single.dual.second_pipeline = "primary";
  single.latent.pipeline = single.face_pipeline = "primary";
  single.loras_secondary = []; single.secondary_managed_triggers = [];
  for (const stage of Object.values(single.prompt_processing || {})) stage.enabled = false;
  single.prompt_job_id = ""; single.processed_prompt_override = null;
  return single;
}
function singleWorkbenchPath(value, path, next) {
  const parts = path.split("."); let current = value;
  for (const key of parts.slice(0, -1)) { if (!current[key] || typeof current[key] !== "object") current[key] = {}; current = current[key]; }
  if (arguments.length === 3) current[parts.at(-1)] = next;
  return current[parts.at(-1)];
}
function singleWorkbenchActivePipelines(settings) {
  const single = settings.single || {};
  const active = new Set(settings.base_mode === "dual_sampler"
    ? [single.dual?.first_pipeline || "primary", single.dual?.second_pipeline || "primary"]
    : [single.normal_pipeline || "primary"]);
  const stages = settings.upscalers || {};
  if (Number(settings.pipeline_version ?? 2) < 3 && stages.latent?.enabled && stages.latent.second_sampler?.enabled) active.add(single.latent?.pipeline || "secondary");
  if (stages.face_refine?.enabled) active.add(single.face_pipeline || "secondary");
  return active;
}
function singleWorkbenchRenderZeroNegative() {
  const primary = document.getElementById("single_zero_negative"), secondary = document.getElementById("single_secondary_zero_negative");
  if (!primary || !secondary) return;
  const active = singleWorkbenchActive();
  document.getElementById("randomZeroNegativeRow").hidden = active;
  document.getElementById("singleZeroNegativeControls").hidden = !active;
  const pipelines = active ? singleWorkbenchActivePipelines(readSettings()) : new Set();
  primary.disabled = !active || !pipelines.has("primary");
  secondary.disabled = !active || !pipelines.has("secondary");
  document.getElementById("singleSecondaryZeroNegativeRow").hidden = !pipelines.has("secondary");
  document.getElementById("singleZeroNegativeLabel").textContent = pipelines.has("secondary") ? "主管线负向条件零化" : "负向条件零化";
  document.getElementById("singleZeroNegativeHint").textContent = active && !pipelines.has("primary")
    ? "当前流程未使用主管线；请使用下方旧副管线开关。"
    : "将编码后的负向条件置零，保留负面词文本。";
}
function singleWorkbenchAdaptZeroNegative(target, source, targetWorkbench) {
  const sourceWorkbench = source.workbench === "single" ? "single" : "random";
  if (sourceWorkbench === targetWorkbench) return "";
  if (targetWorkbench === "single") {
    for (const pipeline of singleWorkbenchActivePipelines(target)) {
      target.single[pipeline === "secondary" ? "secondary_zero_negative" : "zero_negative"] = source.zero_negative === true;
    }
    return "";
  }
  const single = source.single || {};
  const pipeline = source.base_mode === "dual_sampler" ? single.dual?.second_pipeline : single.normal_pipeline;
  target.zero_negative = single[pipeline === "secondary" ? "secondary_zero_negative" : "zero_negative"] === true;
  return Boolean(single.zero_negative) !== Boolean(single.secondary_zero_negative)
    ? "随机工作台已采用底图最后一段的负向条件设置。" : "";
}
function singleWorkbenchField(path, label, type = "text", options = null, attrs = "") {
  const id = `single_${path.replaceAll(".", "_")}`;
  const control = options
    ? `<select id="${id}" data-single-path="${path}">${options.map((option) => { const [value, title] = Array.isArray(option) ? option : [option, option]; return `<option value="${escapeHtml(value)}">${escapeHtml(title)}</option>`; }).join("")}</select>`
    : type === "textarea" ? `<textarea id="${id}" data-single-path="${path}" rows="3" ${attrs}></textarea>`
      : `<input id="${id}" data-single-path="${path}" type="${type}" ${attrs}>`;
  return type === "checkbox" ? `<label class="switch-row"><span>${label}</span>${control}</label>` : `<label class="field${type === "textarea" ? " wide" : ""}"><span>${label}</span>${control}</label>`;
}
function singleWorkbenchSection(title, content, group, id = "") {
  return '<section class="control-section" data-single-group="' + group + '"' + (id ? ' id="' + id + '"' : "") + '><div class="section-heading"><h2>' + title + '</h2></div><div class="single-advanced-grid">' + content + '</div></section>';
}
function singleWorkbenchToggleSection(title, path, content, group, id) {
  const inputId = `single_${path.replaceAll(".", "_")}`;
  return `<section id="${id}" class="control-section single-toggle-card" data-single-group="${group}"><label class="switch-row single-card-header"><span class="single-card-title" role="heading" aria-level="2">${title}</span><input id="${inputId}" data-single-path="${path}" type="checkbox" aria-controls="${id}Fields"></label><div id="${id}Fields" class="single-advanced-grid single-card-fields" data-single-enabled="${path}">${content}</div></section>`;
}

function singleWorkbenchBuild() {
  const field = singleWorkbenchField;
  const upscalers = ["sesqui", "bilinear", "bislerp", "nearest-exact", "area", "bicubic"];
  const number = (path, label, min = 0, max = 100, step = .1) => field(path, label, "number", null, 'min="' + min + '" max="' + max + '" step="' + step + '"');
  const check = (path, label) => field(path, label, "checkbox");
  const processing = (stage, label) => singleWorkbenchToggleSection(label, "prompt_processing." + stage + ".enabled",
    field("prompt_processing." + stage + ".rule", "规则") + field("prompt_processing." + stage + ".llm_service", "LLM 服务") +
    check("prompt_processing." + stage + ".custom_rule", "使用自定义规则") +
    field("prompt_processing." + stage + ".custom_rule_content", "自定义规则", "textarea") +
    field("prompt_processing." + stage + ".user_prompt", "附加指令", "textarea") +
    (stage === "oc" ? field("prompt_processing.oc.character", "角色") + field("prompt_processing.oc.features", "角色特征", "textarea") : ""), "prompt", stage === "oc" ? "singleOcSection" : "singleExpandSection");
  let html = '<section id="singleInputSection" class="control-section single-reference">' +
    '<div id="singleInputDropZone" class="image-input-zone" tabindex="0" role="group" aria-label="图生图参考图识别框" aria-describedby="singleInputStatus"><div class="single-reference-heading"><label class="button ghost compact single-upload-button">＋ 添加参考图<input id="singleInputUpload" class="sr-only" type="file" accept="image/png,image/jpeg,image/webp"></label><span id="singleInputStatus" class="field-hint" role="status">将图片拖入此框，或点击此框后粘贴，自动切换图生图</span></div>' +
    '<img id="singleInputPreview" alt="图生图参考图片" hidden></div>' +
    '<div class="single-inline-actions"><button id="singleUseInputSize" type="button" class="button ghost compact" hidden>使用原图尺寸</button><button id="singleInputRemove" type="button" class="button ghost compact" hidden>移除参考图</button></div>' +
    '<div id="singleInputFields" class="single-advanced-grid" hidden>' + number("denoise", "重绘强度", 0, 1, .01) + field("resize_mode", "尺寸适配", "text", [["crop", "填满并裁切"], ["pad", "适应并留边"], ["stretch", "拉伸"]]) + '<p class="field-hint wide">强度越低越保留原图；较高强度和后续二次采样会进一步改变画面。强度为 0 时基础阶段仅重建原图，后处理仍按配置执行。</p></div></section>' +
    '<section class="control-section single-prompt-section"><div class="section-heading"><h2>提示词</h2></div><div class="single-prompt-fields">' +
    '<label class="field single-prompt-main"><span>画面描述</span><textarea id="single_positive_prompt" data-single-path="positive_prompt" data-single-prompt rows="5" placeholder="描述主体、场景、动作与画面细节…"></textarea></label>' +
    '<label class="field single-prompt-negative"><span>负面提示词</span><textarea id="singleNegative" data-single-prompt rows="3"></textarea></label>' +
    '<label class="field"><span>前缀</span><textarea id="single_prefix" data-single-path="prefix" data-single-prompt rows="2" placeholder="风格、画面基调…"></textarea></label>' +
    '<label class="field"><span>后缀</span><textarea id="single_suffix" data-single-path="suffix" data-single-prompt rows="2" placeholder="补充细节、质量词…"></textarea></label>' +
    '</div><div id="singleRestoredTriggers" hidden>' +
    ["primary", "secondary"].map(name => '<label class="field"><span>历史' + (name === "primary" ? "主" : "副") + '管线 LoRA 触发词</span><textarea id="singleRestored-' + name + '" rows="2"></textarea></label>').join("") +
    '<button id="singleUseCurrentTriggers" class="button ghost compact" type="button">改用当前 LoRA 触发词</button></div>' +
    '<div class="single-prompt-tools"><div class="single-prompt-action-group" role="group" aria-label="提示词池与收藏">' +
    '<label id="mossFavoriteField" class="single-favorite-source" hidden><span>收藏目标词库</span><select id="mossFavoriteSource"><option value="motif">母题</option><option value="anima">Anima 分类标签</option></select></label>' +
    '<button id="singleFavoriteOpen" type="button" class="button ghost compact">提示词池</button><button id="singleFavoriteSave" type="button" class="button ghost compact">收藏提示词</button></div>' +
    '<div class="single-prompt-action-group" role="group" aria-label="提示词规范"><button id="singleNormalize" type="button" class="button ghost compact">规范当前提示词框</button><button id="singleManagePromptRules" type="button" class="button ghost compact">管理规范与替换</button><button id="singleUndoNormalization" type="button" class="button ghost compact" hidden>撤销上次规范</button></div></div><p id="singleNormalizationStatus" class="field-hint" role="status"></p>' +
    '</section>' +
    '<div id="singleParameterTabs" role="tablist" aria-label="参数分类"><span id="singleTabIndicator" aria-hidden="true"></span>' +
    [["common","常用参数"],["prompt","提示词处理"],["repair","放大修复"],["more","风格预设"]].map(([id,label]) => '<button id="singleCategory_' + id + '" type="button" role="tab" data-single-category="' + id + '" aria-selected="' + (id === "common") + '" tabindex="' + (id === "common" ? 0 : -1) + '">' + label + '</button>').join("") + '</div>' +
    '<section id="singleSeedSection" hidden><div id="singleSeedControls"><label class="field"><span>图像种子</span><div class="shared-seed-controls"><input id="singleSampleSeed" aria-label="图像种子" type="number" min="0" max="1125899906842624" step="1" value="0"><select id="singleSeedMode" aria-label="种子方式"><option value="fixed">固定种子</option><option value="random">每次随机</option></select><button id="singleRollSeed" type="button" class="button ghost compact">换一个</button></div><small id="sampleSeedHint" class="field-hint">固定图像种子不会固定词池抽取。</small></label></div></section>';
  html += promptAssistantMarkup();
  html += singleWorkbenchSection("双采样细项", number("dual.switch_step", "第二段起始步", 0, 149, 1) + number("dual.scale", "中间放大倍率", 1, 8, .05) + number("dual.second_cfg", "第二段 CFG", 0, 30, .1) + field("dual.second_sampler_name", "第二段采样器") + field("dual.second_scheduler", "第二段调度器") + field("dual.upscale_method", "中间放大算法", "text", upscalers) + '<p class="field-hint wide">第一段完整采样，第二段从指定步继续至总步数。</p>', "common", "singleDualSection");
  html += '<div id="singleLatentMethodField">' + field("latent.upscale_method", "放大算法", "text", upscalers) + '</div>';
  html += '<section id="singleCompatibilitySection" class="control-section" data-single-group="more" data-single-when="compatibility" hidden><div class="section-heading"><h2>兼容设置</h2><span id="singleCompatibilityCount"></span></div><p class="field-hint">旧配置中的特殊参数仍按原值生效。恢复默认仅重置已精简的参数，并让各阶段共用当前 LoRA 列表。</p><dl id="singleCompatibilityValues"></dl><button id="singleResetCompatibility" type="button" class="button ghost compact">恢复精简参数默认值</button></section>';
  document.getElementById("singleWorkbenchControls").innerHTML = html;
  document.getElementById("singleDualSection").hidden = true;
  document.getElementById("singleDualSection").dataset.singleWhen = "legacy";
  document.getElementById("singleLatentMethodField").hidden = true;
}

function singleWorkbenchRead(settings) {
  if (!singleWorkbenchActive() || singleWorkbenchState.reading) return singleWorkbenchState.ready ? { ...settings, workbench: "random", generation_mode: "txt2img" } : settings;
  const single = singleWorkbenchState.single;
  document.querySelectorAll("[data-single-path]").forEach(element => singleWorkbenchPath(single, element.dataset.singlePath, element.type === "checkbox" ? element.checked : element.type === "number" ? Number(element.value) : element.value));
  singleWorkbenchForgetRemovedTriggers();
  singleWorkbenchCheckRestoredTriggers(single, settings.loras);
  const result = { ...settings, workbench: "single", generation_mode: singleWorkbenchState.generationMode, count: 1, single: singleWorkbenchClone(single), negative_prompt: document.getElementById("singleNegative").value,
    ...singleWorkbenchResourceValues({ ...settings, single, ...singleWorkbenchState.resourceValues,
      ...Object.fromEntries(["clip_name", "vae_name"].filter(key => typeof ui !== "undefined" && ui[key]).map(key => [key, ui[key].value])) }),
    extra_prompt: "", quality_prompt: "", manual_artist: "" };
  delete result.krea_cast;
  if (typeof readRandomDualControls === "function") Object.assign(result.single.dual, readRandomDualControls());
  if (typeof sharedParameterState !== "undefined" && settings.upscalers?.latent) Object.assign(result.single.latent, { upscale_method: settings.upscalers.latent.upscale_method, model_format: settings.upscalers.latent.model_format, half_precision: settings.upscalers.latent.half_precision });
  if (settings.krea_variance) result.single.krea_variance = singleWorkbenchClone(settings.krea_variance);
  for (const stage of Object.values(result.single.prompt_processing || {})) stage.enabled = false;
  result.single.prompt_job_id = ""; result.single.processed_prompt_override = null;
  for (const section of SECTIONS) { result[`random_${section}`] = false; result[`fixed_${section}`] = ""; }
  return result;
}
function singleWorkbenchResourceValues(settings) {
  const profile = settings.model_profile || currentProfile();
  const bound = profileConfig(profile);
  return Object.fromEntries(["clip_name", "vae_name", "clip_type"].map(key => {
    return [key, settings[key] || bound[key] || ""];
  }));
}
function singleWorkbenchApply(raw, { preservePromptProcessing = false } = {}) {
  if (!singleWorkbenchState.ready) return;
  if (!preservePromptProcessing && typeof SinglePoolText !== "undefined") SinglePoolText.reset();
  if (raw.workbench === "single") {
    singleWorkbenchCancelInput({ render: false });
    singleWorkbenchState.mode = "single";
    singleWorkbenchState.manualPromptPreviews = {};
    singleWorkbenchState.manualUndoField = "";
    const full = singleWorkbenchDefaultSettings(raw.model_profile || currentProfile(), { legacy: true });
    singleWorkbenchState.single = singleWorkbenchMerge(full.single, raw.single || {});
    if (!preservePromptProcessing) {
      if (typeof promptAssistantMigrateLegacy === "function") promptAssistantMigrateLegacy(singleWorkbenchState.single, raw.model_profile || currentProfile());
      for (const stage of Object.values(singleWorkbenchState.single.prompt_processing || {})) stage.enabled = false;
    }
    singleWorkbenchState.single.prompt_job_id = ""; singleWorkbenchState.single.processed_prompt_override = null;
    singleWorkbenchState.generationMode = raw.generation_mode === "img2img" ? "img2img" : "txt2img";
    document.querySelectorAll("[data-single-path]").forEach(element => { const value = singleWorkbenchPath(singleWorkbenchState.single, element.dataset.singlePath); if (element.type === "checkbox") element.checked = Boolean(value); else if (element.tagName === "SELECT") ensureSelectValue(element, String(value ?? "")); else element.value = value ?? ""; });
    document.getElementById("singleNegative").value = raw.negative_prompt || "";
    if (preservePromptProcessing && typeof SinglePoolText !== "undefined") {
      document.querySelectorAll("[data-single-prompt]").forEach(SinglePoolText.changed);
    }
    singleWorkbenchRenderRestoredTriggers();
    singleWorkbenchState.resourceValues = singleWorkbenchResourceValues({ ...full, ...raw });
    singleWorkbenchRenderProcessed();
    void singleWorkbenchRestoreInput({ preserveMissingMode: raw.generation_mode === "img2img" && raw.base_mode !== "dual_sampler" });
  } else if (raw.workbench === "random") singleWorkbenchState.mode = "random";
  if (typeof promptAssistantRender === "function") promptAssistantRender();
  singleWorkbenchRenderMode();
}
function singleWorkbenchCapture() {
  const settings = readSettings();
  return { settings: singleWorkbenchClone(settings), profileDrafts: singleWorkbenchClone(profileDrafts), seedMode: document.getElementById("singleSeedMode").value, seed: document.getElementById("singleSampleSeed").value, promptSeed: singleWorkbenchState.promptSeed, samplingModes: typeof sharedSamplingDrafts === "function" ? sharedSamplingDrafts() : {},
    ...(settings.workbench === "single" && typeof SinglePoolText !== "undefined" ? { poolText: SinglePoolText.snapshot() } : {}),
    ...(settings.workbench === "single" && Object.keys(singleWorkbenchState.manualPromptPreviews).length
      ? { manualPromptPreviews: singleWorkbenchClone(singleWorkbenchState.manualPromptPreviews), manualUndoField: singleWorkbenchState.manualUndoField } : {}),
    ...(settings.model_profile === "moss_image" && settings.workbench === "single" ? {
      favoriteSource: document.getElementById("mossFavoriteSource")?.value || "motif",
      ...(typeof mossDraftFields === "function" ? mossDraftFields() : {}),
    } : {}) };
}
function singleWorkbenchLegacyDrafts(settings, legacyProfiles) {
  // Legacy profile keys and source identities were checked before applying
  // the active draft. Only unambiguous, canonical slots reach this migration.
  const drafts = {};
  for (const [profile, stored] of Object.entries(legacyProfiles || {})) {
    // Inactive v4 profile drafts may still contain nested v2 stages even when
    // the active profile was upgraded while loading the page.
    const restored = { ...singleWorkbenchClone(settings), ...singleWorkbenchClone(stored.sourceSettings || {}), pipeline_version: stored.pipeline_version ?? 2, model_profile: profile, workbench: "random", generation_mode: "txt2img" };
    for (const key of ["model_name", "clip_name", "vae_name", "base_mode", "base_denoise", "krea_variance", "dual", "steps", "cfg", "sampler_name", "scheduler", "upscalers", "extra_prompt", "loras", "pools"]) if (stored[key] !== undefined) restored[key] = singleWorkbenchClone(stored[key]);
    if (stored.krea_cast && profile === "krea2") restored.krea_cast = singleWorkbenchClone(stored.krea_cast);
    else delete restored.krea_cast;
    restored.base_denoise = stored.base_denoise ?? 1;
    restored.krea_variance = typeof sharedKreaFromSettings === "function" ? sharedKreaFromSettings({ ...stored, workbench: "random", model_profile: profile }) : { enabled: profile === "krea2", ...(stored.krea_variance || {}) };
    restored.lora_managed_triggers = singleWorkbenchClone(stored.managedTriggers || []);
    for (const section of SECTIONS) { restored[`random_${section}`] = stored.modes?.[section] === "pool"; restored[`fixed_${section}`] = stored.modes?.[section] === "fixed" ? stored.fixed?.[section] || "" : ""; restored[`random_${section}_count`] = Number(stored.counts?.[section] || 1); }
    drafts[profile] = { settings: restored, profileDrafts: singleWorkbenchClone(legacyProfiles), seedMode: "random", seed: "0", promptSeed: "0" };
  }
  return copyPoolSettings(drafts);
}
function singleDraftStatus() {
  const state = singleWorkbenchState;
  const single = singleWorkbenchActive(), kind = single ? "单图稿" : "随机稿";
  const session = single ? state.sessions?.[currentProfile()] : state.randomDraft?.transport;
  const button = document.getElementById("reviewSingleDraft");
  button.hidden = !session;
  if (!session) return;
  const head = session.head, count = head?.candidates.length || 0;
  const label = state.changingDraft ? "正在更新" + kind + "…"
    : session.problem ? kind + "未保存，当前输入已保留 · " + session.problem
    : session.pending ? "正在保存" + kind + "…"
    : session.conflict ? "其他窗口也有修改，当前输入已另存副本"
    : session.changed ? "其他窗口有修改，请核对本机稿"
    : head?.revision ? "本机" + kind + (head.draft ? "已保存" : "已清空") + " · 第 " + head.revision + " 版" : kind + "尚未编辑";
  button.textContent = session.problem ? "保存与重试" : count ? `恢复副本 (${count})` : "核对草稿";
  ui.draftStatus.textContent = [label, session.warning, state.browserIssue].filter(Boolean).join(" · ");
  ui.draftStatus.title = session.problem || session.changed || state.browserIssue ? ui.draftStatus.textContent : "";
}

function applySavedSingleDraft(profile, session) {
  if (session === singleWorkbenchState.randomDraft?.transport) {
    singleWorkbenchState.randomDraft.adopt();
    singleWorkbenchState.drafts.random = {};
    singleWorkbenchState.localRandomPreviews = {};
    singleWorkbenchSwitch("random", profile, {save:false});
    return;
  }
  const entry = session.adopt();
  if (entry) singleWorkbenchState.drafts.single[profile] = entry;
  else delete singleWorkbenchState.drafts.single[profile];
  singleWorkbenchSwitch("single", profile, {save: false});
}

// The quantity input and workbench selector live outside the settings form.
// Lock the whole editor while a destructive draft command owns its revision.
async function changeWorkbenchDraft(change) {
  const state = singleWorkbenchState;
  if (state.changingDraft) return false;
  const controls = [ui.settingsForm, ui.count, document.getElementById("workbenchSwitch")];
  const previous = controls.map(element => element.inert);
  state.changingDraft = true;
  state.settingsImportRequest = (state.settingsImportRequest || 0) + 1;
  try {
    for (const element of controls) element.inert = true;
    singleDraftStatus();
    updateGenerationAvailability();
    return await change();
  } finally {
    state.changingDraft = false;
    controls.forEach((element, index) => { element.inert = previous[index]; });
    // During a resolution no delayed timer may put the outgoing draft back.
    singleWorkbenchPersist();
    singleDraftStatus();
    updateGenerationAvailability();
  }
}

async function clearWorkbenchDraft() {
  if (singleWorkbenchState.changingDraft) return;
  const profile = currentProfile(), single = singleWorkbenchActive();
  const session = single ? singleWorkbenchState.sessions[profile] : singleWorkbenchState.randomDraft.transport;
  if (!confirm(single ? "清除当前模型档案的本机单图稿？其他档案与未处理的恢复副本仍会保留。"
    : "清除所有模型的本机随机稿和共享的五池、三卡搭配？单图稿、收藏及未处理的恢复副本仍会保留。")) return;
  singleWorkbenchPersist();
  try {
    await changeWorkbenchDraft(async () => {
      await session.resolve("clear");
      applySavedSingleDraft(profile, session);
    });
  } catch (error) { toast((single ? "单图稿" : "随机稿") + "未清除 · " + error.message); }
}

function describeRandomDraft(settings) {
  const lines = [];
  for (const [profile, entry] of Object.entries(settings.profiles || {})) {
    lines.push(`${profile} · ${entry.settings.count ?? "未记录"} 张 · 额外词　${entry.settings.extra_prompt || "（空）"}`);
  }
  const scope = pool => pool?.mode === "all" ? "全库，排除 " + (pool.excluded_ids?.length || 0)
    : "已选 " + (pool?.ids?.length || 0);
  const mode = value => ({off:"关闭", pool:"随机池", fixed:"固定"})[value] || "未记录";
  for (const [axis, item] of Object.entries(settings.five || {})) {
    lines.push(`五池 · ${SECTION_META[axis]?.label || axis} · ${mode(item.mode)} · ${scope(item.pool)} · 每张 ${item.count} · 固定词　${item.fixed || "（空）"}`);
  }
  const cards = settings.cards;
  if (cards) {
    lines.push("三卡 · " + (cards.people_count ?? "未记录") + " 人");
    for (const [axis, label] of [["character","人物"], ["clothing","服装"], ["motif","母题"]]) {
      lines.push(`${label} · ${mode(cards[axis + "_mode"])} · ${scope(cards[axis + "_pool"])} · 固定词　${cards[axis + "_fixed"] || "（空）"}`);
    }
    lines.push("组合正文　" + (cards.motif_composition_fixed || "（空）"));
  }
  return lines.join("\n");
}

async function reviewSingleDraft() {
  const state = singleWorkbenchState;
  if (state.changingDraft) return;
  const review = state.draftReview = {};
  const profile = currentProfile(), single = singleWorkbenchActive();
  const session = single ? singleWorkbenchState.sessions[profile] : singleWorkbenchState.randomDraft.transport;
  const dialog = document.getElementById("singleDraftDialog");
  const ownsReview = () => state.draftReview === review && dialog.open && currentProfile() === profile
    && singleWorkbenchActive() === single && (single ? state.sessions[profile] : state.randomDraft.transport) === session;
  document.getElementById("singleDraftHeading").textContent = single ? "核对单图稿" : "核对随机稿";
  const notice = document.getElementById("singleDraftNotice"), versions = document.getElementById("singleDraftVersions");
  singleWorkbenchPersist();
  versions.replaceChildren();
  notice.textContent = "正在核对本机修订…";
  motionDialog(dialog, true);
  await session.settled();
  if (ownsReview() && !session.problem) await session.refresh();
  if (!ownsReview()) return;
  function action(parent, name, callback) {
    const button = document.createElement("button");
    button.className = "button ghost compact";
    button.type = "button";
    button.textContent = name;
    button.addEventListener("click", async () => {
      if (!ownsReview() || state.changingDraft) return;
      dialog.inert = true;
      try {
        if (await changeWorkbenchDraft(callback) !== false && ownsReview()) motionDialog(dialog, false);
      } catch (error) {
        if (!ownsReview()) return;
        notice.textContent = error.message + " 请关闭后重新核对。";
        versions.replaceChildren();
      } finally {
        if (state.draftReview === review) dialog.inert = false;
      }
    });
    parent.append(button);
  }
  if (session.problem) {
    notice.textContent = session.problem + " 当前输入仍在本窗口。";
    action(versions, "重试保存", async () => {
      if (single) await session.retry();
      else await singleWorkbenchState.randomDraft.retry();
      if (session.problem) throw new Error(session.problem);
    });
    return;
  }
  notice.textContent = "恢复时仅合入标明的内容，并保留恢复前的本机稿。再恢复会替换该临时副本。";
  const head = session.head;
  function showVersion(name, entry) {
    const card = document.createElement("section"), heading = document.createElement("strong");
    heading.textContent = name;
    const preview = document.createElement("pre");
    const settings = entry?.settings;
    preview.textContent = !single && settings ? describeRandomDraft(settings) : settings
      ? `画面描述　${settings.single.positive_prompt || "（空）"}\n负面词　${settings.negative_prompt || "（空）"}\n图像种子　${entry.seed ?? "未记录"}`
      : "已清空";
    const all = document.createElement("details"), summary = document.createElement("summary"), data = document.createElement("pre");
    summary.textContent = "查看完整参数和原文";
    data.textContent = JSON.stringify(entry, null, 2);
    all.append(summary, data);
    card.append(heading, preview, all);
    versions.append(card);
    return card;
  }
  const current = showVersion(`本机稿 · 第 ${head.revision} 版`, head.draft);
  if (session.changed) action(current, "接续本机稿", () => applySavedSingleDraft(profile, session));
  for (const item of head.candidates) {
    const source = item.reason === "legacy" ? "旧浏览器稿 " + (item.origin.savedAt || "v" + item.origin.version)
      + (item.origin.source ? " · " + item.origin.source : "")
      : item.reason === "previous" ? "恢复前的本机稿" : "窗口 " + item.source.slice(0, 8);
    const scope = item.groups.includes("*") ? "整份草稿" : item.groups.join("、");
    const card = showVersion(`${source} · 第 ${item.revision} 版（基于第 ${item.base} 版） · ${scope}`, item.draft);
    for (const restore of [true, false]) {
      const name = restore ? "恢复这份内容" : "丢弃此副本";
      action(card, name, async () => {
        if (!confirm(restore ? "恢复所选内容，并保留恢复前的本机稿？" : "丢弃这份副本并接续本机稿？")) return false;
        await session.resolve(restore ? "restore" : "dismiss", item.operation, head.revision);
        if (ownsReview()) applySavedSingleDraft(profile, session);
      });
    }
  }
}

function singleWorkbenchPersist(event) {
  if (!singleWorkbenchState.ready) return false;
  if (singleWorkbenchState.restoring || singleWorkbenchState.initializing || singleWorkbenchState.changingDraft) return true;
  const state = singleWorkbenchState;
  const blocked = typeof pipelineContractState !== "undefined" && pipelineContractState.persistenceBlocked;
  const random = state.mode === "random" && state.randomDraft;
  const session = random ? random.transport : state.mode === "single" && state.sessions?.[currentProfile()];
  if (blocked && !session && event?.type === "pagehide") return true;
  // Keep unsaved work in this window across switches, even in recovery mode.
  const entry = singleWorkbenchCapture();
  state.drafts[state.mode][currentProfile()] = entry;
  if (session && !state.composing) {
    if (random) random.edit(currentProfile(), entry, event?.replace === true);
    else session.edit(entry, event?.replace === true);
  }
  if (blocked) return true;
  try {
    const savedAt = new Date().toISOString();
    const value = JSON.stringify({ version: 1, mode: state.mode, profile: currentProfile(), drafts: state.drafts, savedAt,
      singleDatabase: state.singleDatabase, randomDatabase: state.randomDatabase });
    if (state.source) state.source.save(value);
    else localStorage.setItem(WORKBENCH_DRAFT_KEY, value);
    if (session) singleDraftStatus();
    else {
      ui.draftStatus.title = "";
      ui.draftStatus.textContent = `本地草稿已保存 ${formatSavedTime(savedAt)}`;
    }
  } catch (error) {
    if (session) {
      state.browserIssue = error.message?.includes("其他窗口") ? "其他窗口已更新浏览器记录，浏览位置未同步。" : "浏览器未允许暂存。";
      singleDraftStatus();
    } else ui.draftStatus.title = ui.draftStatus.textContent = `草稿未保存：${error.message || "浏览器未允许保存草稿"}`;
    return true;
  }
  try {
    localStorage.setItem(VIEW_KEY, JSON.stringify({ version: 1, activeSection, views: poolViews }));
  } catch { ui.draftStatus.textContent = "草稿已保存，词池浏览位置未保存"; }
  return true;
}
function singleWorkbenchSwitch(mode, profile = currentProfile(), { save = true, settings = null, poolDraft = null, fromProfile = null } = {}) {
  if (!singleWorkbenchState.ready) return;
  if (save && (singleWorkbenchState.initializing || singleWorkbenchState.changingDraft)) return false;
  if (typeof modelProfileDirectory !== "undefined" && modelProfileDirectory) {
    profile = modelProfileDirectory.resolve(profile);
    const source = settings || singleWorkbenchState.drafts[mode]?.[profile]?.settings;
    if (source && Object.hasOwn(source, "model_profile") && modelProfileDirectory.resolve(source.model_profile) !== profile)
      throw new Error("草稿与目标模型档案不一致。");
    if (mode === "single" && !modelProfileDirectory.modes(profile, mode).includes(source?.generation_mode ?? "txt2img"))
      throw new Error("当前模型档案不支持此单图模式。");
  }
  if (globalThis.SinglePoolUI?.active()) SinglePoolUI.close();
  if (save) singleWorkbenchPersist();
  const random = mode === "random" && singleWorkbenchState.randomDraft;
  const original = singleWorkbenchState.drafts[mode]?.[profile];
  const fresh = !settings && !original?.settings && !random?.hasProfile?.(profile);
  const target = random ? random.entry(profile, original || {settings:randomWorkbenchDefaultSettings(profile),
    profileDrafts:{[profile]:{promptPreviews:singleWorkbenchState.localRandomPreviews?.[profile]}}}) : original;
  const source = random && !settings && profile === "moss_image" &&
    (fromProfile === "anima" ? "anima_tags" : fromProfile === "krea2" ? "krea_cards" : null);
  const layout = profile === "moss_image" && mode === "single" && typeof mossRestoreVersions === "function";
  const versions = layout && settings && target ? mossHistoryVersions(target, settings) : target;
  if (versions === false) return false;
  if (typeof invalidatePoolContext === "function") invalidatePoolContext();
  const state = singleWorkbenchState;
  const animateMode = save && state.mode !== mode;
  state.promptRevision++;
  singleWorkbenchCancelInput({ render: false });
  clearTimeout(state.promptPoll);
  state.promptJob = null;
  if (document.getElementById("singleProcessPrompt")) document.getElementById("singleProcessPrompt").disabled = false;
  if (document.getElementById("singleCancelPrompt")) document.getElementById("singleCancelPrompt").hidden = true;
  state.promptTarget = null;
  if (profile === "moss_image" && mode === "single" && document.getElementById("mossFavoriteSource")) document.getElementById("mossFavoriteSource").value = target?.favoriteSource === "anima" ? "anima" : "motif";
  state.mode = mode;
  state.restoring = true;
  profileDrafts = singleWorkbenchClone(target?.profileDrafts || {});
  const next = settings || target?.settings || (mode === "single" ? singleWorkbenchDefaultSettings(profile) : randomWorkbenchDefaultSettings(profile));
  applySettings({ ...next, workbench: mode, model_profile: profile, ...(source ? {prompt_source:source} : {}) }, {
    freshResources: fresh,
    promptPreviews: !settings && mode === "random" ? target?.profileDrafts?.[profile]?.promptPreviews : null,
  });
  if (!settings && mode === "single" && target?.manualPromptPreviews) singleWorkbenchRestoreManualSources(target);
  if (!settings && mode === "single" && typeof SinglePoolText !== "undefined") SinglePoolText.restore(target?.poolText);
  if (layout) {
    mossRestoreVersions(versions);
    if (versions !== target) mossDiscardCaptionUndo();
  }
  // Inactive fixed text is deliberately omitted from generation settings. Keep
  // the complete editor state when restoring a draft or importing history.
  const preservedPools = poolDraft || (!settings ? target?.profileDrafts?.[profile] : null);
  if (preservedPools) {
    for (const key of ["modes", "counts", "fixed", "pools"]) {
      if (preservedPools[key] !== undefined) {
        const merged = {...draft[key], ...singleWorkbenchClone(preservedPools[key])};
        draft[key] = key === "pools" ? normalizeAnimaPools(merged) : merged;
      }
    }
    if (preservedPools.krea_cast && ["krea2", "moss_image"].includes(profile)) draft.krea_cast = kreaCastSettings(preservedPools.krea_cast);
    if (!settings && preservedPools.promptPreviews) restorePromptPreviews(preservedPools.promptPreviews);
    renderDimensions();
    renderRandomPoolControls();
    updatePoolOverview();
  }
  document.getElementById("singleSeedMode").value = target?.seedMode || (target ? "random" : "fixed");
  document.getElementById("singleSampleSeed").value = target?.seed || "0";
  state.promptSeed = Number(target?.promptSeed || 0);
  if (typeof sharedSamplingRestoreDrafts === "function") sharedSamplingRestoreDrafts(settings ? null : target?.samplingModes);
  state.restoring = false;
  singleWorkbenchRenderMode({ animate: animateMode });
  const session = mode === "single" && state.sessions?.[profile];
  if (session) {
    // Loading controls is not an edit. A history transfer supplies its two
    // seeds and optional reference before it commits the whole replacement.
    if (!settings) session.baseline(singleWorkbenchCapture());
    else session.baseline(target || {settings: singleWorkbenchDefaultSettings(profile)});
  }
  if (random) {
    if (settings) random.baseline(profile, target);
    else {
      const current = singleWorkbenchCapture();
      if (source) current.settings.prompt_source = target.settings.prompt_source || "anima_tags";
      random.baseline(profile, current);
    }
  }
  if (!(session || random) || !settings) singleWorkbenchPersist();
  if (state.sessions) singleDraftStatus();
  if (mode !== "single" && typeof historyDirty !== "undefined" && historyDirty) void loadHistory(historyPage);
  // applySettings refreshes a changed model profile; same-profile workbench
  // changes reuse its inventory. Startup performs its own initial refresh.
}
function singleWorkbenchPositionIndicator({ immediate = false } = {}) {
  if (typeof animateStudioIndicator !== "function" || singleWorkbenchState.restoring) return;
  const indicator = document.querySelector("#workbenchSwitch .workbench-switch-thumb");
  const button = document.querySelector(`#workbenchSwitch [data-workbench="${singleWorkbenchState.mode}"]`);
  if (!indicator || !button) return;
  animateStudioIndicator(indicator, { x: button.offsetLeft - indicator.offsetLeft, width: button.offsetWidth }, { immediate });
}
function singleWorkbenchRenderMode({ animate = false } = {}) {
  const active = singleWorkbenchActive();
  document.body.dataset.workbench = active ? "single" : "random";
  document.getElementById("singleWorkbenchControls").hidden = !active;
  document.getElementById("singlePreview").hidden = !active;
  document.querySelectorAll("[data-workbench]").forEach(button => { if (button.tagName !== "BUTTON") return; const selected = button.dataset.workbench === singleWorkbenchState.mode; button.setAttribute("aria-selected", String(selected)); button.tabIndex = selected ? 0 : -1; });
  singleWorkbenchRenderInput();
  document.querySelector(".panel-title h1").textContent = active ? "单图创作" : "生成设置";
  document.querySelector(".panel-title .kicker").textContent = active ? "ADVANCED WORKBENCH" : "COMPOSITION";
  if (active) ui.count.value = 1;
  ui.base_mode.disabled = active && singleWorkbenchState.generationMode === "img2img";
  singleWorkbenchRefreshLimits();
  updateGenerationAvailability();
  if (typeof singleWorkbenchLayout === "function") singleWorkbenchLayout();
  if (typeof singleGalleryMode === "function") singleGalleryMode(active);
  if (typeof sharedParameterVisibility === "function") sharedParameterVisibility();
  if (typeof mossRenderControls === "function") mossRenderControls();
  if (typeof promptAssistantRender === "function") promptAssistantRender();
  // Applying a draft renders once while restoring. Preserve the old indicator
  // until the final render knows whether this was a user switch or a restore.
  if (!singleWorkbenchState.restoring) {
    const previous = singleWorkbenchState.motionMode;
    const changed = previous !== singleWorkbenchState.mode;
    singleWorkbenchPositionIndicator({ immediate: previous === undefined || changed && !animate });
    if (changed && animate && typeof StudioMotion !== "undefined") {
      const workspace = document.querySelector(".workspace");
      if (workspace) StudioMotion.presence(workspace, true, {
        from: { opacity: .72 }, response: .24, damping: 1, restart: true, manageInert: false,
        render: values => { workspace.style.opacity = String(values.opacity); },
      });
    }
    singleWorkbenchState.motionMode = singleWorkbenchState.mode;
  }
}
function singleWorkbenchRefreshLimits() {
  if (typeof sharedParameterVisibility === "function") sharedParameterVisibility();
}

function singleWorkbenchSeeds() {
  if (document.getElementById("singleSeedMode").value !== "fixed") return null;
  const sample_seed = Number(document.getElementById("singleSampleSeed").value), prompt_seed = Number(singleWorkbenchState.promptSeed || 0);
  if (!Number.isSafeInteger(sample_seed) || sample_seed < 0 || sample_seed > 2 ** 50 || singleWorkbenchActive() && (!Number.isSafeInteger(prompt_seed) || prompt_seed < 0 || prompt_seed > 2147483647)) throw new Error("请输入有效的非负整数种子");
  return singleWorkbenchActive() ? { sample_seed, prompt_seed } : { sample_seed };
}
function singleWorkbenchInvalidatePrompt() {
  if (!singleWorkbenchActive()) return;
  singleWorkbenchState.promptRevision++;
  singleWorkbenchState.single.prompt_job_id = "";
  singleWorkbenchState.single.processed_prompt_override = null;
  singleWorkbenchState.promptJob = null;
  clearTimeout(singleWorkbenchState.promptPoll);
  if (document.getElementById("singleProcessPrompt")) document.getElementById("singleProcessPrompt").disabled = false;
  if (document.getElementById("singleCancelPrompt")) document.getElementById("singleCancelPrompt").hidden = true;
  if (document.getElementById("singlePromptJobStatus")) document.getElementById("singlePromptJobStatus").textContent = "输入已更改，请重新处理提示词。";
  singleWorkbenchRenderProcessed();
}
function singleWorkbenchRenderProcessed() {
  if (!document.getElementById("singleProcessedPrompt")) return;
  const value = singleWorkbenchState.single.processed_prompt_override;
  const text = value ?? singleWorkbenchState.promptJob?.result?.text;
  const visible = typeof text === "string";
  document.getElementById("singleProcessedField").hidden = !visible;
  document.getElementById("singleDiscardProcessed").hidden = !visible;
  document.getElementById("singleProcessedPrompt").value = text || "";
}
async function singleWorkbenchProcessPrompt() {
  const button = document.getElementById("singleProcessPrompt");
  button.disabled = true;
  document.getElementById("singleCancelPrompt").hidden = false;
  const revision = singleWorkbenchState.promptRevision;
  try {
    const settings = readSettings();
    delete settings.resource_replacements;
    const job = await request("/api/prompt-jobs", { method: "POST", body: JSON.stringify({ settings, force: true }) });
    if (revision !== singleWorkbenchState.promptRevision || !singleWorkbenchActive()) return;
    singleWorkbenchState.promptJob = job;
    singleWorkbenchState.single.prompt_job_id = job.id;
    singleWorkbenchState.single.processed_prompt_override = null;
    await singleWorkbenchPollPrompt(job.id);
  } catch (error) { if (revision !== singleWorkbenchState.promptRevision) return; document.getElementById("singlePromptJobStatus").textContent = error.message; button.disabled = false; document.getElementById("singleCancelPrompt").hidden = true; }
}
async function singleWorkbenchPollPrompt(id) {
  try {
    const job = await request(`/api/prompt-jobs/${encodeURIComponent(id)}`);
    if (singleWorkbenchState.single.prompt_job_id !== id) return;
    singleWorkbenchState.promptJob = job;
    const pending = ["queued", "running", "stopping"].includes(job.status);
    document.getElementById("singleProcessPrompt").disabled = pending;
    document.getElementById("singleCancelPrompt").hidden = !pending;
    document.getElementById("singlePromptJobStatus").textContent = job.error || ({ queued: "提示词任务排队中…", running: "正在处理提示词…", stopping: "正在取消处理…", completed: "处理完成，可以编辑结果后生成。", cancelled: "处理已取消", interrupted: "处理已中断", error: "提示词处理失败" }[job.status] || job.status);
    if (["queued", "running", "stopping"].includes(job.status)) singleWorkbenchState.promptPoll = setTimeout(() => singleWorkbenchPollPrompt(id), 1200);
    else { if (job.status !== "completed") singleWorkbenchState.single.prompt_job_id = ""; document.getElementById("singleProcessPrompt").disabled = false; document.getElementById("singleCancelPrompt").hidden = true; singleWorkbenchRenderProcessed(); schedulePersist(); }
  } catch (error) { if (singleWorkbenchState.single.prompt_job_id !== id) return; if (error.status === 404) { singleWorkbenchState.single.prompt_job_id = ""; singleWorkbenchState.promptJob = null; singleWorkbenchRenderProcessed(); schedulePersist(); } document.getElementById("singlePromptJobStatus").textContent = error.message; document.getElementById("singleProcessPrompt").disabled = false; }
}






function singleWorkbenchForgetManualSource(id) {
  delete singleWorkbenchState.manualPromptPreviews[id];
  if (singleWorkbenchState.manualUndoField === id) {
    singleWorkbenchState.manualUndoField = "";
    if (typeof clearNormalizationUndo === "function") clearNormalizationUndo();
  }
}
function singleWorkbenchRestoreManualSources(draft) {
  for (const id of ["single_positive_prompt", "singleNegative", "single_prefix", "single_suffix"]) {
    const entry = draft.manualPromptPreviews[id], target = document.getElementById(id);
    if (!target || typeof entry?.source !== "string" || entry.display !== target.value || entry.source === entry.display) continue;
    singleWorkbenchState.manualPromptPreviews[id] = { source: entry.source, display: entry.display };
    if (id === draft.manualUndoField) {
      const field = id === "singleNegative" ? "negative_prompt" : id;
      singleWorkbenchState.manualUndoField = id;
      setNormalizationUndo([{ field, before: entry.source, after: entry.display }], { [field]: target });
    }
  }
}
async function singleWorkbenchNormalizePrompt() {
  const target = singleWorkbenchState.promptTarget || document.getElementById("single_positive_prompt");
  const field = target.id === "singleNegative" ? "negative_prompt" : target.id;
  const context = promptNormalizationContext();
  try {
    const before = target.value;
    const preview = singleWorkbenchState.manualPromptPreviews[target.id];
    const source = preview?.display === before ? preview.source : before;
    const result = await normalizePromptFields({ [field]: before }, { recordUndo: false, elements: { [field]: target }, sources: { [field]: source } });
    if (!result.appliedFields.includes(field)) return;
    const changed = target.value !== before;
    if (target.value === source) singleWorkbenchForgetManualSource(target.id);
    else {
      singleWorkbenchState.manualPromptPreviews[target.id] = { source, display: target.value };
      if (changed && typeof setNormalizationUndo === "function") {
        singleWorkbenchState.manualUndoField = target.id;
        setNormalizationUndo([{ field, before: source, after: target.value }], { [field]: target });
      }
    }
    if (changed && target.id !== "singleNegative") singleWorkbenchInvalidatePrompt();
    const status = document.getElementById("singleNormalizationStatus");
    if (status) status.textContent = changed ? "已规范当前提示词框，可撤销。" : "当前提示词无需调整。";
    schedulePersist();
  } catch (error) {
    if (context !== promptNormalizationContext()) return;
    const status = document.getElementById("singleNormalizationStatus");
    if (status) status.textContent = `规范失败：${error.message}`;
    toast(error.message);
  }
}
function singleWorkbenchResources() {
  if (typeof sharedParameterResources === "function") sharedParameterResources();
  if (!singleWorkbenchState.ready) return;
  for (const [id, values] of [["single_dual_second_sampler_name", resources.samplers], ["single_dual_second_scheduler", resources.schedulers]]) {
    const input = document.getElementById(id), listId = `${id}_options`;
    let list = document.getElementById(listId);
    if (!list) { list = document.createElement("datalist"); list.id = listId; input.after(list); input.setAttribute("list", listId); }
    list.replaceChildren(...(values || []).map(value => new Option(value, value)));
  }
  if (typeof singleWorkbenchLayout === "function") singleWorkbenchLayout();
}
function singleWorkbenchFavoritesChanged(context) {
  if (typeof sharedFavoritesChanged === "function") sharedFavoritesChanged(context);
}
function singleWorkbenchHistory(data) {
  if (typeof singleGalleryRefresh === "function") return singleGalleryRefresh();
}
function singleWorkbenchBatch(batch) {
  if (typeof singleGalleryBatch === "function") singleGalleryBatch(batch);
}
function singleWorkbenchShowSettings() {
  const workspace = document.querySelector(".workspace");
  workspace.dataset.mobileView = "settings";
  document.querySelectorAll(".mobile-tabs button[data-mobile-view]").forEach(button => button.classList.toggle("active", button.dataset.mobileView === "settings"));
  const mode = singleWorkbenchState.mode;
  requestAnimationFrame(() => {
    if (singleWorkbenchState.mode !== mode || ui.detailDialog.open) return;
    const target = mode === "single" ? document.getElementById("single_positive_prompt") : ui.model_profile;
    target?.focus({ preventScroll: true });
    target?.scrollIntoView({ block: "center", behavior: "auto" });
  });
}
function singleWorkbenchBeginSettingsImport(record = null, intent = null, preferred = "") {
  const state = singleWorkbenchState;
  if (state.changingDraft || (intent && (state.ready === false || state.initializing || state.composing))) {
    toast("请等待草稿打开并完成当前输入后再载入。");
    return null;
  }
  const token = state.settingsImportRequest = (state.settingsImportRequest || 0) + 1;
  let session, reviewed = true;
  function protect(profile) {
    const mode = intent.mode;
    const target = () => ({
      session: mode === "single" ? state.sessions?.[profile] : state.randomDraft?.transport,
      draft: state.drafts?.[mode]?.[profile],
    });
    const active = mode === state.mode && profile === currentProfile();
    session = target().session;
    const dirty = active && (mode === "single"
      ? session?.differs?.(singleWorkbenchCapture())
      : state.randomDraft?.differs?.(profile, singleWorkbenchCapture()));
    return artworkEdits.protect(mode, target, dirty, message => confirm(message));
  }
  let guard = intent && preferred ? protect(preferred) : () => true;
  if (!guard) return null;
  return { token,
    mode: state.mode, profile: currentProfile(), settings: JSON.stringify(readSettings()),
    seed: document.getElementById("singleSampleSeed")?.value, seedMode: document.getElementById("singleSeedMode")?.value,
    // Only the offline normalizer can identify legacy models whose original
    // settings predate model_profile. Protect the actual selected profile.
    destination(normalized) {
      const profile = normalized.model_profile ?? (preferred || "anima");
      if (preferred && preferred !== profile) throw new Error("模型档案已变化，请重新打开作品。");
      if (intent && !preferred) guard = protect(profile);
      return guard && guard() ? profile : null;
    },
    // Focus events do not tell us about a save in another browser. Re-read
    // the destination after the last slow operation and before changing UI.
    refreshTarget() {
      // A later focus read may supersede this check before returning its own
      // result. A stale response is never permission to replace the editor.
      if (session?.head && !session.pending && !session.problem && session.refresh) {
        return session.refresh().then(result => { reviewed = result !== false; });
      }
    },
    targetCurrent: () => reviewed && guard && guard(), promptSeed: state.promptSeed, input: state.inputRequest,
    transfer: record && state.historyTransferRequest, artwork: record?.artwork_ref,
    detail: typeof detailContext !== "undefined" ? detailContext : null,
    record: typeof selectedRecord !== "undefined" && selectedRecord === record ? record : null };
}
function singleWorkbenchSettingsImportCurrent(owner, reportChange = false) {
  const current = owner && !singleWorkbenchState.changingDraft && !singleWorkbenchState.composing && owner.token === singleWorkbenchState.settingsImportRequest
    && owner.mode === singleWorkbenchState.mode && owner.profile === currentProfile()
    && owner.settings === JSON.stringify(readSettings())
    && owner.seed === document.getElementById("singleSampleSeed")?.value && owner.seedMode === document.getElementById("singleSeedMode")?.value
    && owner.promptSeed === singleWorkbenchState.promptSeed && owner.input === singleWorkbenchState.inputRequest
    && (!owner.record || (selectedRecord === owner.record && owner.artwork === selectedRecord.artwork_ref
      && owner.transfer === singleWorkbenchState.historyTransferRequest
      && (typeof detailContext === "undefined" || detailContext === owner.detail)));
  if (!current) return false;
  if (owner.targetCurrent()) return true;
  if (reportChange) toast("目标草稿已变化或无法核对，保留当前输入。请核对后重新载入。");
  return false;
}
function singleWorkbenchCommitHistory(intent) {
  const { sampleSeed, promptSeed } = intent;
  document.getElementById("singleSeedMode").value = sampleSeed === undefined ? "random" : "fixed";
  if (sampleSeed !== undefined) document.getElementById("singleSampleSeed").value = sampleSeed;
  if (promptSeed !== undefined) singleWorkbenchState.promptSeed = promptSeed;
  singleWorkbenchLayout();
  singleWorkbenchPersist({ replace: true });
  singleWorkbenchShowSettings();
}
async function singleWorkbenchRestoreHistory(record) {
  const source = typeof modelProfileDirectory !== "undefined" && modelProfileDirectory
    ? modelProfileDirectory.historySettings(record) : record.settings || {};
  const intent = artworkEdits.plan(record, "settings", source);
  const mode = intent.mode;
  const owner = singleWorkbenchBeginSettingsImport(record, intent, source.model_profile);
  if (!owner) return false;
  const selected = artworkEdits.settingsForEdit(source, intent, SECTIONS);
  const normalized = typeof canonicalizeWorkflowSettings === "function" ? await canonicalizeWorkflowSettings(selected) : selected;
  if (!singleWorkbenchSettingsImportCurrent(owner)) return false;
  const profile = owner.destination(normalized);
  if (!profile) return false;
  const refresh = owner.refreshTarget();
  if (refresh) await refresh;
  if (!singleWorkbenchSettingsImportCurrent(owner, true)) return false;
  const fallback = mode === "single" ? singleWorkbenchDefaultSettings(profile) : randomWorkbenchDefaultSettings(profile);
  const active = singleWorkbenchState.mode === mode && currentProfile() === profile;
  // The current DOM may be ahead of the debounced shared draft. Project the
  // inactive target only after collecting those choices, before history can
  // replace settings on the other profile.
  if (!active && mode === "random" && singleWorkbenchState.mode === "random" && singleWorkbenchState.randomDraft)
    singleWorkbenchPersist();
  const stored = singleWorkbenchState.drafts[mode]?.[profile];
  const target = active ? singleWorkbenchCapture() : mode === "random" && singleWorkbenchState.randomDraft
    ? singleWorkbenchState.randomDraft.entry(profile, stored || {settings:fallback}) : stored;
  const current = target?.settings || fallback;
  const poolDraft = profileStateFrom(current);
  const storedPools = target?.profileDrafts?.[profile];
  for (const key of ["modes", "counts", "fixed", "pools"]) {
    if (storedPools?.[key] !== undefined) poolDraft[key] = {...poolDraft[key], ...singleWorkbenchClone(storedPools[key])};
  }
  if (["krea2", "moss_image"].includes(profile) && (storedPools?.krea_cast || current.krea_cast)) poolDraft.krea_cast = singleWorkbenchClone(storedPools?.krea_cast || current.krea_cast);
  const settings = { ...singleWorkbenchClone(normalized),
    count: mode === "single" ? 1 : current.count ?? fallback.count,
    ...(poolDraft.krea_cast ? { krea_cast: singleWorkbenchClone(poolDraft.krea_cast) } : {}),
    pools: singleWorkbenchClone(poolDraft.pools),
  };
  for (const section of SECTIONS) {
    settings[`random_${section}`] = poolDraft.modes[section] === "pool";
    settings[`random_${section}_count`] = Number(poolDraft.counts[section] || 1);
    settings[`fixed_${section}`] = poolDraft.modes[section] === "fixed" ? poolDraft.fixed[section] || "" : "";
  }
  if (singleWorkbenchSwitch(mode, profile, { settings, poolDraft }) === false) return false;
  singleWorkbenchCommitHistory(intent);
  if (typeof toast === "function") toast(["已载入历史参数，保留生成数量和卡池配置", ...intent.notes].join("。"));
  return true;
}
function singleHistoryTriggerSnapshots(record, intent) {
  const saved = record.settings || {}, single = saved.single, runtime = record.single_runtime || {};
  if (intent.source !== "single" || !single) return {};
  const snapshots = {};
  const tokens = text => singleWorkbenchTriggerTokens(text).map(token => token.word);
  const base = typeof runtime.positive === "string" ? runtime.positive : null;
  for (const name of singleWorkbenchActivePipelines(saved)) {
    const files = singleLoraFiles(name === "primary" ? saved.loras : single.loras_secondary);
    let text = intent.encoders[name];
    if (!files.length || typeof text !== "string") continue;
    if (saved.model_profile === "moss_image" && saved.moss_layout?.items?.length) {
      try { text = JSON.parse(text).summary.caption; } catch { continue; }
      if (typeof text !== "string") continue;
    }
    // Recover only words present in the actual encoder text. Older versions
    // appended to the known body, or inserted into the tags ahead of unchanged prose.
    const actual = new Set(tokens(text).map(word => word.toLowerCase()));
    const listed = name === "primary" ? saved.lora_managed_triggers : single.secondary_managed_triggers;
    let words = (listed || []).filter(word => actual.has(word.toLowerCase()));
    if (!words.length && base !== null) {
      let tail;
      if (!base || text.startsWith(base + ", ") || text.startsWith(base + "\n")) tail = text.slice(base.length);
      else if (saved.model_profile === "anima") {
        const boundary = base.search(/\r?\n[ \t]*\r?\n/);
        const tags = boundary < 0 ? "" : base.slice(0, boundary);
        const prose = boundary < 0 ? "\n\n" + base : base.slice(boundary);
        if (text.endsWith(prose) && (!tags || text.startsWith(tags + ", "))) {
          tail = text.slice(tags.length, -prose.length);
        }
      }
      if (tail !== undefined) words = tokens(tail);
    }
    if ((words.length || text === base || Array.isArray(listed) && !listed.length)
        && words.length <= 256 && words.every(word => word.length <= 500)) snapshots[name] = { files, words };
  }
  return snapshots;
}

function singleHistoryEditablePrompt(record, intent) {
  const layout = artworkEdits.compiledLayout(record.settings, intent);
  if (!layout) return { text: intent.positive };
  return singleHistoryRestoreLayout(record.settings, record.settings.moss_layout, layout)
    .then(result => ({ ...result, text: typeof intent.body === "string" ? intent.body : result.text }));
}

async function singleHistoryRestoreLayout(saved, recordedLayout, layout) {
  const convert = (operation, source, caption) => request("/api/moss-layout/convert", { method: "POST", body: JSON.stringify({
    operation, layout: source, caption, width: saved.width, height: saved.height,
  }) });
  if (recordedLayout?.items?.length) {
    const expected = (await convert("export", recordedLayout, layout.summary.caption)).layout;
    const sortedKeys = (_, value) => value && typeof value === "object" && !Array.isArray(value)
      ? Object.fromEntries(Object.keys(value).sort().map(key => [key, value[key]])) : value;
    if (JSON.stringify(expected, sortedKeys) !== JSON.stringify(layout, sortedKeys)) {
      throw new Error("历史布局与最终提示词中的区域不一致，请先核对作品。");
    }
    return { text: layout.summary.caption, layout: recordedLayout };
  }
  const imported = await convert("import", layout);
  return { text: imported.caption, layout: imported.layout };
}

async function singleWorkbenchFromHistory(record, asImage = false) {
  if (!record) return;
  const token = singleWorkbenchState.historyTransferRequest = (singleWorkbenchState.historyTransferRequest || 0) + 1;
  singleWorkbenchState.historyTransferOwner = token;
  // A plain edit can supersede a pending image import. Its completion must
  // release the old button even if the user cancels this newer edit.
  const trigger = document.getElementById("useAsInputImage");
  singleWorkbenchState.historyTransferBusy = true;
  if (asImage && trigger) { trigger.disabled = true; trigger.setAttribute("aria-busy", "true"); }
  let owner;
  const current = () => token === singleWorkbenchState.historyTransferRequest && singleWorkbenchSettingsImportCurrent(owner);
  try {
    const source = typeof modelProfileDirectory !== "undefined" && modelProfileDirectory
      ? modelProfileDirectory.historySettings(record) : record.settings || {};
    const intent = artworkEdits.plan(record, asImage ? "reference" : "single", source);
    const input = asImage ? artworkLinks.asInput(record) : null;
    owner = singleWorkbenchBeginSettingsImport(record, intent, source.model_profile);
    if (!owner) return;
    record = { ...record, settings: source };
    const snapshots = singleHistoryTriggerSnapshots(record, intent);
    let editable = singleHistoryEditablePrompt(record, intent);
    if (editable?.then) editable = await editable;
    if (!current()) return;

    // Validate an independent editing copy. Stale input and prompt-job ids
    // do not belong to the final text or to a newly imported reference.
    const selected = artworkEdits.settingsForEdit(source, intent, SECTIONS);
    if (editable.layout) selected.moss_layout = editable.layout;
    record.settings = typeof canonicalizeWorkflowSettings === "function" ? await canonicalizeWorkflowSettings(selected) : selected;
    if (!current()) return;
    const profile = owner.destination(record.settings);
    if (!profile) return;
    let importedInput = null;
    if (input) {
      importedInput = await request("/api/input-images/from-history", { method: "POST", body: JSON.stringify(input) });
      if (!current()) return;
      artworkEdits.validateInput(importedInput);
    }
    const refresh = owner.refreshTarget();
    if (refresh) await refresh;
    if (!singleWorkbenchSettingsImportCurrent(owner, true)) return;
    const settings = singleWorkbenchMerge(singleWorkbenchDefaultSettings(profile), record.settings || {});
    settings.workbench = "single"; settings.count = 1; settings.generation_mode = "txt2img";
    settings.single = singleWorkbenchMerge(singleWorkbenchDefaultSettings(profile).single, record.settings?.workbench === "single" ? record.settings.single || {} : {});
    if (typeof adaptPostprocessSettings === "function") adaptPostprocessSettings(settings, record.settings || {}, "single");
    singleWorkbenchAdaptZeroNegative(settings, record.settings || {}, "single");
    const prefix = settings.single.prefix || "";
    const ownsPrefix = settings.single.lora_prefix_managed_triggers?.length && prefix &&
      (editable.text === prefix || editable.text.startsWith(prefix + ", ") || editable.text.startsWith(prefix + "\n"));
    settings.single.prefix = ownsPrefix ? prefix : ""; settings.single.suffix = "";
    settings.single.positive_prompt = ownsPrefix ? editable.text.slice(prefix.length).replace(/^(?:, |\n+)/, "") : editable.text;
    if (!ownsPrefix) settings.single.lora_prefix_managed_triggers = [];
    if (Object.keys(snapshots).length) settings.single.restored_lora_triggers = snapshots;
    settings.single.prompt_processing.expand.enabled = false; settings.single.prompt_processing.oc.enabled = false;
    settings.single.prompt_job_id = ""; settings.single.processed_prompt_override = null; settings.single.input_image_id = "";
    settings.negative_prompt = intent.negative;
    settings.lora_managed_triggers = [];
    if (singleWorkbenchSwitch("single", profile, { settings }) === false) return;
    if (typeof showPipelineUpgradeNotice === "function") showPipelineUpgradeNotice(record.settings);
    if (importedInput) singleWorkbenchSetInput(importedInput);
    if (typeof suppressDetailReturnFocus === "function") suppressDetailReturnFocus();
    closeImagePreview({ immediate: true, restoreFocus: false }); motionDialog(ui.detailDialog, false);
    singleWorkbenchCommitHistory(intent);
    if (typeof revealHistoryWorkbench === "function") revealHistoryWorkbench();
    toast([asImage ? "已送入单图工作台作为参考图" : "已载入最终提示词和生成参数", ...intent.notes].join("。"));
  } catch (error) {
    if (!owner || current()) toast(`${asImage ? "参考图导入" : "载入"}失败，当前草稿未更改。${error.message}`);
  } finally {
    if (token === singleWorkbenchState.historyTransferOwner) {
      singleWorkbenchState.historyTransferBusy = false;
      if (trigger) { trigger.disabled = Boolean(artworkLinks.unavailable(record)); trigger.removeAttribute("aria-busy"); }
    }
  }
}
async function singleWorkbenchApplyPreset(item, { isCurrent = () => true } = {}) {
  const owner = singleWorkbenchBeginSettingsImport();
  if (!owner) return false;
  const captured = JSON.parse(owner.settings);
  const replacements = captured.resource_replacements;
  delete captured.resource_replacements;
  // Generation deliberately disables legacy automatic AI jobs when serializing.
  // A style application must nevertheless retain the editor's actual config.
  const processing = owner.mode === "single" ? JSON.stringify(singleWorkbenchState.single.prompt_processing || {}) : null;
  if (processing !== null) captured.single.prompt_processing = JSON.parse(processing);
  const stillCurrent = () => isCurrent() && singleWorkbenchSettingsImportCurrent(owner)
    && (processing === null || processing === JSON.stringify(singleWorkbenchState.single.prompt_processing || {}));
  const profile = stylePresetItemProfile(item);
  if (profile !== currentProfile()) throw new Error("请先切换到预设所属模型");
  const resolved = await request(`/api/style-presets/${encodeURIComponent(item.id)}/resolve`, {
    method: "POST", body: JSON.stringify({ settings: captured, model_profile: profile }),
  });
  if (!stillCurrent()) return false;
  if (resolved.version_change) {
    const change = resolved.version_change;
    const accepted = await StylePresetManager.confirm({
      title: "应用预设的放大修复流程",
      message: `此预设携带放大修复，将生成流程从 v${change.from} 切换到 v${change.to}，以保留其修复效果。正文、AI 配置和设备设置保持当前值。`,
      confirmLabel: "应用预设",
    });
    if (!accepted || !stillCurrent()) return false;
  }
  if (!resolved.settings || resolved.settings.model_profile !== profile) throw new Error("预设解析结果无效");
  if (Array.isArray(replacements)) resolved.settings.resource_replacements = singleWorkbenchClone(replacements);
  const modes = typeof sharedSamplingDrafts === "function" ? sharedSamplingDrafts() : null;
  applySettings(resolved.settings, { preservePromptProcessing: true, preservePoolDraft: true });
  if (owner.mode === "random") {
    const fields = Object.fromEntries(["quality_prompt", "manual_artist", "extra_prompt", "negative_prompt"]
      .map(key => [key, ui[key].value]));
    void normalizePromptFields(fields).catch(error => toast(`预设提示词预览失败：${error.message}`));
  }
  if (typeof sharedSamplingRestoreDrafts === "function") sharedSamplingRestoreDrafts(modes);
  if (resolved.notice) toast(resolved.notice);
  return true;
}
async function initializeSingleWorkbench({ legacyRestored = false, independentProfiles, source, issues, restoreDrafts, databaseId,
  createSingleDraft, createRandomDraft, legacyOrigin, legacyEvidence, layoutVersions }) {
  singleWorkbenchState.initializing = true;
  // Bootstrap from the settings that were applied, not transient DOM values
  // while the shared controls are being built or moved into their workbench.
  const bootstrap = typeof pipelineContractState !== "undefined" && Object.keys(pipelineContractState.source).length
    ? { settings: singleWorkbenchClone(pipelineContractState.source), profileDrafts: singleWorkbenchClone(profileDrafts), seedMode: legacyRestored ? "random" : "fixed", seed: "0", promptSeed: 0, samplingModes: {} }
    : null;
  singleWorkbenchBuild();
  if (typeof initializeMossWorkbench === "function") initializeMossWorkbench(layoutVersions);
  const state = singleWorkbenchState;
  state.source = source;
  state.ready = true;
  if (typeof initializePromptAssistant === "function") initializePromptAssistant();
  if (legacyRestored) document.getElementById("singleSeedMode").value = "random";
  const saved = source.saved;
  if (!saved && independentProfiles) {
    // A rejected active profile cannot contribute any of its shared fields.
    state.drafts.random = singleWorkbenchLegacyDrafts({}, independentProfiles);
  } else if (!saved) {
    const legacy = bootstrap || singleWorkbenchCapture();
    if (legacyRestored && legacyEvidence?.editors) legacy.profileDrafts = legacyEvidence.editors;
    state.drafts.random = singleWorkbenchLegacyDrafts(legacy.settings, legacy.profileDrafts);
    state.drafts.random[currentProfile()] = legacy;
  }
  const restored = await restoreDrafts(saved?.drafts || state.drafts, {
    profileId: normalizeProfileId,
    migrate: copyPoolSettings,
    normalize: settings => canonicalizeWorkflowSettings(settings, AbortSignal.timeout(10000)),
  });
  state.drafts = restored.drafts;
  issues.push(...restored.issues);
  const openRandom = async () => {
    if (!createRandomDraft) return;
    const editor = state.randomDraft = createRandomDraft({request, databaseId, storage:() => localStorage,
      change:() => { if (!singleWorkbenchActive()) singleDraftStatus(); }});
    const origin = saved ? {key:WORKBENCH_DRAFT_KEY, version:1, savedAt:saved.savedAt} : legacyOrigin;
    const migrating = saved ? !saved.randomDatabase : legacyRestored || independentProfiles;
    try {
      if (!saved && migrating && restored.randomSources) {
        for (const [id, slot] of Object.entries(state.drafts.random)) {
          restored.randomSources[id] = id === currentProfile() && legacyRestored
            ? legacyEvidence?.settings ?? slot.settings : slot.profileDrafts?.[id]?.sourceSettings ?? {};
        }
      }
      await editor.open(migrating ? state.drafts.random : {}, origin, restored.randomSources);
      const head = editor.transport.head;
      state.randomDatabase = head.database_id;
      if (!saved?.randomDatabase || saved.randomDatabase === head.database_id) {
        state.localRandomPreviews = Object.fromEntries(Object.entries(state.drafts.random)
          .map(([id, entry]) => [id, entry.profileDrafts?.[id]?.promptPreviews]));
      }
      if (head.revision || saved?.randomDatabase && saved.randomDatabase !== head.database_id) state.drafts.random = {};
    } catch (error) {
      if (migrating) issues.push("随机稿 · " + error.message);
    }
  };
  const openingRandom = openRandom();
  if (createSingleDraft) {
    state.sessions = Object.create(null);
    await Promise.all(modelProfileDirectory.choices.map(async ({id}) => {
      const slot = state.sessions[id] = createSingleDraft({profile: id, request, databaseId, storage: () => localStorage,
        change: () => { if (singleWorkbenchActive() && id === currentProfile()) singleDraftStatus(); }});
      const local = state.drafts.single[id];
      try {
        const entry = await slot.open(saved?.singleDatabase ? undefined : local,
          {key: WORKBENCH_DRAFT_KEY, version: 1, savedAt: saved?.savedAt});
        state.singleDatabase = slot.head.database_id;
        if (entry) state.drafts.single[id] = {...entry, favoriteSource: local?.favoriteSource};
        else delete state.drafts.single[id];
      } catch (error) {
        if (local) issues.push(`单图 ${id} · ${error.message}`);
      }
    }));
  }
  await openingRandom;
  if (saved || independentProfiles || state.randomDraft) {
    let mode = "random", profile = currentProfile();
    if (saved) {
      try {
        profile = normalizeProfileId(saved.profile);
        mode = saved.mode;
      } catch (error) {
        // An invalid selection does not invalidate the default editor's own draft.
        issues.push(error.message);
      }
    }
    try {
      singleWorkbenchSwitch(mode, profile, { save: false });
      if (saved) ui.draftStatus.textContent = `已恢复草稿 ${formatSavedTime(saved.savedAt)}`;
    } catch (error) {
      issues.push(error.message);
      singleWorkbenchSwitch("random", defaults.model_profile, { save: false, settings: randomWorkbenchDefaultSettings(defaults.model_profile) });
    }
  } else singleWorkbenchRenderMode();
  if (issues.length) {
    // All profiles currently share one browser key. Never serialize fallback
    // settings over the original, including during switches and pagehide.
    pipelineContractState.persistenceBlocked = true;
    state.browserIssue = "原内容已保留，浏览器旧稿仅在本窗口可编辑。";
    ui.draftStatus.title = ui.draftStatus.textContent = `草稿恢复不完整，原内容已保留。编辑仅保留在本窗口。${issues.join("；")}`;
  }
  document.querySelectorAll("[data-workbench]").forEach(button => { if (button.tagName === "BUTTON") button.addEventListener("click", () => singleWorkbenchSwitch(button.dataset.workbench)); });
  document.getElementById("workbenchSwitch").addEventListener("keydown", event => { if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return; event.preventDefault(); const mode = ["ArrowLeft", "Home"].includes(event.key) ? "single" : "random"; singleWorkbenchSwitch(mode); document.querySelector(`#workbenchSwitch [data-workbench="${mode}"]`).focus({ preventScroll: true }); });
  if (typeof ResizeObserver !== "undefined") {
    state.switchObserver = new ResizeObserver(() => singleWorkbenchPositionIndicator({ immediate: true }));
    state.switchObserver.observe(document.getElementById("workbenchSwitch"));
  }
  document.querySelectorAll("[data-single-prompt]").forEach(element => {
    if (typeof SinglePoolText !== "undefined") SinglePoolText.bind(element);
    element.addEventListener("focus", () => state.promptTarget = element);
    element.addEventListener("input", () => {
      singleWorkbenchForgetManualSource(element.id);
      if (element.id !== "singleNegative") singleWorkbenchInvalidatePrompt();
    });
  });
  document.getElementById("single_prefix").addEventListener("input", singleWorkbenchForgetRemovedTriggers);
  for (const id of ["single_dual_upscale_method", "single_latent_upscale_method"]) document.getElementById(id).addEventListener("change", singleWorkbenchRefreshLimits);
  ui.settingsForm.addEventListener("change", () => singleWorkbenchLayout());
  document.getElementById("singleResetCompatibility").addEventListener("click", singleWorkbenchResetCompatibility);
  if (typeof initializeSharedParameters === "function") initializeSharedParameters();
  initializeSingleInput();
  ui.model_name.addEventListener("change", () => { if (singleWorkbenchActive() && state.inputBusy === "upload") singleWorkbenchCancelInput(); });
  document.getElementById("singleRollSeed").addEventListener("click", () => { document.getElementById("singleSampleSeed").value = crypto.getRandomValues(new Uint32Array(1))[0]; document.getElementById("singleSeedMode").value = "fixed"; singleWorkbenchLayout(); schedulePersist(); });
  initializeSharedFavorites();
  document.getElementById("singleNormalize").addEventListener("click", singleWorkbenchNormalizePrompt);
  for (const name of ["primary", "secondary"]) {
    document.getElementById("singleRestored-" + name).addEventListener("input", event => {
      const entry = singleWorkbenchState.single.restored_lora_triggers?.[name];
      if (!entry) return;
      const oldWords = entry.words;
      entry.words = singleWorkbenchTriggerTokens(event.target.value).map(token => token.word);
      if (name === "primary") {
        const keep = new Set(entry.words.map(triggerIdentity));
        const owned = new Set(singleWorkbenchState.single.lora_prefix_managed_triggers.map(triggerIdentity));
        const removed = new Set(oldWords.map(triggerIdentity).filter(word => owned.has(word) && !keep.has(word)));
        if (removed.size) {
          const prefix = document.getElementById("single_prefix");
          prefix.value = singleWorkbenchRemoveTriggerWords(prefix.value, removed);
          prefix.dispatchEvent(new Event("input", { bubbles: true }));
        }
      }
      singleWorkbenchInvalidatePrompt(); schedulePersist();
    });
  }
  document.getElementById("singleUseCurrentTriggers").addEventListener("click", () => {
    delete singleWorkbenchState.single.restored_lora_triggers;
    singleWorkbenchRenderRestoredTriggers();
    singleWorkbenchReconcileLoraTriggers(draft.loras.filter(item => item.enabled));
    singleWorkbenchInvalidatePrompt(); schedulePersist();
  });
  document.getElementById("singleManagePromptRules").addEventListener("click", openPromptRuleDialog);
  document.getElementById("singleUndoNormalization").addEventListener("click", undoPromptNormalization);
  if (!state.manualUndoField && typeof clearNormalizationUndo === "function") clearNormalizationUndo();
  document.getElementById("sendToSingle").addEventListener("click", () => singleWorkbenchFromHistory(selectedRecord));
  document.getElementById("useAsInputImage").addEventListener("click", () => singleWorkbenchFromHistory(selectedRecord, true));
  window.addEventListener("pagehide", singleWorkbenchPersist);
  singleWorkbenchResources();
  if (typeof initializeSingleGallery === "function") initializeSingleGallery();
  state.initializing = false;
  if (state.sessions) {
    ui.settingsForm.addEventListener("compositionstart", () => { state.composing = true; });
    ui.settingsForm.addEventListener("compositionend", () => { state.composing = false; schedulePersist(); });
    document.getElementById("reviewSingleDraft").addEventListener("click", reviewSingleDraft);
    document.getElementById("singleDraftDialog").addEventListener("cancel", event => {
      if (state.changingDraft) event.preventDefault();
    });
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && !state.changingDraft && !document.getElementById("singleDraftDialog").open) {
        const session = singleWorkbenchActive() ? state.sessions[currentProfile()] : state.randomDraft?.transport;
        void session?.refresh();
      }
    });
    singleDraftStatus();
  }
}
