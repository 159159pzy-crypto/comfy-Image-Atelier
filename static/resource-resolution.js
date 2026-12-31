/* Resource choices and generation readiness share the server's effective settings. */
const resourceResolutionState = { serial: 0, inventory: 0, timer: null, key: "", pending: null, result: null, notices: new Set(), defaults: new Set() };
const RESOURCE_MODULE_LABELS = { base: "底图", base_dual: "双采样器", pixel_hires: "像素高清", latent: "潜空间放大", post_sampler: "整图后采样", face_refine: "脸部细化", seedvr2: "SeedVR2", nvidia: "N 卡 VSR", dlss: "DLSS", loras: "LoRA", connection: "连接" };
const RESOURCE_CONTROL_PATHS = { model_name: "model_name", clip_name: "clip_name", vae_name: "vae_name", "upscalers.pixel_hires.model_name": "pixel_hires_model_name", "upscalers.seedvr2.model_name": "seedvr2_model_name", "upscalers.seedvr2.vae_name": "seedvr2_vae_name", "upscalers.face_refine.upscaler_model": "face_upscaler_model" };
function resourceResolutionKey(settings) {
  const post = JSON.parse(JSON.stringify(settings.upscalers || {}));
  for (const key of ["face_positive_prompt", "face_negative_prompt"]) if (post.face_refine) delete post.face_refine[key];
  const single = settings.single || {};
  const relevant = Object.fromEntries(["workbench", "model_profile", "pipeline_version", "base_mode", "generation_mode",
    "model_name", "clip_name", "vae_name", "clip_type", "sampler_name", "scheduler", "steps", "cfg", "base_denoise",
    "zero_negative", "dual", "krea_variance", "loras", "moss_variant", "spectrum_enabled"].map(key => [key, settings[key]]));
  if (settings.model_profile === "moss_image") relevant.layout = Boolean(settings.moss_layout?.items?.length);
  if (resourceResolutionState.defaults.size) relevant.default_fields = [...resourceResolutionState.defaults];
  relevant.upscalers = post;
  relevant.single = Object.fromEntries(["normal_pipeline", "face_pipeline", "dual", "latent", "loras_secondary", "input_image_id",
    "vae_encode", "vae_decode", "zero_negative", "secondary_zero_negative", "weight_dtype", "denoise"].map(key => [key, single[key]]));
  return `${resourceResolutionState.inventory}:${JSON.stringify(relevant)}`;
}
function invalidateResourceResolution() {
  clearTimeout(resourceResolutionState.timer);
  resourceResolutionState.controller?.abort();
  resourceResolutionState.serial++;
  resourceResolutionState.inventory++;
  resourceResolutionState.key = "";
  resourceResolutionState.pending = null;
  resourceResolutionState.result = null;
}
function resourceCatalogChoices(role, fallback = []) {
  if (!Array.isArray(resources.resource_catalog)) return fallback;
  const priority = item => item.manual_conflict ? 2 : item.source === "manual" && !item.automatic_roles?.includes(role) ? 1 : 0;
  return resources.resource_catalog.filter(item => item.status === "recognized" && item.roles?.includes(role))
    .sort((a, b) => priority(a) - priority(b)).map(item => item.name);
}
function catalogSelection(current, choices, kind) {
  // A filtered list can hide an exact path and expose a different file with the same basename.
  const normalize = path => String(path || "").replaceAll("\\", "/").toLowerCase();
  const catalog = resources.resource_catalog?.filter(row => row.kind === kind) || [];
  const exact = catalog.find(row => normalize(row.name) === normalize(current));
  if (exact) return exact.name;
  if (catalog.length && current) {
    const matches = catalog.filter(row => normalize(row.name).split("/").pop() === normalize(current));
    return matches.length === 1 ? matches[0].name : current;
  }
  return resolveInventoryPath(current, choices);
}
function populateCompatibleResources() {
  const profile = currentProfile();
  for (const [id, role, fallback, label] of [
    ["clip_name", `${profile}.clip`, resources.clips || [], "文本编码器"],
    ["vae_name", `${profile}.vae`, resources.vaes || [], "VAE"],
    ["seedvr2_model_name", "seedvr2.model", resources.seedvr2_models || [], "SeedVR2 模型"],
    ["seedvr2_vae_name", "seedvr2.vae", resources.seedvr2_vaes || [], "SeedVR2 VAE"],
    ["pixel_hires_model_name", "upscale", resources.upscale_models || [], "像素放大模型"],
  ]) {
    if (!ui[id]) continue;
    const choices = resourceCatalogChoices(role, fallback);
    const kind = role === "upscale" ? "upscale_models" : role.split(".").pop() + "s";
    populateResourceSelect(ui[id], choices, catalogSelection(ui[id].value, choices, kind), `没有可用${label}`);
  }
  if (ui.face_upscaler_model && Array.isArray(resources.resource_catalog)) {
    const spec = resources.node_inputs?.ForbiddenVisionFaceProcessorIntegrated?.upscaler_model;
    const builtins = (Array.isArray(spec?.[0]) ? spec[0] : []).filter(name => String(name).startsWith("Fast "));
    const choices = [...new Set([...builtins, ...resourceCatalogChoices("upscale")])];
    populateResourceSelect(ui.face_upscaler_model, choices, ui.face_upscaler_model.value, "没有可用脸部放大方式");
  }
}
function resourceModuleEnabled(module, settings) {
  if (["base", "connection", "loras"].includes(module)) return true;
  if (module === "base_dual") return settings.base_mode === "dual_sampler";
  const post = settings.upscalers || {}, version = Number(settings.pipeline_version ?? 2);
  if (module === "post_sampler" && version === 2) return Boolean(post.latent?.enabled && post.latent?.second_sampler?.enabled);
  if (module === "dlss" && version === 2) return Boolean(post.nvidia?.enabled);
  if (module === "pixel_hires" && version === 2) return false;
  return Boolean(post[module]?.enabled);
}
function resourceWarningTarget(module) {
  if (module === "base" || module === "connection") return ui.resourceWarning;
  const id = `resourceIssue_${module}`;
  let target = document.getElementById(id);
  if (target) return target;
  const stage = { face_refine: "face" }[module] || module;
  const parent = module === "base_dual" ? document.getElementById("randomDualSection")
    : module === "loras" ? ui.loraList?.parentElement : document.querySelector(`.sampling-stage-${stage}`);
  if (!parent) return ui.resourceWarning;
  target = document.createElement("div");
  target.id = id; target.className = "resource-warning module-resource-warning";
  target.setAttribute("role", "status"); target.hidden = true;
  parent.append(target);
  return target;
}
function renderResourceResolution(settings = readSettings()) {
  const state = resourceResolutionState;
  const result = state.key === resourceResolutionKey(settings) ? state.result : null;
  const issues = result?.issues || (resourceError ? [{ module: "connection", message: resourceError }] : []);
  const grouped = new Map();
  for (const module of Object.keys(RESOURCE_MODULE_LABELS)) {
    const target = resourceWarningTarget(module);
    if (target) grouped.set(target, []);
  }
  for (const issue of issues) {
    const module = issue.module || "base";
    if (!resourceModuleEnabled(module, settings)) continue;
    const target = resourceWarningTarget(module);
    if (target) { if (!grouped.has(target)) grouped.set(target, []); grouped.get(target).push(issue.message || `${RESOURCE_MODULE_LABELS[module] || module}资源不可用`); }
  }
  for (const [target, messages] of grouped) {
    target.hidden = messages.length === 0;
    target.textContent = [...new Set(messages)].join("；");
  }
  for (const issue of issues) {
    const control = ui[RESOURCE_CONTROL_PATHS[issue.field]];
    if (!control || !issue.name || !issue.kind || !resourceModuleEnabled(issue.module || "base", settings)) continue;
    const target = resourceWarningTarget(issue.module || "base");
    if (!target) continue;
    const action = (label, run) => {
      const button = document.createElement("button");
      button.type = "button"; button.className = "button ghost compact"; button.textContent = label;
      button.addEventListener("click", () => {
        if (state.result === result && state.key === resourceResolutionKey(readSettings())) run();
      });
      target.append(button);
    };
    const choice = issue.code === "explicit_choice_required" ? issue.name : issue.suggestion;
    if (choice) action((issue.code === "explicit_choice_required" ? "主动选择 " : "改用 ") + choice, () => {
      clearDraftResourceReplacement(RESOURCE_CONTROL_PATHS[issue.field]);
      ensureSelectValue(control, choice);
      control.dispatchEvent(new Event("change", { bubbles: true }));
      scheduleResourceResolution({ immediate: true });
    });
    if (issue.code !== "missing_model") action("重新指定用途", async () => {
      ui.ownershipKind.value = issue.kind;
      ui.ownershipSearch.value = issue.name;
      motionDialog(ui.resourceOwnershipDialog, true);
      await loadResourceOwnership();
      ui.ownershipList.querySelector("select")?.focus();
    });
  }
}
function resourceResolutionIssues(settings) {
  if (!resourcesLoaded || resourceInventoryProfile !== currentProfile()) return [resourceError || "正在读取模型资源"];
  const state = resourceResolutionState;
  if (state.key !== resourceResolutionKey(settings) || !state.result) return ["正在检查本次生成资源…"];
  const messages = (state.result.issues || []).filter(issue => resourceModuleEnabled(issue.module || "base", settings)).map(issue => issue.message || "生成资源不可用");
  if (!state.result.ready && !messages.length) messages.push("当前生成资源不可用，请刷新资源清单");
  return [...new Set(messages)];
}
function physicalResourceReplacements(replacements = []) {
  return replacements.filter(item => !["path_normalized", "verified_move"].includes(item.reason));
}
function resourceSelectionChanged(resolution) {
  return typeof resolution?.resourceChanged === "boolean" ? resolution.resourceChanged : physicalResourceReplacements(resolution?.replacements || []).length > 0;
}
function resourceReplacementText(replacements = []) {
  return physicalResourceReplacements(replacements).map(item =>
    `${RESOURCE_MODULE_LABELS[item.module] || "模型"}：${replacementDescription(item)}`).join("；");
}
function notifyResourceReplacements(replacements, settings) {
  const fresh = physicalResourceReplacements(replacements).filter(item => {
    const key = JSON.stringify([settings.workbench || "random", settings.model_profile, item.field, item.from, item.to]);
    if (resourceResolutionState.notices.has(key)) return false;
    resourceResolutionState.notices.add(key); return true;
  });
  if (fresh.length) toast(`已选择兼容模型：${resourceReplacementText(fresh)}`);
}
function mergeResourceReplacements(previous = [], changes = []) {
  const records = new Map(previous.map(item => [item.field, { ...item }]));
  for (const item of changes) {
    const prior = records.get(item.field);
    const merged = { ...item, from: prior?.from ?? item.from };
    if (item.reason === "path_normalized" && prior && prior.reason !== "path_normalized") {
      if (prior.reason) merged.reason = prior.reason;
      else delete merged.reason; // Older drafts without a reason still describe real replacements.
    }
    records.set(item.field, merged);
  }
  return [...records.values()].filter(item => item.from !== item.to || item.reason === "fingerprint_changed");
}
function clearDraftResourceReplacement(controlId) {
  const field = Object.keys(RESOURCE_CONTROL_PATHS).find(path => RESOURCE_CONTROL_PATHS[path] === controlId);
  resourceResolutionState.defaults.delete(field);
  if (!field || typeof pipelineContractState === "undefined") return;
  pipelineContractState.source.resource_replacements = (pipelineContractState.source.resource_replacements || []).filter(item => item.field !== field);
}
function beginResourceSelection(fresh) {
  resourceResolutionState.defaults = new Set(fresh ? Object.keys(RESOURCE_CONTROL_PATHS) : []);
}
function resourceResolutionRequestSettings(settings) {
  const result = { ...settings };
  delete result.resource_replacements;
  return result;
}
function requestResourceResolution(settings, signal) {
  const body = { settings: resourceResolutionRequestSettings(settings) };
  if (resourceResolutionState.defaults.size) body.default_fields = [...resourceResolutionState.defaults];
  return request("/api/resources/resolve", { method: "POST", body: JSON.stringify(body), signal });
}
function applyResourceReplacements(result, settings) {
  for (const item of result.resources || []) resourceResolutionState.defaults.delete(item.field);
  const replacements = (result.replacements || []).filter(item => resourceModuleEnabled(item.module || "base", settings));
  for (const item of replacements) {
    const id = RESOURCE_CONTROL_PATHS[item.field];
    if (id && ui[id]) ensureSelectValue(ui[id], item.to);
    if (item.field === "clip_type" && typeof pipelineContractState !== "undefined") pipelineContractState.source.clip_type = item.to;
  }
  if (replacements.length) {
    if (typeof pipelineContractState !== "undefined") pipelineContractState.source.resource_replacements = mergeResourceReplacements(settings.resource_replacements, replacements);
    if (typeof singleWorkbenchState !== "undefined" && singleWorkbenchActive()) {
      for (const key of ["clip_name", "vae_name"]) singleWorkbenchState.resourceValues[key] = ui[key]?.value || settings[key] || "";
      const clipType = replacements.find(item => item.field === "clip_type");
      if (clipType) singleWorkbenchState.resourceValues.clip_type = clipType.to;
    }
    saveCurrentProfileDraft();
    schedulePersist();
    notifyResourceReplacements(replacements, settings);
  }
}
function scheduleResourceResolution({ immediate = false } = {}) {
  const state = resourceResolutionState;
  const settings = readSettings();
  if (typeof draftNumbers !== "undefined" && draftNumbers?.invalid(settings)) {
    clearTimeout(state.timer);
    state.controller?.abort();
    state.serial++;
    state.key = ""; state.result = null; state.pending = null;
    renderResourceResolution(settings);
    return;
  }
  if (!resourcesLoaded || resourceInventoryProfile !== currentProfile()) { renderResourceResolution(); return; }
  const key = resourceResolutionKey(settings);
  if (key === state.key && (state.result || state.pending)) { renderResourceResolution(settings); return; }
  clearTimeout(state.timer);
  state.controller?.abort();
  state.serial++;
  state.key = key; state.result = null; state.pending = null;
  renderResourceResolution(settings);
  const serial = state.serial;
  const run = async () => {
    if (serial !== state.serial) return;
    state.controller = new AbortController();
    const pending = requestResourceResolution(settings, state.controller.signal);
    state.pending = pending;
    try {
      const result = await pending;
      if (serial !== state.serial || key !== resourceResolutionKey(readSettings())) return;
      applyResourceReplacements(result, settings);
      state.key = resourceResolutionKey(readSettings());
      state.result = result;
    } catch (error) {
      if (serial !== state.serial || key !== resourceResolutionKey(readSettings())) return;
      state.result = { ready: false, issues: [{ module: "connection", message: `资源检查失败：${error.message}` }] };
    } finally {
      if (serial === state.serial) {
        state.pending = null;
        renderResourceResolution();
        updateGenerationAvailability();
      }
    }
  };
  if (immediate) void run(); else state.timer = setTimeout(run, 160);
}
async function resolveSubmissionResources(settings) {
  const key = resourceResolutionKey(settings), generation = resourceResolutionState.inventory;
  const result = await requestResourceResolution(settings);
  if (generation !== resourceResolutionState.inventory) throw new Error("生成资源已变化，请重新核对后提交");
  if (!(typeof draftNumbers !== "undefined" && draftNumbers?.message) && key === resourceResolutionKey(readSettings())) {
    applyResourceReplacements(result, settings);
    resourceResolutionState.key = resourceResolutionKey(readSettings());
    resourceResolutionState.result = result;
    renderResourceResolution();
  }
  if (!result.ready) throw new Error((result.issues || []).map(item => item.message).join("；") || "当前生成资源不可用");
  return { ...withAuthoredPromptFields(result.effective_settings, settings), resource_replacements: mergeResourceReplacements(settings.resource_replacements, result.replacements)
    .filter(item => resourceModuleEnabled(item.module || "base", settings)) };
}
function acceptSubmittedResourceResolution(state, submittedSettings, submittedKey) {
  const resolution = state.resource_resolution;
  if (!resolution?.replacements?.length) return false;
  const current = readSettings();
  if (typeof draftNumbers !== "undefined" && draftNumbers?.message || submittedKey !== resourceResolutionKey(current)) {
    notifyResourceReplacements(resolution.replacements, submittedSettings);
    return false;
  }
  // Admission may choose a newer fallback than the editor's preflight did.
  // Retire older checks and update only resources in the matching draft.
  clearTimeout(resourceResolutionState.timer);
  resourceResolutionState.serial++;
  resourceResolutionState.pending = null;
  applyResourceReplacements(resolution, current);
  resourceResolutionState.key = resourceResolutionKey(readSettings());
  resourceResolutionState.result = { ...resolution, effective_settings: readSettings(), issues: [], ready: true };
  renderResourceResolution();
  return true;
}
function replacementDescription(item) {
  if (item.reason !== "fingerprint_changed") return `${item.from || "未选择"} → ${item.to}`;
  const shorten = value => String(value || "").split(":").pop().slice(0, 12);
  return `${item.to}（同名文件已变化，文件指纹 ${shorten(item.from_fingerprint)} → ${shorten(item.to_fingerprint)}）`;
}

