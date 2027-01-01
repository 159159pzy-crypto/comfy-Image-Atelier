/* Shared parameter behavior; stored workbench and sampling-mode drafts remain independent. */
// Bind the native controls once per read. The storage model never reads the DOM,
// and readSettings() remains the payload for generation and history transfers.
function createNumericEditor(numbers) {
  const panel = document.getElementById("numericIssues");
  const loras = new WeakMap();
  let good = {}, edits = {}, message = "", marked = new Set();
  const samplingKey = key => ["seed", "steps", "cfg", "base_denoise"].includes(key) || key.startsWith("dual.");
  const sharedKey = key => key.startsWith("random_") || key === "krea_cast.people_count";
  function controls(settings) {
    const map = {};
    const add = (path, input) => {
      const field = typeof input === "string" ? document.getElementById(input) : input;
      if (field?.type === "number") map[path] = field;
    };
    const group = (prefix, ids) => {
      for (const [key,id] of Object.entries(ids)) add(prefix + "." + key, id);
    };
    const single = settings.workbench === "single", legacy = settings.pipeline_version === 2;
    for (const key of ["steps", "cfg", "base_denoise", "width", "height"]) add(key, ui[key]);
    add("seed", "singleSampleSeed");
    if (!single) {
      for (const key of ["count", "female_count", "male_count"]) add(key, ui[key]);
      if (settings.model_profile !== "krea2") for (const input of ui.dimensionList.querySelectorAll("[data-count]"))
        add("random_" + input.dataset.count + "_count", input);
      if (settings.model_profile !== "anima") add("krea_cast.people_count", "kreaCastPeopleCount");
    } else {
      for (const input of document.querySelectorAll("[data-single-path]")) add("single." + input.dataset.singlePath, input);
    }
    for (const key of RANDOM_DUAL_KEYS) {
      add("dual." + key, "random_dual_" + key);
      if (single) add("single.dual." + key, "random_dual_" + key);
    }
    for (const [stage,ids] of Object.entries(UPSCALER_CONTROL_IDS)) group("upscalers." + stage, ids);
    group(legacy ? "upscalers.latent.second_sampler" : "upscalers.post_sampler", POST_SAMPLER_IDS);
    if (settings.pipeline_version >= 4) group("upscalers.latent.sampler", LATENT_SAMPLER_IDS);
    group("upscalers.seedvr2.sampler", SEED_SAMPLER_IDS);
    for (const [name, ids] of Object.entries(SEED_TILE_IDS)) group("upscalers.seedvr2." + name, ids);
    for (const key of NVIDIA_DLSS_KEYS) add((legacy ? "upscalers.nvidia.dlss." : "upscalers.dlss.") + key, "nvidia_dlss_" + key);
    ui.loraList.querySelectorAll(".lora-strength").forEach((input,i) => add("loras." + i + ".strength", input));
    return map;
  }
  function display(values, fields) {
    for (const [key, raw] of Object.entries(values)) {
      const field = fields[key];
      if (field) field.value = raw;
      if (key.startsWith("loras.")) {
        const item = draft.loras[Number(key.split(".")[1])];
        if (item) loras.set(item, raw);
      }
    }
  }
  function restore(entry, profile) {
    const result = numbers.prepare(entry, profile);
    good = result.good;
    edits = result.edits;
    display(edits, controls(entry.settings));
  }
  function sample(snapshot, mode) {
    const raw = {};
    for (const key of ["steps", "cfg", "base_denoise"]) raw[key] = ui[key].value;
    raw.seed = document.getElementById("singleSampleSeed").value;
    for (const key of ["switch_step", "scale", "second_cfg"]) raw["dual." + key] = document.getElementById("random_dual_" + key).value;
    numbers.sampling(snapshot, currentProfile(), mode, raw, good, currentPipelineVersion());
  }
  function restoreMode(next) {
    for (const key of Object.keys(good)) if (samplingKey(key) || key.startsWith("single.dual.")) delete good[key];
    const values = numbers.prepare({settings:{...next, dual:next.dual ?? next.dualDisplay}, seed:next.seed}, currentProfile());
    Object.assign(good, values.good);
    display(next.numericEdits || {}, controls({workbench:singleWorkbenchState.mode}));
  }
  function label(key, field) {
    const [,stage] = key.split(".");
    const prefix = key.startsWith("upscalers.") ? RESOURCE_MODULE_LABELS[stage] : key.includes("dual.") ? "双采样" : "";
    const name = {count:"生成数量", seed:"图像种子", "krea_cast.people_count":"每张人数",
      "upscalers.pixel_hires.percent":"缩图比例", "hires.percent":"旧版高清比例",
      "second_sampler.steps":"旧版第二采样步数", "second_sampler.cfg":"旧版第二采样 CFG",
      "second_sampler.denoise":"旧版第二采样降噪"}[key] ||
      (key.startsWith("random_") && SECTION_META[key.split("_")[1]]?.label + "抽取数量") ||
      (key.startsWith("loras.") && "LoRA " + (Number(key.split(".")[1]) + 1) + " 强度") ||
      field?.getAttribute("aria-label") || field?.closest("label")?.querySelector("span")?.textContent.trim() || key;
    return (prefix ? prefix + " · " : "") + name;
  }
  function reveal(field, key) {
    if (field) {
      singleWorkbenchRevealField(field);
      const repair = field.closest(".repair-parameters.disabled");
      repair?.classList.add("numeric-repair");
      for (let p = field.parentElement; p; p = p.parentElement) {
        if (p.tagName === "DETAILS") p.open = true;
      }
      if (field.getClientRects().length) {
        if (field.disabled || repair) {
          field.disabled = false;
          field.addEventListener("blur", () => {
            repair?.classList.remove("numeric-repair");
            updateRepairControls();
            if (field.dataset.count) { renderDimensions(); renderKreaCast(); }
          }, {once:true});
        }
        field.focus();
        field.scrollIntoView({block:"center"});
        return;
      }
      repair?.classList.remove("numeric-repair");
    }
    // Some controls are intentionally absent from the compact layout.
    const input = document.createElement("input");
    input.type = "number"; input.step = "any"; input.value = edits[key];
    input.setAttribute("aria-label", label(key, field));
    input.addEventListener("blur", () => input.remove());
    input.addEventListener("input", () => {
      if (field) {
        field.value = input.value;
        field.dispatchEvent(new Event("input", {bubbles:true}));
      } else {
        edits[key] = input.value;
        updateGenerationAvailability();
        if (!(key in edits)) {
          numbers.correct(pipelineContractState.source, key, good[key]);
          numbers.correct({single:singleWorkbenchState.single}, key, good[key]);
        }
        schedulePersist();
      }
    });
    // Keep focus across re-rendering of the warning as the user types.
    panel.after(input);
    input.focus();
  }
  function render(issues, fields) {
    const errors = Object.keys(issues).filter((key,i,keys) =>
      !fields[key] || keys.find(item => fields[item] === fields[key]) === key);
    const next = new Set(errors.map(key => fields[key]).filter(Boolean));
    for (const field of marked) if (!next.has(field)) {
      field.removeAttribute("aria-invalid"); field.removeAttribute("aria-describedby");
    }
    for (const field of next) {
      field.setAttribute("aria-invalid","true"); field.setAttribute("aria-describedby","numericIssues");
    }
    const labels = errors.map(key => label(key, fields[key]) + " " +
      (edits[key] === "" ? "（空白）" : edits[key] + (key.endsWith(".percent") ? "%" : "")) + "，" + issues[key]);
    const text = labels.join("；");
    const changed = message !== text || [...next].some(field => !marked.has(field));
    marked = next;
    message = text;
    if (!changed) return;
    panel.hidden = !errors.length;
    panel.replaceChildren(...errors.map((key,i) => {
      const button = document.createElement("button");
      button.type = "button"; button.textContent = labels[i];
      button.addEventListener("click", () => reveal(fields[key], key));
      return button;
    }));
  }
  function capture(entry) {
    const settings = entry.settings, profile = settings.model_profile;
    const fields = controls(settings), raw = {};
    for (const [key, field] of Object.entries(fields)) {
      // A disabled count can still display a previous draft. Keep the current
      // choice unless this control owns an unfinished numeric edit.
      if (field.disabled && key.startsWith("random_") && field.value !== "" && field.validity.valid && !(key in edits)) continue;
      if (key === "krea_cast.people_count" && draft.krea_cast?.character_mode !== "pool" && !(key in edits)) continue;
      raw[key] = field.value;
    }
    // Preserve the inactive MOSS choice without applying its errors to the
    // other prompt source. The two choices have separate shared edit clocks.
    const cards = profile === "krea2" || profile === "moss_image" && settings.prompt_source === "krea_cards";
    const inactive = key => key.startsWith("random_") ? cards : key === "krea_cast.people_count" && !cards;
    for (const key of Object.keys(raw)) if (inactive(key)) delete raw[key];
    for (const [key, value] of Object.entries(edits)) {
      if (inactive(key) || !fields[key] && !key.startsWith("loras.")) (entry.numericEdits ??= {})[key] = value;
    }
    const result = numbers.prepare(entry, profile, raw, good);
    good = result.good; edits = result.edits;
    const peer = entry.profileDrafts?.[profile];
    if (peer) {
      for (const key of ["steps", "cfg", "dual", "upscalers", "loras"]) peer[key] = structuredClone(settings[key]);
      for (const axis of SECTIONS) if (peer.counts && settings["random_" + axis + "_count"] !== undefined)
        peer.counts[axis] = settings["random_" + axis + "_count"];
      if (settings.krea_cast && peer.krea_cast) peer.krea_cast.people_count = settings.krea_cast.people_count;
    }
    for (const key of Object.keys(result.issues)) if (inactive(key)) delete result.issues[key];
    render(result.issues, fields);
    return Boolean(message);
  }
  return {
    recover:numbers.recover, recoverPending:numbers.recoverPending, restore, capture, sample, restoreMode,
    get message() { return message; },
    edit:key => edits[key],
    forgetPool(id) {
      const key = "random_" + id + "_count";
      delete good[key]; delete edits[key];
    },
    lora:item => loras.get(item),
    rememberLora:(item, raw) => loras.set(item, raw),
    invalid(settings) {
      if (singleWorkbenchState.restoring || !singleWorkbenchState.ready) return false;
      return capture({settings, seed:document.getElementById("singleSampleSeed").value});
    },
    reset(keepPools) {
      good = {};
      edits = keepPools ? Object.fromEntries(Object.entries(edits).filter(([key]) => sharedKey(key))) : {};
      render({}, {});
    },
  };
}

