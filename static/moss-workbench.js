/* MOSS controls keep layout coordinates relative to the final generation canvas. */
const mossEditor = {
  items: [], summary: null, selected: -1, revision: 0, draft: null, job: null, drag: null,
  previous: null, frame: null, undoBoundary: null,
  ready: false, geometry: "", textChoice: null, visionChecked: false,
};
const MOSS_VISION_KEY = "anima.moss.vision.v1";
const mossNode = id => document.getElementById(id);
const mossLabels = { character: "人物", object: "物体", text: "文字" };

function mossDimensions() {
  return { width: Number(ui.width.value), height: Number(ui.height.value),
    resize_mode: document.querySelector('[data-single-path="resize_mode"]')?.value || "crop" };
}
function mossGeometry() {
  return { input_image_id: singleWorkbenchState.single?.input_image_id || "", ...mossDimensions() };
}
function mossStatus(message) {
  if (mossNode("mossLayoutStatus")) mossNode("mossLayoutStatus").textContent = message;
}
function mossClone(value) { return JSON.parse(JSON.stringify(value)); }
function mossApplySettings(settings, {preserveVersions = false} = {}) {
  const active = settings.model_profile === "moss_image";
  mossNode("mossModelControls").hidden = !active;
  mossNode("mossSourceField").hidden = !active || settings.workbench === "single";
  mossNode("mossVariant").value = settings.moss_variant === "base" ? "base" : "sft";
  mossNode("mossSpectrum").checked = active && settings.spectrum_enabled === true;
  mossNode("mossPromptSource").value = settings.prompt_source === "krea_cards" ? "krea_cards" : "anima_tags";
  mossEditor.items = mossClone(active && settings.workbench === "single" ? settings.moss_layout?.items || [] : []);
  mossEditor.summary = mossEditor.items.length && settings.moss_layout?.summary ? mossClone(settings.moss_layout.summary) : null;
  if (!preserveVersions) {
    mossEditor.previous = mossEditor.frame = mossEditor.undoBoundary = null;
  }
  mossEditor.selected = mossEditor.items.length ? 0 : -1;
  mossInvalidateProposal();
  mossEditor.drag = null;
  mossStatus("");
  if (mossEditor.ready) mossDrawRegions();
}
function mossReadSettings(settings) {
  if (settings.model_profile !== "moss_image") return;
  settings.moss_variant = mossNode("mossVariant").value;
  settings.spectrum_enabled = mossNode("mossSpectrum").checked;
  settings.prompt_source = mossNode("mossPromptSource").value;
  if (settings.workbench === "random") {
    delete settings.female_count;
    delete settings.male_count;
  }
  settings.moss_layout = settings.workbench === "single" ? mossLayoutSnapshot() : { items: [] };
}
function mossLayoutSnapshot() {
  const items = mossEditor.drag?.creating ? mossEditor.items.filter((_, index) => index !== mossEditor.drag.index) : mossEditor.items;
  return { items: mossClone(items), ...(items.length && mossEditor.summary ? { summary: mossClone(mossEditor.summary) } : {}) };
}
function mossModelsForVariant(inventory) {
  const variant = mossNode("mossVariant").value;
  const known = profileConfig("moss_image").variants?.[variant]?.model_name || "";
  if (!Array.isArray(resources.resource_catalog)) return inventory.filter(name => normalizedPath(name).split("/").pop() === normalizedPath(known).split("/").pop());
  return resources.resource_catalog.filter(entry => entry.kind === "models" && entry.status === "recognized" &&
    (entry.roles?.includes("moss_image." + variant) || entry.moss_variant === variant)).map(entry => entry.name);
}
function mossChangeVariant() {
  const variant = mossNode("mossVariant").value;
  const filename = profileConfig("moss_image").variants?.[variant]?.model_name || `moss_image_${variant}_int8_convrot.safetensors`;
  const names = mossModelsForVariant(resources.models || []).filter(name =>
    !resources.resource_catalog?.some(row => row.kind === "models" && row.name === name && row.manual_conflict));
  if (typeof resourceResolutionState !== "undefined") resourceResolutionState.defaults.add("model_name");
  const name = resolveInventoryPath(filename, names);
  ensureSelectValue(ui.model_name, names.includes(name) ? name : names[0] || filename);
  refreshCurrentModelSelection();
  invalidateResourceResolution();
  updateRepairControls();
  schedulePersist();
}
function mossChangeSource() {
  invalidatePoolContext();
  clearNormalizationUndo();
  refreshRandomPromptPreviews();
  if (!draft.krea_cast) draft.krea_cast = kreaCastSettings();
  sharedFavoritesResetModel();
  renderRandomPoolControls();
  updatePeopleTotal();
  updatePoolOverview();
  updateGenerationAvailability();
  void refreshPoolSelectionTotals();
  schedulePersist();
}
function mossDrawRegions() {
  const stage = mossNode("mossStage"), list = mossNode("mossItem");
  if (!stage) return;
  const fragment = document.createDocumentFragment(), options = [];
  mossEditor.items.forEach((item, index) => {
    const button = document.createElement("button");
    const title = `${index + 1}. ${mossLabels[item.label]} · ${item.caption || item.text || ""}`;
    button.type = "button"; button.className = "moss-region"; button.dataset.index = String(index);
    button.setAttribute("aria-label", title); button.setAttribute("aria-pressed", String(index === mossEditor.selected));
    const tag = document.createElement("span"), handle = document.createElement("i");
    tag.textContent = title; handle.dataset.resize = "true";
    button.append(tag, handle); mossPaintBox(button, item.bbox); fragment.append(button);
    options.push(new Option(title, String(index)));
  });
  stage.querySelectorAll(".moss-region").forEach(region => region.remove());
  stage.append(fragment); list.replaceChildren(...options); list.value = String(mossEditor.selected);
  mossRenderFields();
}
function mossPaintBox(button, box) {
  const [y0, x0, y1, x1] = box;
  Object.assign(button.style, { left: x0 * 100 + "%", top: y0 * 100 + "%", width: (x1 - x0) * 100 + "%", height: (y1 - y0) * 100 + "%" });
}
function mossRenderFields() {
  mossRenderVersions();
  const item = mossEditor.items[mossEditor.selected];
  mossNode("mossAdd").disabled = mossEditor.items.length >= 128;
  mossNode("mossFields").hidden = !item;
  mossNode("mossDelete").disabled = !item;
  mossNode("mossForward").disabled = !item || mossEditor.selected >= mossEditor.items.length - 1;
  mossNode("mossBackward").disabled = !item || mossEditor.selected <= 0;
  mossNode("mossLabel").value = item?.label || "object";
  mossNode("mossCaption").value = item?.caption || "";
  mossNode("mossTextField").hidden = item?.label !== "text";
  mossNode("mossText").value = item?.text || "";
  ["y0", "x0", "y1", "x1"].forEach((key, index) => {
    mossNode("moss-" + key).value = item ? String(Number((item.bbox[index] * 100).toFixed(3))) : "";
  });
}
function mossEdited() {
  if (mossEditor.items.length && !mossEditor.frame) mossEditor.frame = mossCanvasFrame();
  if (!mossEditor.items.length) mossEditor.summary = mossEditor.frame = null;
  mossInvalidateProposal();
  schedulePersist(); updateGenerationAvailability();
}
function mossMoveLayer(offset) {
  const index = mossEditor.selected, next = index + offset;
  if (index < 0 || next < 0 || next >= mossEditor.items.length) return;
  const [item] = mossEditor.items.splice(index, 1);
  mossEditor.items.splice(next, 0, item); mossEditor.selected = next;
  mossEdited(); mossDrawRegions();
  mossStatus(`区域已移到第 ${next + 1} 层（共 ${mossEditor.items.length} 层）。`);
}
function mossUpdateField(field) {
  const item = mossEditor.items[mossEditor.selected];
  if (!item) return;
  if (field === "bbox") {
    const box = ["y0", "x0", "y1", "x1"].map(key => mossNode("moss-" + key).valueAsNumber / 100);
    if (box.some(n => !Number.isFinite(n) || n < 0 || n > 1) || box[2] <= box[0] || box[3] <= box[1]) {
      mossStatus("坐标须介于 0% 与 100%，底边和右边须大于顶边和左边。"); mossRenderFields(); return;
    }
    item.bbox = box;
  } else if (field === "label") {
    item.label = mossNode("mossLabel").value;
    if (item.label === "text") item.text ||= "";
    else delete item.text;
  } else if (field === "caption") item.caption = mossNode("mossCaption").value;
  else item.text = mossNode("mossText").value;
  mossStatus(""); mossEdited(); mossDrawRegions();
}
function mossStartDrag(event) {
  let button = event.target.closest(".moss-region");
  if (event.button !== 0) return;
  const stage = mossNode("mossStage"), rect = stage.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  const creating = !button;
  if (creating) {
    if (mossEditor.items.length >= 128) return;
    const x = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
    const y = Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height));
    mossEditor.items.push({ label: "object", caption: "", bbox: [y, x, y, x] });
    mossEditor.selected = mossEditor.items.length - 1; mossDrawRegions();
    button = stage.querySelector(`[data-index="${mossEditor.selected}"]`);
  }
  const index = Number(button.dataset.index);
  mossEditor.selected = index; mossNode("mossItem").value = String(index); mossRenderFields();
  for (const region of mossNode("mossStage").querySelectorAll(".moss-region")) region.setAttribute("aria-pressed", String(region === button));
  event.preventDefault();
  stage.setPointerCapture(event.pointerId);
  mossEditor.drag = { id: event.pointerId, button, index, rect, x: event.clientX, y: event.clientY,
    creating, resize: Boolean(event.target.dataset.resize), original: [...mossEditor.items[index].bbox] };
}
function mossMoveDrag(event) {
  const drag = mossEditor.drag;
  if (!drag || drag.id !== event.pointerId) return;
  const [y0,x0,y1,x1] = drag.original;
  const clamp = (value, low, high) => Math.min(high, Math.max(low, value));
  let dx = (event.clientX - drag.x) / drag.rect.width, dy = (event.clientY - drag.y) / drag.rect.height;
  let box;
  if (drag.creating) {
    const x = clamp(x0 + dx, 0, 1), y = clamp(y0 + dy, 0, 1);
    box = [Math.min(y0,y), Math.min(x0,x), Math.max(y0,y), Math.max(x0,x)];
  } else if (drag.resize) box = [y0,x0,clamp(y1 + dy, y0 + .001, 1),clamp(x1 + dx,x0 + .001,1)];
  else {
    dx = clamp(dx,-x0,1-x1); dy = clamp(dy,-y0,1-y1);
    box = [y0+dy,x0+dx,y1+dy,x1+dx];
  }
  mossEditor.items[drag.index].bbox = box.map(value => Number(value.toFixed(6)));
  mossPaintBox(drag.button, box); mossRenderFields();
}
function mossFinishDrag(event) {
  const drag = mossEditor.drag;
  if (!drag || drag.id !== event.pointerId) return;
  mossEditor.drag = null;
  if (mossNode("mossStage").hasPointerCapture(event.pointerId)) mossNode("mossStage").releasePointerCapture(event.pointerId);
  if (drag.creating && (event.type === "pointercancel" || Math.abs(event.clientX - drag.x) < 3 || Math.abs(event.clientY - drag.y) < 3)) {
    mossEditor.items.splice(drag.index, 1); mossEditor.selected = mossEditor.items.length - 1;
  } else if (event.type === "pointercancel") mossEditor.items[drag.index].bbox = drag.original;
  else if (String(mossEditor.items[drag.index].bbox) !== String(drag.original)) mossEdited();
  mossDrawRegions();
}