function auxiliaryChangesAccepted(review) {
  const group = ui.variantDrawer.querySelector("[data-resource-review]");
  if (!group || group.hidden || group.review !== review || !review?.changes?.length) return false;
  const checks = [...group.querySelectorAll('input[type="checkbox"]')];
  return checks.length === review.changes.length && checks.every(input => input.checked);
}

function renderAuxiliaryReview(review) {
  const group = ui.variantDrawer?.querySelector?.("[data-resource-review]");
  if (!group) {
    if (review) ui.confirmVariant.disabled = true;
    return;
  }
  group.replaceChildren();
  group.review = review;
  group.hidden = !review;
  if (!review) return;
  const eligible = !ui.confirmVariant.disabled;
  ui.confirmVariant.disabled = true;
  const title = document.createElement("legend");
  title.textContent = "逐项确认本次要使用的辅助资源";
  group.append(title);
  for (const change of review.changes) {
    const input = document.createElement("input");
    input.type = "checkbox";
    input.addEventListener("change", () => {
      if (group.review !== review || regenerationOptions?.modes?.settings_reroll?.confirmation !== review) return;
      ui.confirmVariant.disabled = submitInFlight || !eligible || !auxiliaryChangesAccepted(review);
    });
    const label = document.createElement("label");
    const field = { clip_name: "文本编码器", vae_name: "VAE", clip_type: "编码器类型" }[change.field]
      || RESOURCE_MODULE_LABELS[change.module] || "辅助资源";
    label.append(input, `${field} · ${replacementDescription(change)}`);
    group.append(label);
  }
}