const RANDOM_DUAL_KEYS = ["switch_step", "scale", "second_cfg", "second_sampler_name", "second_scheduler", "upscale_method", "model_format", "half_precision"];
const NVIDIA_DLSS_KEYS = ["style", "intensity", "local_tone", "local_struct", "output_mix"];
const sharedParameterState = { latent: { model_format: "Wan 2.1", half_precision: true }, dual: {}, dualLegacy: false, dualInitial: null, krea_variance: {}, dlss: {}, modes: {}, activeMode: null, applying: false };
function sharedKreaDefaults() {
  return { enabled: false, randomize_percent: 50, auto_strength_factor: 1, strength: 20, noise_insert: "noise on beginning steps", steps_switchover_percent: 25, mask_starts_at: "beginning", mask_percent: 0, noise_distribution: "uniform", granularity: "values" };
}
function sharedKreaFromSettings(settings = {}) {
  const saved = settings.krea_variance || (settings.workbench === "single" ? settings.single?.krea_variance : null);
  return { ...sharedKreaDefaults(), ...(saved || { enabled: settings.workbench !== "single" && settings.model_profile === "krea2" }) };
}
function randomDualDefaults() {
  // Historical partial snapshots keep their original second-pass settings.
  return { switch_step: 15, scale: 1, second_cfg: 8, second_sampler_name: "euler", second_scheduler: "simple", upscale_method: "sesqui", model_format: "Wan 2.1", half_precision: true };
}
function sharedSamplingDefaults(mode = "normal", profile = typeof currentProfile === "function" ? currentProfile() : "anima") {
  const bound = typeof profileConfig === "function" ? profileConfig(profile) : {};
  const settings = typeof profileSettingsDefaults === "function" ? profileSettingsDefaults(profile) : {};
  const sampling = { ...settings, ...bound.defaults };
  return { steps: sampling.steps, cfg: sampling.cfg, sampler_name: sampling.sampler_name, scheduler: sampling.scheduler,
    base_denoise: settings.base_denoise ?? 1, krea_variance: { ...sharedKreaDefaults(), ...settings.krea_variance },
    dual: { ...randomDualDefaults(), ...settings.dual, ...bound.dual_defaults }, seedMode: "fixed", seed: "0" };
}
function sharedUpscalerDefaults(profile, settings) {
  const bound = typeof profileConfig === "function" ? profileConfig(profile) : {};
  const upscalers = normalizeUpscalers(settings, null, profile, 5);
  Object.assign(upscalers.post_sampler, bound.post_sampler_defaults);
  Object.assign(upscalers.latent.sampler, bound.latent_sampler_defaults);
  Object.assign(upscalers.face_refine, bound.face_refine_defaults);
  return upscalers;
}
function randomDualFromSettings(settings = {}) {
  const explicit = settings.workbench === "single" ? settings.single?.dual : settings.dual;
  if (explicit && typeof explicit === "object") return Object.fromEntries(RANDOM_DUAL_KEYS.map(key => [key, explicit[key] ?? randomDualDefaults()[key]]));
  return { ...randomDualDefaults(), switch_step: 15, scale: settings.upscalers?.latent?.scale_by ?? 1.5,
    second_cfg: settings.cfg ?? 4, second_sampler_name: settings.sampler_name || "er_sde",
    second_scheduler: settings.scheduler || "simple", upscale_method: settings.upscalers?.latent?.upscale_method || "bilinear",
    model_format: settings.upscalers?.latent?.model_format || "Wan 2.1", half_precision: settings.upscalers?.latent?.half_precision ?? true };
}
function randomWorkbenchDefaultSettings(profile = "anima") {
  const settings = JSON.parse(JSON.stringify(profileSettingsDefaults(profile)));
  const upscalers = sharedUpscalerDefaults(profile, settings.upscalers);
  Object.assign(upscalers.latent, { upscale_method: profile === "moss_image" ? "bicubic" : "sesqui",
    model_format: profile === "moss_image" ? "Flux2" : "Wan 2.1", half_precision: true, scale_by: 1.5 });
  const mode = settings.base_mode === "dual_sampler" ? "dual_sampler" : "normal";
  const sampling = sharedSamplingDefaults(mode, profile);
  delete sampling.seedMode; delete sampling.seed;
  if (["krea2", "moss_image"].includes(profile) && typeof kreaCastSettings === "function") {
    settings.krea_cast = kreaCastSettings();
    settings.krea_cast.enabled = profile === "krea2";
  }
  return { ...settings, ...sampling, pipeline_version: 5, base_mode: mode, model_profile: profile, workbench: "random", upscalers };
}
function sharedLatentFormat(value, fallback = "Wan 2.1") {
  return String(value || "").startsWith("legacy:") ? fallback : value || fallback;
}
function sharedLatentMethodChoice(element, method, format) {
  if (!element) return;
  for (const option of [...(element.options || [])]) if (option.value.startsWith("legacy:")) option.remove();
  const value = method && method !== "sesqui" ? `legacy:${method}` : format || "Wan 2.1";
  ensureSelectValue(element, value);
  if (value.startsWith("legacy:")) {
    const option = [...(element.options || [])].find(item => item.value === value);
    if (option) { option.textContent = typeof currentProfile === "function" && currentProfile() === "moss_image" ? `插值：${method}` : `旧算法：${method}`; if (option.dataset) delete option.dataset.missing; }
  }
}
function setRandomDualControls(settings) {
  const values = randomDualFromSettings(settings);
  sharedParameterState.dualLegacy = settings.workbench !== "single" && settings.dual == null;
  sharedParameterState.dual = { ...values };
  for (const key of RANDOM_DUAL_KEYS) {
    const element = document.getElementById(`random_dual_${key}`);
    if (!element) continue;
    if (element.type === "checkbox") element.checked = Boolean(values[key]);
    else if (element.tagName === "SELECT") ensureSelectValue(element, String(values[key]));
    else element.value = values[key];
  }
  sharedLatentMethodChoice(document.getElementById("random_dual_model_format"), values.upscale_method, values.model_format);
  sharedParameterState.dualInitial = JSON.stringify(readRandomDualControls());
}
function readRandomDualControls() {
  return Object.fromEntries(RANDOM_DUAL_KEYS.map(key => {
    const element = document.getElementById(`random_dual_${key}`);
    if (key === "model_format") return [key, sharedLatentFormat(element?.value, sharedParameterState.dual.model_format || "Wan 2.1")];
    return [key, element ? (element.type === "checkbox" ? element.checked : element.type === "number" ? Number(element.value) : element.value) : sharedParameterState.dual[key] ?? randomDualDefaults()[key]];
  }));
}
function readRandomDualSettings() {
  const values = readRandomDualControls();
  if (sharedParameterState.dualLegacy && JSON.stringify(values) === sharedParameterState.dualInitial) return null;
  return values;
}
function refreshInheritedDualControls() {
  if (!sharedParameterState.dualLegacy || readRandomDualSettings() !== null) return;
  setRandomDualControls({ dual: null, cfg: Number(ui.cfg.value), sampler_name: ui.sampler_name.value, scheduler: ui.scheduler.value,
    upscalers: { latent: { scale_by: Number(ui.latent_upscale_scale.value), upscale_method: ui.latent_upscale_method.value,
      ...sharedParameterState.latent } } });
}
function sharedParametersApply(settings, raw = settings) {
  sharedParameterState.applying = true;
  sharedParameterState.krea_variance = sharedKreaFromSettings({ ...raw, model_profile: settings.model_profile });
  if (ui.krea_variance_enabled) ui.krea_variance_enabled.checked = Boolean(sharedParameterState.krea_variance.enabled);
  if (ui.base_denoise) ui.base_denoise.value = settings.base_denoise ?? 1;
  const latent = raw?.workbench === "single" ? { ...settings.upscalers?.latent, ...raw.single?.latent } : settings.upscalers?.latent;
  if (latent) {
    sharedParameterState.latent = { model_format: latent.model_format || "Wan 2.1", half_precision: latent.half_precision ?? true };
    ensureSelectValue(ui.latent_upscale_method, latent.upscale_method || "sesqui");
    ensureSelectValue(ui.latent_model_format, sharedParameterState.latent.model_format);
  }
  sharedParameterState.dlss = { ...defaultUpscalers().dlss, ...(raw?.single?.dlss || {}), ...(raw?.upscalers?.nvidia?.dlss || {}), ...(settings.upscalers?.dlss || {}) };
  delete sharedParameterState.dlss.enabled;
  for (const key of NVIDIA_DLSS_KEYS) setControl(`nvidia_dlss_${key}`, sharedParameterState.dlss[key]);
  sharedParameterState.activeMode = settings.base_mode || "normal";
  sharedParameterState.modes = {};
  sharedParameterState.applying = false;
}
function sharedSamplingCapture() {
  const snapshot = { steps: Number(ui.steps.value), cfg: Number(ui.cfg.value), sampler_name: ui.sampler_name.value, scheduler: ui.scheduler.value,
    base_denoise: Number(ui.base_denoise?.value ?? 1), krea_variance: { ...sharedParameterState.krea_variance, enabled: Boolean(ui.krea_variance_enabled?.checked) },
    dual: readRandomDualSettings(), dualDisplay: readRandomDualControls(), seedMode: document.getElementById("singleSeedMode")?.value || "fixed", seed: document.getElementById("singleSampleSeed")?.value || "0" };
  if (typeof draftNumbers !== "undefined") draftNumbers?.sample(snapshot, sharedParameterState.activeMode);
  return snapshot;
}
function sharedSamplingDrafts() {
  if (sharedParameterState.activeMode) sharedParameterState.modes[sharedParameterState.activeMode] = sharedSamplingCapture();
  return JSON.parse(JSON.stringify(sharedParameterState.modes));
}
function sharedSamplingRestoreDrafts(modes) {
  sharedParameterState.modes = JSON.parse(JSON.stringify(modes || {}));
  sharedParameterState.activeMode = ui.base_mode.value;
  sharedParameterState.modes[ui.base_mode.value] = sharedSamplingCapture();
}
function sharedSamplingModeChanged() {
  const mode = ui.base_mode.value;
  if (sharedParameterState.applying || mode === sharedParameterState.activeMode) return;
  if (sharedParameterState.activeMode) sharedParameterState.modes[sharedParameterState.activeMode] = sharedSamplingCapture();
  const next = sharedParameterState.modes[mode] || sharedSamplingDefaults(mode);
  for (const key of ["steps", "cfg", "sampler_name", "scheduler", "base_denoise"]) setControl(key, next[key]);
  sharedParameterState.krea_variance = { ...sharedKreaDefaults(), ...next.krea_variance };
  setControl("krea_variance_enabled", sharedParameterState.krea_variance.enabled);
  setRandomDualControls({ dual: next.dual ?? next.dualDisplay });
  if (next.dual == null && next.dualDisplay) sharedParameterState.dualLegacy = true;
  const seedMode = document.getElementById("singleSeedMode"), seed = document.getElementById("singleSampleSeed");
  if (seedMode) seedMode.value = next.seedMode || "fixed";
  if (seed) seed.value = next.seed ?? "0";
  sharedParameterState.activeMode = mode;
  if (typeof draftNumbers !== "undefined") draftNumbers?.restoreMode(next);
  sharedParameterVisibility(); updateRepairControls(); schedulePersist();
}
function sharedParameterVisibility() {
  const dual = ui.base_mode.value === "dual_sampler";
  const single = typeof singleWorkbenchActive === "function" && singleWorkbenchActive();
  const img2img = single && typeof singleWorkbenchState !== "undefined" && singleWorkbenchState.generationMode === "img2img";
  const panel = document.getElementById("randomDualSection");
  if (panel) {
    panel.hidden = !dual;
    for (const field of panel.querySelectorAll("input, select")) field.disabled = !dual;
    const scale = document.getElementById("random_dual_scale");
    const sesqui = document.getElementById("random_dual_upscale_method").value === "sesqui";
    scale.min = "1"; scale.max = sesqui ? "2" : "8";
    document.getElementById("random_dual_switch_step").max = String(Math.max(0, Number(ui.steps.value) - 1));
  }
  const modeTitle = document.getElementById("baseSamplingTitle");
  if (modeTitle) modeTitle.textContent = dual ? "双采样" : "底图";
  const order = dual ? ["steps", "random_dual_switch_step", "random_dual_scale", "random_dual_model_format", "singleSeedControls", "cfg", "sampler_name", "scheduler", "krea_variance_enabled", "baseZeroNegativeControls", "random_dual_second_cfg", "random_dual_second_sampler_name", "random_dual_second_scheduler"]
    : ["steps", "cfg", "sampler_name", "scheduler", "base_denoise", "singleSeedControls", "krea_variance_enabled", "baseZeroNegativeControls"];
  for (const [index, id] of order.entries()) {
    const node = document.getElementById(id);
    const field = ["singleSeedControls", "baseZeroNegativeControls"].includes(id) ? node : node?.closest?.("label");
    if (field?.style) field.style.order = String(index);
  }
  for (const [id, title] of [["steps", dual ? "第一轮步数" : "步数"], ["cfg", dual ? "CFG 1" : "CFG"], ["sampler_name", dual ? "采样器 1" : "采样器"], ["scheduler", dual ? "调度器 1" : "调度器"]]) {
    const label = ui[id]?.closest?.("label")?.querySelector("span"); if (label) label.textContent = title;
  }
  const dualFormat = document.getElementById("random_dual_model_format");
  const dualFormatLabel = dualFormat?.closest?.("label")?.querySelector("span");
  if (dualFormatLabel) dualFormatLabel.textContent = typeof currentProfile === "function" && currentProfile() === "moss_image" ? "中间放大方式" : String(dualFormat.value).startsWith("legacy:") ? "旧放大算法" : "潜空间格式";
  const dualHint = document.getElementById("dualSamplingHint");
  if (dualHint) {
    dualHint.hidden = !dual;
    const stepsText = String(ui.steps.value).trim();
    const startText = String(document.getElementById("random_dual_switch_step")?.value ?? "").trim();
    const steps = Number(stepsText), start = Number(startText);
    const valid = stepsText !== "" && startText !== "" && Number.isInteger(steps) && steps >= 1 && steps <= 150
      && Number.isInteger(start) && start >= 0 && start < steps;
    dualHint.textContent = valid
      ? `第一轮 0→${steps}；第二轮 ${start}→${steps}；计划 ${steps}＋${steps - start}＝${steps * 2 - start} 步。`
      : "请填写有效步数；第二轮起始步须小于第一轮步数。";
  }
  const kreaToggle = ui.krea_variance_enabled;
  if (kreaToggle && typeof currentProfile === "function") {
    const supported = currentProfile() === "krea2";
    kreaToggle.disabled = !supported && !kreaToggle.checked;
    kreaToggle.title = supported ? "" : "仅适用于 Krea 2";
    const label = kreaToggle.closest?.("label"); if (label) label.title = kreaToggle.title;
  }
  const denoise = ui.base_denoise?.closest?.("label"); if (denoise) denoise.hidden = dual || img2img;
  if (ui.base_denoise) ui.base_denoise.disabled = dual || img2img;
  const inputDenoise = document.getElementById("single_denoise");
  if (inputDenoise) inputDenoise.disabled = !img2img || dual;
  const method = ui.latent_upscale_method.value;
  const sesqui = method === "sesqui";
  const schema = typeof resources !== "undefined" ? resources.node_inputs?.[sesqui ? "SesquiLatentUpscale" : "LatentUpscaleBy"] : null;
  const bounds = schema?.[sesqui ? "scale" : "scale_by"]?.[1] || {};
  ui.latent_upscale_scale.min = String(bounds.min ?? (sesqui ? 1 : .01));
  ui.latent_upscale_scale.max = String(bounds.max ?? (sesqui ? 2 : 8));
  ui.latent_upscale_scale.title = `倍率范围 ${ui.latent_upscale_scale.min}–${ui.latent_upscale_scale.max}`;
  if (ui.latentModelFormatField) ui.latentModelFormatField.hidden = !sesqui;
  if (ui.latent_model_format) ui.latent_model_format.disabled = !ui.latent_upscale_enabled?.checked || !sesqui;
  const seedMode = document.getElementById("singleSeedMode"), seed = document.getElementById("singleSampleSeed");
  if (seedMode) seedMode.disabled = false;
  if (seed) seed.disabled = seedMode?.value !== "fixed";
  const roll = document.getElementById("singleRollSeed"); if (roll) roll.disabled = false;
  const seedHint = document.getElementById("sampleSeedHint"); if (seedHint) seedHint.hidden = single;
}
function sharedParameterResources() {
  for (const [key, choices] of [["second_sampler_name", resources.samplers], ["second_scheduler", resources.schedulers]]) {
    const element = document.getElementById(`random_dual_${key}`);
    if (element) populateResourceSelect(element, choices || [], element.value, "资源暂不可用");
  }
  const schema = resources.node_inputs?.SesquiLatentUpscale || {};
  const formatSpec = schema.model_format;
  for (const id of ["latent_model_format", "random_dual_model_format"]) {
    const element = document.getElementById(id);
    if (!element) continue;
    if (formatSpec) applyNodeInputControl(element, formatSpec);
    else {
      const selected = element.value || "Wan 2.1";
      populateSelect(element, ["SDXL", "Flux", "Flux2", "Ideogram 4", "Wan 2.1"], selected);
    }
    if (id === "random_dual_model_format") sharedLatentMethodChoice(element, document.getElementById("random_dual_upscale_method")?.value, sharedParameterState.dual.model_format);
    if (typeof currentProfile === "function" && currentProfile() === "moss_image") {
      const selected = element.value;
      const dual = id === "random_dual_model_format";
      const canUseSesqui = !formatSpec || (formatSpec[0] || []).includes("Flux2");
      const choices = dual ? [new Option("双三次插值", "legacy:bicubic")] : [];
      if (canUseSesqui) choices.push(new Option("Flux2 · Sesqui", "Flux2"));
      if (dual && selected.startsWith("legacy:") && selected !== "legacy:bicubic") choices.push(new Option(selected.slice(7), selected));
      element.replaceChildren(...choices);
      if (choices.some(option => option.value === selected)) element.value = selected;
    }
  }
  const dlss = resources.node_inputs?.DLSS5NeuralRender || {};
  for (const key of NVIDIA_DLSS_KEYS) applyNodeInputControl(ui[`nvidia_dlss_${key}`], dlss[key]);
}
function sharedParameterResourceIssues(settings) {
  const issues = [];
  if (settings.krea_variance?.enabled && settings.model_profile && settings.model_profile !== "krea2") issues.push("K2 多样性增强仅适用于 Krea 2，请关闭该选项");
  if (typeof resourcesLoaded === "undefined" || !resourcesLoaded) return issues;
  const version = Number(settings.pipeline_version ?? 2);
  const post = normalizeUpscalers(settings.upscalers, null, settings.model_profile || "anima", version);
  if (version === 2) { post.pixel_hires.enabled = false; post.post_sampler.enabled = post.latent.enabled && post.latent.second_sampler.enabled; }
  const available = Array.isArray(resources.node_types) && resources.node_types.length ? new Set(resources.node_types) : null;
  const requireNodes = (enabled, label, names) => { if (enabled && available) for (const name of names) if (!available.has(name)) issues.push(`${label}节点不可用：${name}`); };
  if (settings.model_profile === "moss_image") {
    requireNodes(true, "MOSS", ["SkipLayerGuidanceDiTSimple"]);
    requireNodes(settings.generation_mode !== "img2img", "MOSS 文生图", ["EmptyFlux2LatentImage"]);
    requireNodes(settings.spectrum_enabled, "Spectrum 加速", ["SpectrumMOSSImageAdaptive"]);
    if (settings.width % 16 || settings.height % 16) issues.push("MOSS 的宽高需要是 16 的倍数");
  }
  requireNodes(post.pixel_hires?.enabled, "像素高清", ["UpscaleModelLoader", "ImageUpscaleWithModel", ...(version >= 5 || !post.post_sampler?.enabled ? ["ImageScaleBy"] : [])]);
  requireNodes(post.nvidia?.enabled, "N 卡 VSR", ["RTXVideoSuperResolution"]);
  requireNodes(post.dlss?.enabled, "DLSS", ["DLSS5NeuralRender"]);
  requireNodes(post.post_sampler?.enabled, "整图后采样", ["KSampler"]);
  if (version >= 4 && post.latent?.enabled) {
    requireNodes(true, "潜空间放大", [post.latent.upscale_method === "sesqui" ? "SesquiLatentUpscale" : "LatentUpscaleBy", "KSampler"]);
    if (!(resources.samplers || []).includes(post.latent.sampler?.sampler_name)) issues.push(`潜空间采样器不可用：${post.latent.sampler?.sampler_name || "未选择"}`);
    if (!(resources.schedulers || []).includes(post.latent.sampler?.scheduler)) issues.push(`潜空间调度器不可用：${post.latent.sampler?.scheduler || "未选择"}`);
  }
  if (post.pixel_hires?.enabled && !(resources.upscale_models || []).includes(post.pixel_hires.model_name)) issues.push(`像素高清模型不可用：${post.pixel_hires.model_name || "未选择"}`);
  if (post.post_sampler?.enabled) {
    if (!(resources.samplers || []).includes(post.post_sampler.sampler_name)) issues.push(`整图后采样器不可用：${post.post_sampler.sampler_name}`);
    if (!(resources.schedulers || []).includes(post.post_sampler.scheduler)) issues.push(`整图后采样调度器不可用：${post.post_sampler.scheduler}`);
  }
  const face = settings.upscalers?.face_refine;
  if (face?.enabled) {
    const schema = resources.node_inputs?.ForbiddenVisionFaceProcessorIntegrated || {};
    const choices = (spec, fallback) => Array.isArray(spec?.[0]) ? spec[0] : fallback;
    if (!choices(schema.sampler, resources.samplers || []).includes(face.sampler)) issues.push(`脸部采样器不可用：${face.sampler}`);
    if (!choices(schema.scheduler, resources.schedulers || []).includes(face.scheduler)) issues.push(`脸部调度器不可用：${face.scheduler}`);
  }
  return issues;
}
function adaptPostprocessSettings(settings, source, targetWorkbench) {
  const sourceSingle = source?.workbench === "single";
  settings.base_denoise = source?.base_denoise ?? settings.base_denoise ?? 1;
  settings.krea_variance = sharedKreaFromSettings(source);
  if (targetWorkbench === "single" && !sourceSingle) {
    const latent = source?.upscalers?.latent;
    if (latent) Object.assign(settings.single.latent, { upscale_method: latent.upscale_method || "bilinear", model_format: latent.model_format || "Wan 2.1", half_precision: latent.half_precision ?? true });
    Object.assign(settings.single.dual, randomDualFromSettings(source));
  } else if (targetWorkbench === "random" && sourceSingle) {
    if (source.single?.latent) {
      settings.upscalers ||= {};
      settings.upscalers.latent = { ...settings.upscalers.latent, ...Object.fromEntries(["upscale_method", "model_format", "half_precision"].filter(key => source.single.latent[key] !== undefined).map(key => [key, source.single.latent[key]])) };
    }
    settings.dual = randomDualFromSettings(source);
  }
  if (source?.single?.dlss && !source?.upscalers?.nvidia?.dlss) {
    settings.upscalers ||= {}; settings.upscalers.nvidia ||= {};
    settings.upscalers.nvidia.dlss = { ...source.single.dlss }; delete settings.upscalers.nvidia.dlss.enabled;
  }
  const profile = source?.model_profile || settings.model_profile || "anima";
  // Cross-workbench editing changes the editor, not the pipeline contract.
  settings.upscalers = normalizeUpscalers(settings.upscalers || source?.upscalers, null, profile, 5);
  settings.pipeline_version = Number(source?.pipeline_version ?? 2);
  if (settings.pipeline_version < 4 && !source?.upscalers?.latent?.sampler) delete settings.upscalers.latent.sampler;
  if (targetWorkbench === "random" && !sourceSingle) settings.dual = source?.dual == null ? null : clone(source.dual);
  return settings;
}
function initializeSharedParameters() {
  const seed = document.getElementById("singleSeedControls"), base = document.getElementById("baseSamplingFields");
  if (seed && base) base.append(seed);
  ui.base_mode.addEventListener("change", sharedSamplingModeChanged);
  ui.krea_variance_enabled?.addEventListener("change", () => { sharedParameterVisibility(); updateRepairControls(); schedulePersist(); });
  for (const key of RANDOM_DUAL_KEYS) document.getElementById(`random_dual_${key}`)?.addEventListener("change", () => { sharedParameterState.dualLegacy = false; sharedParameterVisibility(); schedulePersist(); });
  document.getElementById("random_dual_switch_step")?.addEventListener("input", sharedParameterVisibility);
  for (const [id, target] of [["random_dual_model_format", "random_dual_upscale_method"]]) document.getElementById(id)?.addEventListener("change", () => {
    const selected = document.getElementById(id).value;
    ensureSelectValue(document.getElementById(target), selected.startsWith("legacy:") ? selected.slice(7) : "sesqui");
    if (!selected.startsWith("legacy:")) {
      if (target === "latent_upscale_method") sharedParameterState.latent.model_format = selected;
      else sharedParameterState.dual.model_format = selected;
    }
    sharedParameterVisibility(); schedulePersist();
  });
  ui.latent_model_format?.addEventListener("change", () => {
    sharedParameterState.latent.model_format = ui.latent_model_format.value;
    schedulePersist();
  });
  ui.steps.addEventListener("input", () => { sharedParameterVisibility(); });
  sharedParameterResources(); sharedParameterVisibility();
}
