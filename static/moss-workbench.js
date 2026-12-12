/* MOSS controls keep layout coordinates relative to the final generation canvas. */
const mossEditor = {
  items: [], summary: null, selected: -1, revision: 0, draft: null, job: null, drag: null,
  ready: false, geometry: "", importEpoch: 0, visionChecked: false,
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
function mossApplySettings(settings) {
  const active = settings.model_profile === "moss_image";
  mossNode("mossModelControls").hidden = !active;
  mossNode("mossSourceField").hidden = !active || settings.workbench === "single";
  mossNode("mossVariant").value = settings.moss_variant === "base" ? "base" : "sft";
  mossNode("mossSpectrum").checked = active && settings.spectrum_enabled === true;
  mossNode("mossPromptSource").value = settings.prompt_source === "krea_cards" ? "krea_cards" : "anima_tags";
  mossEditor.items = mossClone(active && settings.workbench === "single" ? settings.moss_layout?.items || [] : []);
  mossEditor.summary = active && settings.moss_layout?.summary ? mossClone(settings.moss_layout.summary) : null;
  mossEditor.selected = mossEditor.items.length ? 0 : -1;
  mossEditor.revision++;
  mossEditor.importEpoch++;
  mossEditor.draft = null;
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
  return { items: mossClone(items), ...(mossEditor.summary ? { summary: mossClone(mossEditor.summary) } : {}) };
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
  const names = mossModelsForVariant(resources.models || []);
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
  const item = mossEditor.items[mossEditor.selected];
  mossNode("mossAdd").disabled = mossEditor.items.length >= 128;
  mossNode("mossFields").hidden = !item;
  mossNode("mossDelete").disabled = !item;
  mossNode("mossForward").disabled = !item || mossEditor.selected >= mossEditor.items.length - 1;
  mossNode("mossBackward").disabled = !item || mossEditor.selected <= 0;
  if (!item) return;
  mossNode("mossLabel").value = item.label;
  mossNode("mossCaption").value = item.caption;
  mossNode("mossTextField").hidden = item.label !== "text";
  mossNode("mossText").value = item.text || "";
  ["y0", "x0", "y1", "x1"].forEach((key, index) => { mossNode("moss-" + key).value = String(Number((item.bbox[index] * 100).toFixed(3))); });
}
function mossEdited() {
  mossEditor.revision++;
  mossEditor.draft = null; mossShowCandidate();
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
function mossShowCandidate() {
  const candidate = mossEditor.draft, panel = mossNode("mossCandidate");
  if (!panel) return;
  panel.hidden = !candidate;
  if (candidate) {
    const preview = mossNode("mossDraftStage");
    const stage = mossNode("mossStage");
    preview.style.aspectRatio = stage.style.aspectRatio;
    preview.style.width = stage.style.width;
    preview.replaceChildren();
    const reference = mossNode("mossBackground");
    if (!reference.hidden) {
      const image = document.createElement("img"); image.src = reference.src; image.alt = ""; preview.append(image);
    }
    for (const [index, item] of candidate.layout.items.entries()) {
      const region = document.createElement("div"), name = document.createElement("span");
      region.className = "moss-region"; name.textContent = String(index + 1);
      region.append(name); mossPaintBox(region, item.bbox); preview.append(region);
    }
    mossNode("mossCandidateText").textContent = [...(candidate.warnings || []), candidate.caption, ...candidate.layout.items.map((item, index) =>
      `${index + 1}. ${mossLabels[item.label]} · ${item.caption || item.text || ""}`)].filter(Boolean).join("\n");
    mossNode("mossApplyCandidate").disabled = candidate.context !== mossContextKey();
  }
}
function mossAccept(result) {
  mossEditor.items = mossClone(result.layout.items);
  mossEditor.summary = result.layout.summary ? mossClone(result.layout.summary) : null;
  mossEditor.selected = mossEditor.items.length ? 0 : -1;
  const prompt = mossNode("single_positive_prompt");
  if (typeof result.caption === "string") {
    prompt.value = result.caption;
    prompt.dispatchEvent(new Event("input", { bubbles: true }));
  }
  mossEdited(); mossDrawRegions();
}
async function mossConvert(operation, layout) {
  return request("/api/moss-layout/convert", { method: "POST", body: JSON.stringify({
    operation, layout, caption: mossNode("single_positive_prompt").value,
    width: Number(ui.width.value), height: Number(ui.height.value),
  }) });
}
async function mossImport(file) {
  if (!file) return;
  const epoch = ++mossEditor.importEpoch, context = mossContextKey();
  try {
    if (file.size > 1024 * 1024) throw new Error("布局 JSON 最大为 1 MiB");
    const layout = JSON.parse(await file.text()), result = await mossConvert("import", layout);
    if (epoch !== mossEditor.importEpoch || context !== mossContextKey()) return;
    mossEditor.draft = { ...result, context };
    mossShowCandidate(); mossStatus("已读取布局，检查后可应用。");
  } catch (error) {
    if (epoch === mossEditor.importEpoch && context === mossContextKey()) mossStatus("导入失败：" + error.message);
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
function mossVisionChoices() {
  const catalog = promptReverseState.options || {};
  const draft = promptReverseDraft("moss_image");
  const services = catalog.services || [];
  const select = (id, choices, value, empty) => {
    const el = mossNode(id);
    const key = JSON.stringify([choices, value]);
    if (el.dataset.choices === key) return;
    el.dataset.choices = key;
    promptAssistantSelect(id, choices, value, empty);
  };
  select("mossVisionService", services.map(item => ({ id: item.id, name: item.name || item.id })), draft.service, "选择视觉服务");
  const models = services.find(item => item.id === draft.service)?.models || [];
  select("mossVisionModel", models.map(model => ({ id: model.name, name: model.name })), draft.model, "选择视觉模型");
  return promptVisionServiceIssue(draft);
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
    if (job?.id && !job.cancel) sessionStorage.setItem(MOSS_VISION_KEY, JSON.stringify({ id: job.id, fingerprint: job.fingerprint }));
    else sessionStorage.removeItem(MOSS_VISION_KEY);
  } catch { /* Storage may be disabled. The current page can still poll. */ }
}
function mossEndVision() {
  mossRememberVision(null);
  mossEditor.job = null;
  mossRenderControls();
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
  void mossPollVision(job);
}
async function mossStartVision() {
  if (mossEditor.job || !mossGeometry().input_image_id) return;
  const context = mossContextKey(), draft = promptReverseDraft("moss_image");
  const issue = promptVisionServiceIssue(draft);
  if (issue) { mossStatus(issue); return; }
  const job = { context, id: "", cancel: false, fingerprint: mossVisionFingerprint() };
  mossEditor.job = job; mossRenderControls(); mossStatus("正在提交视觉布局任务…");
  try {
    const result = await request("/api/prompt-jobs", { method: "POST", body: JSON.stringify({
      ...mossVisionTarget(), service_id: draft.service, model_name: draft.model, seed: draft.seed || "random",
    }) });
    job.id = result.id;
    mossRememberVision(job);
    if (job.cancel) await request(`/api/prompt-jobs/${encodeURIComponent(job.id)}/cancel`, { method: "POST" });
    mossReceiveVision(job, result);
  } catch (error) {
    mossEndVision();
    if (job.context === mossContextKey()) mossStatus("布局识别失败：" + error.message);
  }
}
function mossReceiveVision(job, result) {
  if (mossEditor.job !== job) return;
  const current = job.context === mossContextKey();
  if (job.verify) {
    if (result.id !== job.id || Object.entries(job.verify).some(([key, value]) => result.settings?.[key] !== value)) {
      result = { status: "error", error: "原任务与当前布局不匹配，请重新识别。" };
    }
    job.verify = null;
    mossRenderControls();
  }
  if (["queued", "running", "stopping"].includes(result.status)) {
    if (current) mossStatus(job.cancel ? "正在取消识别…" : "正在识别参考图布局…");
    mossEditor.timer = setTimeout(() => mossPollVision(job), 1200);
    return;
  }
  if (current && !job.cancel) {
    if (result.status === "completed" && Array.isArray(result.result?.layout?.items)) {
      const { layout, caption, warnings } = result.result;
      mossEditor.draft = { layout, caption, warnings, context: job.context };
      mossStatus("视觉草案已就绪，检查布局后可应用。");
    } else mossStatus(result.error || "视觉识别已结束。");
  } else if (current) mossStatus(promptAssistantCancelNotice(result, false) || "识别已取消。");
  mossEndVision();
}
async function mossPollVision(job) {
  try { mossReceiveVision(job, await request(`/api/prompt-jobs/${encodeURIComponent(job.id)}`)); }
  catch (error) {
    if (mossEditor.job !== job) return;
    if (error.status === 404) {
      mossEndVision();
      if (job.context === mossContextKey()) mossStatus("原布局任务已不存在，请重新识别。");
      return;
    }
    if (job.context === mossContextKey()) mossStatus("读取任务失败，正在重试：" + error.message);
    mossEditor.timer = setTimeout(() => mossPollVision(job), 3000);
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
    mossEditor.geometry = key; mossEditor.draft = null; mossEditor.revision++;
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
  mossRestoreVision();
  const issue = mossVisionChoices();
  mossNode("mossVisionStart").disabled = Boolean(issue) || !reference || Boolean(mossEditor.job);
  mossNode("mossVisionHint").textContent = !reference ? "添加参考图后可用所选视觉服务识别布局。" : issue || "识别布局时，适配画布后的参考图将发送给所选视觉服务。";
  mossNode("mossVisionCancel").hidden = !mossEditor.job;
  mossNode("mossVisionCancel").disabled = Boolean(mossEditor.job?.cancel || mossEditor.job?.verify);
  mossShowCandidate();
}
function initializeMossWorkbench() {
  if (mossEditor.ready) return;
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
    <div class="moss-actions"><label class="button ghost compact">导入 JSON<input type="file" class="sr-only" id="mossImportFile" accept=".json,application/json"></label><button class="button ghost compact" type="button" id="mossExport">导出 JSON</button></div>
    <div class="parameter-grid"><label class="field"><span>视觉服务</span><select id="mossVisionService"></select></label><label class="field"><span>视觉模型</span><select id="mossVisionModel"></select></label></div>
    <div class="moss-actions"><button type="button" id="mossVisionStart" class="button ghost compact">识别参考图布局</button><button type="button" id="mossVisionCancel" class="button ghost compact" hidden>取消识别</button><button type="button" id="mossVisionRefresh" class="button ghost compact">刷新视觉服务</button></div>
    <small class="field-hint" id="mossVisionHint"></small>
    <div class="moss-vision-pending" id="mossCandidate" hidden><h3>候选布局</h3><div class="moss-stage" id="mossDraftStage" aria-hidden="true"></div><pre id="mossCandidateText"></pre><button type="button" class="button primary compact" id="mossApplyCandidate">应用布局与画面描述</button></div>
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
    mossEditor.items.splice(mossEditor.selected, 1); mossEditor.selected = Math.min(mossEditor.selected, mossEditor.items.length - 1);
    mossEdited(); mossDrawRegions();
  });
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
  on("mossVisionCancel", "click", async () => {
    const job = mossEditor.job; if (!job || job.verify) return;
    job.cancel = true; mossRememberVision(null); mossRenderControls();
    if (job.id) try { await request(`/api/prompt-jobs/${encodeURIComponent(job.id)}/cancel`, { method: "POST" }); }
    catch (error) { if (mossEditor.job === job) { job.cancel = false; mossRememberVision(job); mossStatus(error.message); mossRenderControls(); } }
  });
  on("mossApplyCandidate", "click", () => {
    const candidate = mossEditor.draft;
    if (candidate && candidate.context === mossContextKey()) { mossAccept(candidate); mossStatus("已应用布局。"); }
  });
  for (const [id,key] of [["mossVisionService","service"],["mossVisionModel","model"]]) on(id,"change", () => {
    promptReverseEdit(key, mossNode(id).value);
  });
  on("mossLayoutPanel", "toggle", async () => {
    if (mossNode("mossLayoutPanel").open && !promptReverseState.options) await promptReverseLoadOptions();
    mossRenderControls(); mossDrawRegions();
  });
  on("single_positive_prompt", "input", mossShowCandidate);
  for (const el of [ui.width, ui.height, document.querySelector('[data-single-path="resize_mode"]')]) el.addEventListener("change", mossRenderControls);
  mossEditor.ready = true; mossRenderControls(); mossDrawRegions();
}