function mossContextKey(layout = mossEditor.revision) {
  return JSON.stringify([currentProfile(), singleWorkbenchActive(), mossGeometry(), layout,
    document.getElementById("single_positive_prompt")?.value || ""]);
}
function mossInvalidateProposal() {
  // Import, text expansion, and vision share exactly one preview. A newer
  // intent must supersede any pending response, even if the content is equal.
  mossEditor.revision++;
  if (mossEditor.job && !mossEditor.job.fromText) mossRememberVision(null);
  if (mossEditor.draft) {
    mossEditor.draft = null;
    mossShowCandidate();
  }
}
function mossShowCandidate() {
  const candidate = mossEditor.draft, panel = mossNode("mossCandidate");
  if (!panel) return;
  const preview = mossNode("mossDraftStage"), json = mossNode("mossCandidateJSON");
  const description = mossNode("mossCandidateText"), apply = mossNode("mossApplyCandidate");
  panel.hidden = !candidate;
  apply.disabled = !candidate || candidate.context !== mossContextKey();
  json.hidden = !candidate?.fromText;
  preview.replaceChildren();
  if (!candidate) {
    description.textContent = json.textContent = "";
    return;
  }
  const stage = mossNode("mossStage");
  preview.style.aspectRatio = stage.style.aspectRatio;
  preview.style.width = stage.style.width;
  const reference = mossNode("mossBackground");
  if (!reference.hidden) {
    const image = document.createElement("img"); image.src = reference.src; image.alt = ""; preview.append(image);
  }
  const lines = [...(candidate.warnings || []), candidate.caption];
  for (const [index, item] of candidate.layout.items.entries()) {
    const region = document.createElement("div"), name = document.createElement("span");
    region.className = "moss-region"; name.textContent = String(index + 1);
    region.append(name); mossPaintBox(region, item.bbox); preview.append(region);
    lines.push(`${index + 1}. ${mossLabels[item.label]} · ${item.caption || ""}`, item.text);
  }
  description.textContent = lines.filter(Boolean).join("\n");
  json.textContent = candidate.fromText ? JSON.stringify({caption:candidate.caption, items:candidate.layout.items}, null, 2) : "";
}
function mossCanvasFrame(settings = mossDimensions()) {
  const {width, height} = settings;
  return [width, height].every(size => Number.isInteger(size) && size > 0 && size <= 4096) ? {width, height} : undefined;
}