function renderHistoricalResourceChanges(element, mode) {
  const resolution = regenerationOptions?.modes?.[mode];
  if (!resolution || !element) return;
  const details = [];
  for (const change of resolution.replacements || []) {
    if (change.reason === "verified_move") {
      details.push(`已按内容核实原主模型的新位置：${change.from} → ${change.to}`);
    }
  }
  if (resourceSelectionChanged(resolution)) {
    const changes = physicalResourceReplacements(resolution.replacements || []);
    const text = resourceReplacementText(changes);
    details.push(mode === "settings_reroll" && resolution.available
      ? resolution.confirmation ? "原主模型已核实。请在下方核对每项变化。" : "需要确认辅助资源的变化：" + text
      : "原资源不可用，请载入设置后核对：" + text);
  }
  if (resolution.available === false) details.push("可载入设置继续编辑，不会立即生图。");
  if (!details.length) return;
  const note = document.createElement("span");
  note.className = "resource-replacement-note";
  note.textContent = details.join("。");
  element.append(note);
}
function updateHistoricalResourceLabels() {
  ui.confirmReplay.textContent = "按原种子重跑";
  const title = document.getElementById("replayDrawerTitle");
  if (title) title.textContent = "按原种子重跑";
  const description = ui.replayDrawer?.querySelector("p");
  if (description) description.textContent = "核对原主模型，沿用最终提示词、原设置和双种子。图生图沿用原参考图。另存为新作品，结果可能受节点版本等因素影响。";
  for (const [mode, label] of [
    ["prompt_variant", "沿用原提示词和提示词种子，只换图像种子"],
    ["content_redraw", "只改变勾选的内容，保留其余片段和负面提示词"],
    ["settings_reroll", "保留原主模型和选择规则，用当前词库和绑定重新抽取"],
  ]) {
    const text = ui.variantModes?.querySelector(`input[value="${mode}"]`)?.closest("label")?.querySelector("small");
    if (text) text.textContent = label;
  }
}
function resourceResolutionRecordMarkup(record) {
  const resolution = record.bound_resources?.resource_resolution;
  if (!resourceSelectionChanged(resolution)) return "";
  const replacements = physicalResourceReplacements(resolution?.replacements || []);
  if (!replacements.length) return "";
  const items = replacements.map(item => `<li><strong>${escapeHtml(RESOURCE_MODULE_LABELS[item.module] || "模型")}</strong>：${escapeHtml(replacementDescription(item))}</li>`).join("");
  return `<details class="lora-runtime-details resource-runtime-details"><summary>本张实际使用的替代模型</summary><ul>${items}</ul><small>任务入队时已固定模型；本记录保留实际使用的资源。</small></details>`;
}
function resourceUsageRoles(kind) {
  return { models: [["anima.model", "Anima 主模型"], ["krea2.model", "Krea 2 主模型"], ["moss_image.sft", "MOSS-Image SFT"], ["moss_image.base", "MOSS-Image Base"], ["seedvr2.model", "SeedVR2 模型"]],
    clips: [["anima.clip", "Anima 文本编码器"], ["krea2.clip", "Krea 2 文本编码器"], ["moss_image.clip", "MOSS-Image 文本编码器"]],
    vaes: [["anima.vae", "Anima"], ["krea2.vae", "Krea 2"], ["moss_image.vae", "MOSS-Image"], ["seedvr2.vae", "SeedVR2"]],
    loras: [["anima.lora", "Anima"], ["krea2.lora", "Krea 2"], ["moss_image.lora", "MOSS-Image"]],
    upscale_models: [["upscale", "像素 / 脸部放大模型"]] }[kind] || [];
}
function reviewResourceUsage(item, roles, carry = false) {
  const target = { kind: item.kind, name: item.name, fingerprint: item.fingerprint || "" };
  if (item.usage_token) target.usage_token = item.usage_token;
  if (roles === null) return target;
  const conflict = roles.some(role => item.conflicting_roles?.includes(role));
  if (conflict && !confirm("所选用途与文件结构冲突，可能无法加载。\n" + item.name +
      "\n保存后仍需主动选择此资源。此设置不能证明它是历史作品使用的原件。仍要保存吗？")) return null;
  return { ...target, roles, ...(conflict ? { confirm_conflict: true } : {}), ...(carry ? { carry: true } : {}) };
}
function renderResourceUsageItem(item, onSave = saveResourceUsage, draftValue) {
  const row = document.createElement("article"); row.className = "ownership-row";
  const copy = document.createElement("div"); copy.className = "ownership-row-copy";
  const name = document.createElement("strong"); name.textContent = item.name.replaceAll("\\", "/").split("/").pop();
  const path = document.createElement("small"); path.textContent = item.name; path.title = item.name;
  const reason = document.createElement("small"); reason.className = "ownership-reason";
  const roleLabels = new Map(resourceUsageRoles(item.kind));
  const formatRoles = roles => roles.map(role => role === "moss_image.model" ? "MOSS-Image 主模型" : roleLabels.get(role) || role).join("、");
  const automatic = item.automatic_roles || item.roles || [];
  const architecture = { flux2_vae: "FLUX.2 VAE", wan21_vae: "Wan 2.1 VAE", seedvr2_vae: "SeedVR2 VAE",
    moss_image: "MOSS-Image", anima: "Anima", krea2: "Krea 2", seedvr2: "SeedVR2",
    qwen35_9b: "Qwen3.5 9B", qwen3vl_4b: "Qwen3-VL 4B", qwen3_06b: "Qwen3 0.6B" }[item.architecture] || item.architecture || "未确定";
  reason.textContent = `架构：${architecture} · 自动兼容用途：${formatRoles(automatic) || "未确定"}`;
  copy.append(name, path, reason);
  if (["models", "loras"].includes(item.kind)) {
    const index = document.createElement("small");
    const indexed = item.manager_available === false || item.status === "ambiguous" ? null : item.manager_indexed;
    index.textContent = "加载器已列出 · " + (indexed === true ? "插件已收录"
      : indexed === false ? "插件未收录" : "插件收录情况未确认");
    copy.append(index);
  }
  const evidence = document.createElement("small");
  const sources = { header: "文件头", "local-header": "本地文件头", "header-metadata": "文件头元数据",
    rgthree: "rgthree 元数据", file: "本地文件", "lora-manager": "LoRA Manager",
    "manifest-sha256": "官方 SHA-256", loader: "加载器", inventory: "加载清单" };
  const source = item.automatic_source || item.source;
  evidence.textContent = [...new Set([sources[source] || source, ...(item.evidence || []), item.message,
    item.automatic_reason || item.classification_reason].filter(Boolean))].join(" · ");
  if (evidence.textContent) copy.append(evidence);
  if (item.can_assign && (!item.fingerprint || item.fingerprint.startsWith("sha256:"))) {
    const note = document.createElement("small");
    note.textContent = "暂时无法核实文件身份。用途按当前环境和加载名称保存，不能证明文件未更换。";
    copy.append(note);
  }
  if (item.manual_conflict || item.review_roles) {
    const note = document.createElement("small");
    note.textContent = item.manual_conflict ? "与文件结构冲突，仅供主动选择，实际加载可能失败。" : "文件结构与旧用途冲突，请重新确认。";
    copy.append(note);
  }
  const manual = Array.isArray(item.manual_roles);
  if (manual || !item.can_assign || item.variant_assignment_only) {
    const status = document.createElement("small");
    status.textContent = manual ? `手动用途：${formatRoles(item.manual_roles) || "排除全部用途"}`
      : item.status === "invalid" ? "文件无效" : ["incompatible", "unsupported"].includes(item.status) ? "与当前支持的架构不兼容"
      : item.variant_assignment_only ? "请确认 Base 或 SFT 变体" : item.classification_reason || "当前无法核验文件身份";
    copy.append(status);
  }
  row.append(copy);
  const actions = document.createElement("div"); actions.className = "ownership-metadata";
  const submit = (roles, carry = false) => {
    const payload = reviewResourceUsage(item, roles, carry);
    if (payload) void onSave(item, roles, row, payload);
  };
  if (item.can_assign) {
    const select = document.createElement("select"); select.setAttribute("aria-label", `${name.textContent} 的用途`);
    const conflicts = new Set(item.conflicting_roles || []);
    const allowed = new Set([...(item.assignable_roles || []), ...conflicts]);
    const roles = resourceUsageRoles(item.kind).filter(([value]) => allowed.has(value));
    const option = (value, label) => new Option(label + (value.split(",").some(role => conflicts.has(role)) ? "（结构冲突）" : ""), value);
    select.append(new Option("选择用途", ""), ...roles.map(([value, label]) => option(value, label)));
    if (allowed.has("anima.vae") && allowed.has("krea2.vae")) select.append(option("anima.vae,krea2.vae", "Anima / Krea 2 共用"));
    select.append(new Option("排除全部用途", "exclude"));
    select.value = manual ? [...item.manual_roles].sort().join(",") || "exclude" : "";
    if (draftValue !== undefined && [...select.options].some(option => option.value === draftValue)) select.value = draftValue;
    const save = document.createElement("button"); save.type = "button"; save.className = "button ghost compact"; save.textContent = "保存用途";
    const sync = () => { save.disabled = !select.value || !(item.fingerprint || item.usage_token); };
    sync(); select.addEventListener("change", sync);
    save.addEventListener("click", () => submit(select.value === "exclude" ? [] : select.value.split(",")));
    actions.append(select, save);
    if (item.carry_usage && item.usage_token) {
      const carry = document.createElement("button"); carry.type = "button"; carry.className = "button ghost compact";
      carry.textContent = (item.carry_usage.same_environment ? "沿用旧文件用途" : "沿用其他环境用途")
        + " · " + (formatRoles(item.carry_usage.roles) || "排除全部用途");
      carry.addEventListener("click", () => submit(item.carry_usage.roles, true));
      actions.append(carry);
    }
  }
  if (manual) {
    const remove = document.createElement("button"); remove.type = "button"; remove.className = "button ghost compact"; remove.textContent = "恢复自动识别";
    remove.addEventListener("click", () => submit(null)); actions.append(remove);
  }
  row.append(actions); return row;
}
async function saveResourceUsage(item, roles, row, payload) {
  const owner = { kind: ui.ownershipKind.value, request: ownershipRequest };
  const draft = ownershipScans.draft(item);
  const controls = [...row.querySelectorAll("button, select")];
  const disabled = controls.map(element => element.disabled);
  controls.forEach(element => { element.disabled = true; });
  try {
    await request("/api/resource-usages", { method: roles !== null ? "PUT" : "DELETE", body: JSON.stringify(payload) });
    if (!ownershipScans.matches(item)) {
      toast("已为原环境保存用途，当前连接已变化，请重新读取资源");
      return;
    }
    ownershipScans.saved(item, draft);
    await refreshResourceClassification();
    toast(roles ? "模型用途已保存" : "已撤销指定用途");
  } catch (error) {
    if (owner.kind === ui.ownershipKind.value && owner.request === ownershipRequest) { ui.ownershipError.hidden = false; ui.ownershipError.textContent = error.message; }
  } finally {
    controls.forEach((element, index) => { element.disabled = disabled[index]; });
  }
}