function mossDraftFields() {
  return {
    ...(mossEditor.items.length && mossEditor.frame ? {layoutFrame: mossClone(mossEditor.frame)} : {}),
    ...(mossEditor.previous ? {previousLayout: mossClone(mossEditor.previous)} : {}),
  };
}

function mossRenderVersions() {
  const button = mossNode("mossSwapLayout");
  if (!button || !mossEditor.versions) return;
  const count = mossEditor.items.length;
  mossNode("mossClearAll").disabled = !count || Boolean(mossEditor.drag);
  button.disabled = !mossEditor.previous || Boolean(mossEditor.drag);
  const warning = mossNode("mossAspectNote");
  warning.hidden = !mossEditor.versions.aspectChanged({layout: {items: mossEditor.items}, frame: mossEditor.frame}, mossDimensions());
  if (!warning.hidden) {
    warning.textContent = `此版以 ${mossEditor.frame.width} × ${mossEditor.frame.height} 画幅排布。区域按宽高比例适配，请在生成前核对位置和参考图裁切。`;
  }
}

function mossRestoreVersions(entry) {
  mossEditor.previous = entry?.previousLayout ? mossClone(entry.previousLayout) : null;
  mossEditor.frame = mossEditor.items.length ? mossCanvasFrame(entry?.layoutFrame || mossDimensions()) : null;
  mossEditor.undoBoundary = mossEditor.previous ? mossNode("single_positive_prompt").value : null;
  mossRenderVersions();
}

function mossConfirmReplacement(step) {
  return !step?.replacePrevious || confirm("应用后，将用当前的画面描述和全部区域取代已有的对照版。继续吗？");
}

function mossHistoryVersions(entry, settings) {
  const fromSettings = data => ({caption: data.single?.positive_prompt ?? "",
    layout: data.moss_layout || {items: []}, frame: mossCanvasFrame(data)});
  const before = {...fromSettings(entry.settings), pieces: entry.poolText?.single_positive_prompt};
  if (entry.layoutFrame) before.frame = entry.layoutFrame;
  const step = mossEditor.versions.planLayout(before, entry.previousLayout, {action: "replace", value: fromSettings(settings)});
  if (!step) return entry;
  if (!mossConfirmReplacement(step)) return false;
  return {previousLayout: step.previous, layoutFrame: step.current.frame};
}

function mossDiscardCaptionUndo() {
  // A caption-only undo cannot cross into a version with different regions,
  // even when the two versions happened to start with identical text.
  singleWorkbenchForgetManualSource("single_positive_prompt");
  promptAssistantDraft("moss_image").undo = null;
  promptReverseDraft("moss_image").undo = null;
  for (const id of ["rewriteUndo", "reverseUndo"]) mossNode(id).hidden = true;
}

function mossChangeLayout(operation) {
  if (mossEditor.drag || !singleWorkbenchActive() || currentProfile() !== "moss_image") return;
  const prompt = mossNode("single_positive_prompt");
  const before = {caption: prompt.value, layout: mossLayoutSnapshot(), frame: mossEditor.frame || mossCanvasFrame(),
    pieces: SinglePoolText.snapshot().single_positive_prompt};
  const step = mossEditor.versions.planLayout(before, mossEditor.previous, operation);
  if (!step) { mossStatus("布局没有变化，已保留对照版。"); return; }
  if (!mossConfirmReplacement(step)) return;
  const next = step.current;
  mossEditor.previous = step.previous;
  mossEditor.frame = next.frame || null;
  mossEditor.items = next.layout.items;
  mossEditor.summary = next.layout.summary || null;
  mossEditor.selected = mossEditor.items.length ? 0 : -1;
  mossDiscardCaptionUndo();
  mossEditor.undoBoundary = next.caption;
  if (prompt.value !== next.caption) {
    prompt.value = next.caption;
    prompt.dispatchEvent(new Event("input", {bubbles: true}));
  }
  SinglePoolText.restoreCaption(next.pieces);
  mossEdited();
  mossDrawRegions();
  mossStatus(operation.action === "swap" ? "已交换两版，可继续编辑。" :
    operation.action === "clear" ? "已清空所有区域，原布局已存为对照版。" : "已应用布局，原布局已存为对照版。");
}

function mossAccept(result) {
  mossChangeLayout({action: "replace", value: {
    caption: typeof result.caption === "string" ? result.caption : mossNode("single_positive_prompt").value,
    layout: result.layout, frame: mossCanvasFrame(),
  }});
}

async function mossConvert(operation, layout) {
  return request("/api/moss-layout/convert", { method: "POST", body: JSON.stringify({
    operation, layout, caption: mossNode("single_positive_prompt").value,
    width: Number(ui.width.value), height: Number(ui.height.value),
  }) });
}
async function mossImport(file) {
  if (!file) return;
  mossInvalidateProposal();
  const context = mossContextKey();
  try {
    if (file.size > 1024 * 1024) throw new Error("布局 JSON 最大为 1 MiB");
    const layout = JSON.parse(await file.text()), result = await mossConvert("import", layout);
    if (context !== mossContextKey()) return;
    mossEditor.draft = { ...result, context };
    mossShowCandidate(); mossStatus("已读取布局，检查后可应用。");
  } catch (error) {
    if (context === mossContextKey()) mossStatus("导入失败：" + error.message);
  }
}
async function mossExport() {
  const context = mossContextKey();
  try {
    const result = await mossConvert("export", mossLayoutSnapshot());
    if (context !== mossContextKey()) return;
    const data = new Blob([JSON.stringify(result.layout, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(data), link = document.createElement("a");
    link.download = "moss-layout.json"; link.href = url; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    mossStatus("已导出布局 JSON。");
  } catch (error) { if (context === mossContextKey()) mossStatus("导出失败：" + error.message); }
}
function mossServiceChoices(prefix, label, catalog, draft) {
  const services = catalog?.services || [];
  const select = (id, choices, value, empty) => {
    const el = mossNode(id);
    const key = JSON.stringify([choices, value]);
    if (el.dataset.choices === key) return;
    el.dataset.choices = key;
    promptAssistantSelect(id, choices, value, empty);
  };
  select(prefix + "Service", services.map(item => ({ id: item.id, name: item.name || item.id })), draft.service, "选择" + label + "服务");
  const models = services.find(item => item.id === draft.service)?.models || [];
  select(prefix + "Model", models.map(model => ({ id: model.name, name: model.name })), draft.model, "选择" + label + "模型");
  return models.some(model => model.name === draft.model);
}

function mossVisionChoices() {
  const draft = promptReverseDraft("moss_image");
  mossServiceChoices("mossVision", "视觉", promptReverseState.options, draft);
  return promptVisionServiceIssue(draft);
}

function mossTextChoice() {
  // Start with the text desk's service, but editing a layout must not mark
  // an existing ordinary rewrite result as outdated.
  if (mossEditor.textChoice) return mossEditor.textChoice;
  const {service, model} = promptAssistantDraft("moss_image");
  const choice = {service, model};
  if (promptAssistantState.options?.available) {
    promptAssistantFillDefaults(choice, promptAssistantState.options);
    mossEditor.textChoice = choice;
  }
  return choice;
}

function mossRenderTextControls() {
  if (!mossEditor.ready || currentProfile() !== "moss_image" || !singleWorkbenchActive()) return null;
  const choice = mossTextChoice(), options = promptAssistantState.options;
  const available = mossServiceChoices("mossText", "文本", options, choice);
  let issue = "", target = null;
  if (!options) issue = "正在读取文本服务…";
  else if (!options.available || !available) issue = options.reason || "请选择可用的文本服务和模型。";
  else try {
    target = mossEditor.versions.textLayoutRequest({...choice, ...mossDimensions(), caption:mossNode("single_positive_prompt").value});
  } catch (error) { issue = error.message; }
  const job = mossEditor.job;
  mossNode("mossTextStart").disabled = !target || Boolean(job);
  mossNode("mossTextHint").textContent = issue || "只向文本服务发送画面描述和画布尺寸。参考图、框内文字和其他参数留在本机。";
  mossNode("mossTextCancel").hidden = !job?.fromText;
  mossNode("mossTextCancel").disabled = Boolean(job?.cancel);
  return target;
}

function mossEditTextChoice(key, value) {
  const choice = mossTextChoice();
  choice[key] = value;
  if (key === "service") choice.model = promptAssistantDefaultModel(promptAssistantState.options, value);
  mossEditor.textChoice = choice;
  if (mossEditor.job?.fromText || mossEditor.draft?.fromText) {
    mossInvalidateProposal();
    mossStatus("文本服务或模型已变更，请重新扩写。");
  }
  mossRenderTextControls();
}
function mossVisionTarget() {
  return { kind: "reverse", method: "vision", model_profile: "moss_image", output_format: "moss_layout_v1", ...mossGeometry() };
}
function mossVisionFingerprint() {
  // Revisions reset on reload and settings normalization can reorder object keys.
  const layout = JSON.stringify(mossLayoutSnapshot(), (_, value) => value && typeof value === "object" && !Array.isArray(value)
    ? Object.fromEntries(Object.keys(value).sort().map(key => [key, value[key]])) : value);
  // A change detector only. Keep the prompt and region text out of sessionStorage.
  const text = mossContextKey(layout);
  let hash = 0xcbf29ce484222325n;
  for (let i = 0; i < text.length; i++) hash = BigInt.asUintN(64, (hash ^ BigInt(text.charCodeAt(i))) * 0x100000001b3n);
  return hash.toString(16);
}
function mossRememberVision(job) {
  try {
    if (job?.id && !job.cancel && job.context === mossContextKey()) {
      sessionStorage.setItem(MOSS_VISION_KEY, JSON.stringify({ id: job.id, fingerprint: job.fingerprint }));
    } else sessionStorage.removeItem(MOSS_VISION_KEY);
  } catch { /* Storage may be disabled. The current page can still poll. */ }
}
function mossEndLayoutJob(job) {
  if (mossEditor.job !== job) return;
  if (!job.fromText) mossRememberVision(null);
  if (job.timer) clearTimeout(job.timer);
  mossEditor.job = null;
  mossRenderControls();
}

function mossCancelRequest(job) {
  return request(`/api/prompt-jobs/${encodeURIComponent(job.id)}/cancel`, { method:"POST" });
}

async function mossCancelLayoutJob() {
  const job = mossEditor.job;
  if (!job || job.verify || job.cancel) return;
  job.cancel = true;
  if (!job.fromText) mossRememberVision(null);
  mossRenderControls();
  if (job.context === mossContextKey()) mossStatus("正在取消，本页不再接收本次布局。");
  if (!job.id) return; // The pending submission sends the cancellation once its ID arrives.
  try { mossReceiveLayoutJob(job, await mossCancelRequest(job)); }
  catch (error) {
    if (mossEditor.job !== job) return;
    mossEndLayoutJob(job);
    if (job.context === mossContextKey()) mossStatus("本页已停止接收布局，服务可能仍在处理。" + error.message);
  }
}
function mossRestoreVision() {
  if (mossEditor.visionChecked || !singleWorkbenchState.ready || singleWorkbenchState.restoring) return;
  mossEditor.visionChecked = true;
  let saved;
  try { saved = JSON.parse(sessionStorage.getItem(MOSS_VISION_KEY)); }
  catch { mossRememberVision(null); return; }
  if (!saved || mossEditor.job) return;
  if (typeof saved.id !== "string" || !saved.id || !mossGeometry().input_image_id || saved.fingerprint !== mossVisionFingerprint()) {
    mossRememberVision(null);
    return;
  }
  const job = { id: saved.id, fingerprint: saved.fingerprint, context: mossContextKey(), cancel: false, verify: mossVisionTarget() };
  mossEditor.job = job;
  mossStatus("正在恢复视觉布局任务…");
  void mossPollLayoutJob(job);
}
async function mossStartVision() {
  if (mossEditor.job || !mossGeometry().input_image_id) return;
  const draft = promptReverseDraft("moss_image");
  const issue = promptVisionServiceIssue(draft);
  if (issue) { mossStatus(issue); return; }
  return mossStartLayoutJob({...mossVisionTarget(), service_id:draft.service, model_name:draft.model, seed:draft.seed || "random"});
}

async function mossStartText() {
  if (mossEditor.job) return;
  const target = mossRenderTextControls();
  if (target) return mossStartLayoutJob(target);
}

async function mossStartLayoutJob(target) {
  const fromText = target.kind === "rewrite";
  mossInvalidateProposal();
  const job = {fromText, target, context:mossContextKey(), id:"", cancel:false,
    fingerprint:fromText ? null : mossVisionFingerprint()};
  mossEditor.job = job;
  mossRenderControls();
  mossStatus(fromText ? "正在提交文字布局任务…" : "正在提交视觉布局任务…");
  try {
    const result = await request("/api/prompt-jobs", {method:"POST", body:JSON.stringify(target)});
    if (!result.id || typeof result.id !== "string") throw new Error("没有收到任务编号，请重试。");
    job.id = result.id;
    if (!fromText) mossRememberVision(job);
    mossReceiveLayoutJob(job, job.cancel ? await mossCancelRequest(job) : result);
  } catch (error) {
    if (mossEditor.job !== job) return;
    mossEndLayoutJob(job);
    if (job.context === mossContextKey()) {
      mossStatus((job.cancel ? "本页已停止接收布局，服务可能仍在处理。" : "布局请求失败。") + error.message);
    }
  }
}

function mossReceiveLayoutJob(job, result) {
  if (mossEditor.job !== job) return;
  if (job.timer) { clearTimeout(job.timer); job.timer = null; }
  const current = job.context === mossContextKey();
  if (result.id !== job.id || (job.verify && Object.entries(job.verify).some(([key, value]) => result.settings?.[key] !== value))) {
    result = {status:"error", error:"原任务与当前布局不匹配，请重新识别或扩写。"};
  }
  if (job.verify) {
    job.verify = null;
    mossRenderControls();
  }
  if (["queued", "running", "stopping"].includes(result.status)) {
    if (current) mossStatus(job.cancel ? "正在取消…" : job.fromText ? "正在扩写文字布局…" : "正在识别参考图布局…");
    job.timer = setTimeout(() => mossPollLayoutJob(job), 1200);
    return;
  }
  if (current && !job.cancel) {
    if (result.status === "completed") {
      try {
        const data = job.fromText ? mossEditor.versions.textLayoutCandidate(job.target, job.id, result) : result.result;
        if (!Array.isArray(data?.layout?.items)) throw new Error("布局草案不完整，请重试。");
        const {layout, caption, warnings} = data;
        mossEditor.draft = {layout, caption, warnings, fromText:job.fromText, context:job.context};
        mossStatus(job.fromText ? "文字布局已就绪，检查 JSON 和画面后可应用。" : "视觉草案已就绪，检查布局后可应用。");
      } catch (error) { mossStatus(error.message); }
    } else mossStatus(result.error || "布局任务已结束。");
  } else if (current) mossStatus(promptAssistantCancelNotice(result, false) || "布局请求已取消。");
  mossEndLayoutJob(job);
}

async function mossPollLayoutJob(job) {
  job.timer = null;
  if (mossEditor.job !== job) return;
  try { mossReceiveLayoutJob(job, await request(`/api/prompt-jobs/${encodeURIComponent(job.id)}`)); }
  catch (error) {
    if (mossEditor.job !== job) return;
    if (error.status === 404) {
      mossEndLayoutJob(job);
      if (job.context === mossContextKey()) mossStatus("原布局任务已不存在，请重新识别或扩写。");
      return;
    }
    if (job.context === mossContextKey()) mossStatus("读取任务失败，正在重试：" + error.message);
    job.timer = setTimeout(() => mossPollLayoutJob(job), 3000);
  }
}
function mossRenderControls() {
  if (!mossEditor.ready) return;
  const active = currentProfile() === "moss_image", single = singleWorkbenchActive();
  ui.width.step = ui.height.step = active ? "16" : "8";
  const poolCard = mossNode("randomPromptControls");
  if (active && !single) {
    const start = mossNode("singleWorkbenchControls");
    if (start.nextElementSibling !== poolCard) start.after(poolCard);
  } else if (mossEditor.poolAnchor.nextSibling !== poolCard) mossEditor.poolAnchor.after(poolCard);
  mossNode("mossSourceField").hidden = !active || single;
  mossNode("mossModelControls").hidden = !active;
  mossNode("mossLayoutPanel").hidden = !active || !single;
  mossNode("mossFavoriteField").hidden = !active || !single;
  if (active) {
    const variants = profileConfig("moss_image").variants || {};
    for (const option of mossNode("mossVariant").options) option.textContent =
      option.value.toUpperCase() + (variants[option.value]?.available === false ? " · 推荐权重未安装" : "");
  }
  if (!active || !single) return;
  const geometry = mossGeometry();
  const reference = geometry.input_image_id;
  const key = JSON.stringify(geometry);
  if (key !== mossEditor.geometry) {
    mossEditor.geometry = key;
    mossInvalidateProposal();
    const img = mossNode("mossBackground");
    if (reference && geometry.width && geometry.height) {
      img.src = `/api/input-images/${encodeURIComponent(reference)}/prepared?` +
        new URLSearchParams(mossDimensions());
      img.hidden = false;
    } else { img.removeAttribute("src"); img.hidden = true; }
    const aspect = geometry.width / geometry.height || 1;
    mossNode("mossStage").style.aspectRatio = String(aspect);
    mossNode("mossStage").style.width = `min(100%, 32rem, ${28 * aspect}rem)`;
  }
  mossNode("mossInputUseField").hidden = !reference;
  mossNode("mossInputUse").value = singleWorkbenchState.generationMode;
  mossNode("mossAdd").disabled = mossEditor.items.length >= 128;
  mossRenderVersions();
  mossRestoreVision();
  mossRenderTextControls();
  const issue = mossVisionChoices();
  mossNode("mossVisionStart").disabled = Boolean(issue) || !reference || Boolean(mossEditor.job);
  mossNode("mossVisionHint").textContent = !reference ? "添加参考图后可用所选视觉服务识别布局。" : issue || "识别布局时，适配画布后的参考图将发送给所选视觉服务。";
  mossNode("mossVisionCancel").hidden = !mossEditor.job || Boolean(mossEditor.job.fromText);
  mossNode("mossVisionCancel").disabled = Boolean(mossEditor.job?.cancel || mossEditor.job?.verify);
  mossShowCandidate();
}
function initializeMossWorkbench(layoutVersions) {
  if (mossEditor.ready) return;
  mossEditor.versions = layoutVersions;
  const input = mossNode("singleInputSection");
  if (!input) return;
  mossEditor.poolAnchor = document.createComment("Random prompt pool");
  mossNode("randomPromptControls").before(mossEditor.poolAnchor);
  input.insertAdjacentHTML("beforeend", `<details id="mossLayoutPanel" hidden><summary>MOSS 区域布局</summary><div class="moss-layout-tools">
    <label id="mossInputUseField" class="field" hidden><span>参考图用途</span><select id="mossInputUse"><option value="img2img">图生图与布局参考</option><option value="txt2img">仅作布局参考（文生图）</option></select></label>
    <div class="moss-columns"><div class="moss-canvas-column"><div id="mossStage" class="moss-stage" role="group" aria-label="区域布局画布"><img id="mossBackground" alt="根据生成尺寸适配后的参考图" hidden></div>
    <small class="field-hint">在空白处拖出区域，拖动区域移动位置，拖右下角调整大小。无区域时直接使用画面描述。</small></div>
    <div class="moss-editor-column">
    <div class="moss-actions"><button type="button" id="mossAdd" class="button ghost compact">添加区域</button><button type="button" id="mossDelete" class="button ghost compact">移除选中区域</button></div>
    <label class="field"><span>当前区域（从后到前）</span><select id="mossItem"></select></label>
    <div class="moss-actions"><button type="button" id="mossBackward" class="button ghost compact">后移一层</button><button type="button" id="mossForward" class="button ghost compact">前移一层</button></div>
    <div id="mossFields" hidden><label class="field"><span>类型</span><select id="mossLabel"><option value="object">物体</option><option value="character">人物</option><option value="text">文字</option></select></label>
    <label class="field"><span>区域外观描述</span><textarea id="mossCaption" rows="2"></textarea></label>
    <label id="mossTextField" class="field" hidden><span>画面中显示的原文</span><textarea id="mossText" rows="2" spellcheck="false"></textarea></label>
    <div class="moss-bounds">${[["y0","上"],["x0","左"],["y1","下"],["x1","右"]].map(([key,label]) => `<label class="field"><span>${label} (%)</span><input type="number" min="0" max="100" step="0.001" id="moss-${key}"></label>`).join("")}</div></div></div></div>
    <div class="moss-actions"><label class="button ghost compact">导入 JSON<input type="file" class="sr-only" id="mossImportFile" accept=".json,application/json"></label><button class="button ghost compact" type="button" id="mossExport">导出 JSON</button>
      <button id="mossClearAll" type="button" class="button ghost compact">清空所有区域</button>
      <button id="mossSwapLayout" type="button" class="button ghost compact">切换对照版</button></div>
    <small class="field-hint" id="mossAspectNote" role="status" hidden></small>
    <div class="parameter-grid"><label class="field"><span>文本服务</span><select id="mossTextService"></select></label><label class="field"><span>文本模型</span><select id="mossTextModel"></select></label></div>
    <div class="moss-actions"><button type="button" id="mossTextStart" class="button ghost compact" aria-describedby="mossTextHint">文字生成布局</button><button type="button" id="mossTextCancel" class="button ghost compact" hidden>取消扩写</button><button type="button" id="mossTextRefresh" class="button ghost compact">刷新文本服务</button></div>
    <small class="field-hint" id="mossTextHint"></small>
    <div class="parameter-grid"><label class="field"><span>视觉服务</span><select id="mossVisionService"></select></label><label class="field"><span>视觉模型</span><select id="mossVisionModel"></select></label></div>
    <div class="moss-actions"><button type="button" id="mossVisionStart" class="button ghost compact">识别参考图布局</button><button type="button" id="mossVisionCancel" class="button ghost compact" hidden>取消识别</button><button type="button" id="mossVisionRefresh" class="button ghost compact">刷新视觉服务</button></div>
    <small class="field-hint" id="mossVisionHint"></small>
    <div class="moss-vision-pending" id="mossCandidate" hidden><h3>候选布局</h3><div class="moss-stage" id="mossDraftStage" aria-hidden="true"></div><pre id="mossCandidateText"></pre>
    <pre id="mossCandidateJSON" aria-label="布局 JSON" tabindex="0" hidden></pre><button type="button" class="button primary compact" id="mossApplyCandidate">应用布局与画面描述</button></div>
    <p id="mossLayoutStatus" class="field-hint" role="status"></p></div></details>`);
  const on = (id, type, fn) => mossNode(id).addEventListener(type, fn);
  on("mossVariant", "change", mossChangeVariant); on("mossPromptSource", "change", mossChangeSource);
  on("mossFavoriteSource", "change", () => { sharedFavoritesResetModel(); schedulePersist(); });
  on("mossSpectrum", "change", () => { invalidateResourceResolution(); updateGenerationAvailability(); schedulePersist(); });
  on("mossInputUse", "change", () => {
    singleWorkbenchState.generationMode = mossNode("mossInputUse").value;
    if (singleWorkbenchState.generationMode === "img2img") ui.base_mode.value = "normal";
    updateRepairControls(); singleWorkbenchRenderMode(); schedulePersist();
  });
  on("mossAdd", "click", () => {
    if (mossEditor.items.length >= 128) return;
    mossEditor.items.push({ label: "object", bbox: [.25,.25,.75,.75], caption: "" });
    mossEditor.selected = mossEditor.items.length - 1; mossEdited(); mossDrawRegions(); mossNode("mossCaption").focus();
  });
  on("mossDelete", "click", () => {
    if (!mossEditor.items[mossEditor.selected]) return;
    if (mossEditor.items.length === 1) { mossChangeLayout({action: "clear"}); return; }
    mossEditor.items.splice(mossEditor.selected, 1); mossEditor.selected = Math.min(mossEditor.selected, mossEditor.items.length - 1);
    mossEdited(); mossDrawRegions();
  });
  on("mossClearAll", "click", () => mossChangeLayout({action: "clear"}));
  on("mossSwapLayout", "click", () => mossChangeLayout({action: "swap"}));
  on("mossItem", "change", () => { mossEditor.selected = Number(mossNode("mossItem").value); mossDrawRegions(); });
  on("mossBackward", "click", () => mossMoveLayer(-1)); on("mossForward", "click", () => mossMoveLayer(1));
  on("mossLabel", "change", () => mossUpdateField("label"));
  on("mossCaption", "input", () => mossUpdateField("caption")); on("mossText", "input", () => mossUpdateField("text"));
  for (const key of ["y0","x0","y1","x1"]) on("moss-" + key, "change", () => mossUpdateField("bbox"));
  on("mossStage", "pointerdown", mossStartDrag); on("mossStage", "pointermove", mossMoveDrag);
  on("mossStage", "pointerup", mossFinishDrag); on("mossStage", "pointercancel", mossFinishDrag);
  on("mossStage", "click", event => {
    const box = event.target.closest(".moss-region"); if (!box) return;
    mossEditor.selected = Number(box.dataset.index); mossDrawRegions();
  });
  on("mossImportFile", "change", event => { const file = event.target.files[0]; event.target.value = ""; void mossImport(file); });
  on("mossExport", "click", mossExport); on("mossVisionStart", "click", mossStartVision);
  on("mossVisionRefresh", "click", promptReverseLoadOptions);
  on("mossVisionCancel", "click", mossCancelLayoutJob);
  on("mossTextStart", "click", mossStartText);
  on("mossTextCancel", "click", mossCancelLayoutJob);
  on("mossTextRefresh", "click", promptAssistantLoadOptions);
  on("mossTextService", "change", event => mossEditTextChoice("service", event.target.value));
  on("mossTextModel", "change", event => mossEditTextChoice("model", event.target.value));
  on("mossApplyCandidate", "click", () => {
    const candidate = mossEditor.draft;
    if (candidate && candidate.context === mossContextKey()) mossAccept(candidate);
  });
  for (const [id,key] of [["mossVisionService","service"],["mossVisionModel","model"]]) on(id,"change", () => {
    promptReverseEdit(key, mossNode(id).value);
  });
  on("mossLayoutPanel", "toggle", async () => {
    if (mossNode("mossLayoutPanel").open && !promptReverseState.options) await promptReverseLoadOptions();
    mossRenderControls(); mossDrawRegions();
  });
  on("single_positive_prompt", "beforeinput", event => {
    if (currentProfile() === "moss_image" && event.inputType === "historyUndo" &&
        event.target.value === mossEditor.undoBoundary) event.preventDefault();
  });
  on("single_positive_prompt", "input", () => {
    if (currentProfile() !== "moss_image") return;
    if (mossEditor.draft || mossEditor.job) mossStatus("画面描述已变更，请重新生成或导入布局。");
    mossInvalidateProposal();
    mossRenderTextControls();
  });
  for (const el of [ui.width, ui.height, document.querySelector('[data-single-path="resize_mode"]')]) el.addEventListener("change", mossRenderControls);
  mossEditor.ready = true; mossRenderControls(); mossDrawRegions();
}
