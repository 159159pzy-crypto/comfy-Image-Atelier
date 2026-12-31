/* Krea random composition state lives in the random workbench's profile draft.
 * The character and clothing sources belong to the shared Anima catalog. */
const kreaCastView = {
  library: null, loading: null, loadError: "", revision: 0, totals: new Map(),
  dialogSerial: 0, page: 1, group: "", folder: "", invalidCountFor: null, editingItem: null, busy: false,
  expandedGroups: new Set(),
  validatedImport: null, importRevision: 0, importFile: null, originalFileText: null, fileLoading: false,
  compatibility: null, compatibilityTimer: null,
};
const kreaCastLabels = { character: "人物", clothing: "服装", motif: "母题" };
const kreaCastButtonIds = { character: "kreaCastCharacters", clothing: "kreaCastClothing", motif: "openKreaMotifs" };
const castElement = id => document.getElementById(id);

const kreaWardrobeModes = { partial: "局部换装", replace: "整套替换", overlay: "叠加" };
function kreaWardrobeMode(value) {
  if (value.version !== undefined && ![1, 2].includes(value.version)
    || value.outfit_mode !== undefined && !["pool", "original"].includes(value.outfit_mode)
    || value.strip_character_clothing !== undefined && typeof value.strip_character_clothing !== "boolean"
    || value.wardrobe_mode !== undefined && (value.strip_character_clothing !== undefined
        || typeof value.wardrobe_mode !== "string" || !Object.hasOwn(kreaWardrobeModes, value.wardrobe_mode))) {
    throw new Error("换装方式未知或新旧选项冲突，请核对原稿");
  }
  return value.wardrobe_mode ?? (value.strip_character_clothing === false ? "overlay" : "replace");
}
function kreaCastSettings(value = {wardrobe_mode: "partial"}) {
  const wardrobe = kreaWardrobeMode(value);
  const pool = source => ({
    mode: source?.mode === "include" ? "include" : "all",
    ids: [...(source?.mode === "include" ? includedPoolIds(source) : new Set(source?.ids))], excluded_ids: [...new Set(source?.excluded_ids || [])],
  });
  const settings = {
    enabled: true, version: 2, people_count: value?.people_count ?? 1,
    ...(value.wardrobe_mode === undefined ? {strip_character_clothing: wardrobe === "replace"} : {wardrobe_mode: wardrobe}),
    character_pool: pool(value?.character_pool), clothing_pool: pool(value?.clothing_pool), motif_pool: pool(value?.motif_pool),
  };
  for (const section of Object.keys(kreaCastLabels)) {
    const existing = value?.[section + "_mode"];
    const legacyOriginal = section === "clothing" && value?.outfit_mode === "original";
    settings[section + "_mode"] = ["off", "pool", "fixed"].includes(existing) ? existing : legacyOriginal ? "off" : "pool";
    settings[section + "_fixed"] = typeof value?.[section + "_fixed"] === "string" ? value[section + "_fixed"] : "";
  }
  const migrated = typeof value?.motif_composition_fixed !== "string" && /\{\{[^{}]+\}\}/.test(settings.motif_fixed);
  settings.motif_composition_fixed = migrated ? settings.motif_fixed : value?.motif_composition_fixed || "";
  settings.motif_composition_version = migrated || value?.motif_composition_version === 1 ? 1 : 2;
  return settings;
}
function kreaFixedKey(section, settings) {
  return section === "motif" && settings.character_mode !== "off" ? "motif_composition_fixed" : section + "_fixed";
}
function kreaCastActive() {
  return draft?.krea_cast?.enabled === true && modelProfileDirectory?.randomMode(currentProfile(), castElement("mossPromptSource")?.value) === "krea_cards"
    && !(typeof singleWorkbenchActive === "function" && singleWorkbenchActive());
}
function kreaCastUsesCatalog(section) {
  return (section === "character" || section === "clothing") && kreaCastActive();
}
function kreaCastChanged() {
  updatePoolOverview();
  updateGenerationAvailability();
  schedulePersist();
}
function kreaCastPoolKey(section, pool) {
  return JSON.stringify([section, pool.mode, pool.ids, pool.excluded_ids]);
}
function kreaCastFilterCandidates(section, keep) {
  const prune = settings => {
    const selection = settings?.krea_cast?.[section + "_pool"];
    if (selection) for (const key of ["ids", "excluded_ids"]) selection[key] = (selection[key] || []).filter(keep);
  };
  if (["krea2", "moss_image"].includes(currentProfile())) prune(draft);
  for (const profile of ["krea2", "moss_image"]) {
    prune(profileDrafts[profile]);
    const saved = typeof singleWorkbenchState !== "undefined" && singleWorkbenchState.drafts?.random?.[profile];
    prune(saved?.settings); prune(saved?.profileDrafts?.[profile]);
  }
}
function kreaCastCatalogChanged(section, removed, refresh) {
  kreaCastView.totals.clear();
  kreaCastView.compatibility = null;
  if (removed.length) {
    const ids = new Set(removed);
    kreaCastFilterCandidates(section, id => !ids.has(id));
  }
  if (!kreaCastActive()) return;
  renderKreaCast();
  if (refresh && section === activeSection && ui.poolDrawer.classList.contains("open")) {
    const revision = poolContextRevision;
    void Promise.all([loadFavorites(section), loadCustomGroups(section)]).then(() => {
      if (revision === poolContextRevision && section === activeSection && kreaCastActive()) return loadPool();
    }).catch(error => toast(error.message));
  }
}
function kreaCastCount(section, eligibleOnly = true) {
  const pool = draft.krea_cast[section + "_pool"];
  if (section === "motif") {
    if (!kreaCastView.library) return null;
    if (eligibleOnly && kreaCastView.compatibility?.report) return kreaCastView.compatibility.report.eligible;
    const ids = pool.mode === "all" ? new Set(pool.excluded_ids) : includedPoolIds(pool);
    let total = 0;
    for (const item of kreaCastView.library.items) {
      if (eligibleOnly && (draft.krea_cast.character_mode === "off" ? !kreaMotifHasScene(item.text) : !item.composition_text)) continue;
      if (pool.mode === "all" ? !ids.has(item.id) : ids.has(item.id)) total++;
    }
    return total;
  }
  return kreaCastView.totals.get(kreaCastPoolKey(section, pool))?.count ?? null;
}
function kreaCastLines(text) {
  return text.split(/\r?\n/).filter(line => line.trim());
}
function kreaCastPeople(settings) {
  if (settings.character_mode === "off") return 0;
  return settings.character_mode === "fixed" ? kreaCastLines(settings.character_fixed).length : settings.people_count;
}
function kreaMotifHasScene(text) {
  return /[\p{L}\p{N}]/u.test((text || "").replace(/\{\{[^{}]+\}\}/g, ""));
}
function singleKreaMotifs() { return !!globalThis.SinglePoolUI?.current("motif"); }
function singleKreaMotifText(text) {
  if (!text.includes("{{")) return text;
  // Treat adjacent slots as one gap without rewriting whitespace elsewhere in the prose.
  const slotRun = /[ \t]*(?:\{\{[^{}]+\}\}[ \t]*)+/g;
  const withoutSlots = text.replace(slotRun, (slot, offset, original) => {
    const left = original[offset - 1], right = original[offset + slot.length];
    if (!left || !right || !/[ \t]/.test(slot)) return "";
    if (/[\s([{]/.test(left) || /[\s.,;:!?)\]}，。！？]/.test(right)) return "";
    return " ";
  }).trim();
  return /[\p{L}\p{N}]/u.test(withoutSlots) ? withoutSlots : "";
}
function kreaFixedMotifIssue(text) {
  if (!text.trim()) return "请填写固定母题。";
  if ([...text].length > 20000) return "母题正文不能超过 20000 个字符。";
  const slots = [...text.matchAll(/\{\{([^{}]+)\}\}/g)].map(match => match[1]);
  if (/\{\{|\}\}/.test(text.replace(/\{\{[^{}]+\}\}/g, ""))) return "母题占位符的双花括号不完整。";
  const seen = new Set();
  for (const slot of slots) {
    if (!/^(?:cast|character|name|aspect|outfit(?::(?:full|upper|lower|dress|legs|shoes|acc))?)$/.test(slot)) return `未知母题占位符 {{${slot}}}。`;
    if (seen.has(slot) && !["name", "aspect"].includes(slot)) return `母题占位符 {{${slot}}} 只能使用一次。`;
    seen.add(slot);
  }
  const clothes = slots.filter(slot => slot.startsWith("outfit"));
  if (seen.has("cast") && (seen.has("character") || clothes.length)) return "{{cast}} 不能与人物或服装占位符混用。";
  if (clothes.length > 1 && (seen.has("outfit") || seen.has("outfit:full"))) return "整套服装不能与局部服装占位符混用。";
  return "";
}
function kreaCastAxisIssue(section) {
  const settings = draft.krea_cast;
  const mode = settings[section + "_mode"];
  const soloMotif = settings.character_mode === "off";
  if (section === "motif" && soloMotif && mode === "off") return "请开启人物或母题。";
  if (mode === "off" || (section === "clothing" && soloMotif)) return "";
  if (mode === "fixed") {
    if (section === "motif") {
      const body = settings[kreaFixedKey(section, settings)] || "";
      if (!soloMotif && !body.trim()) return "请填写固定母题的组合正文。";
      return kreaFixedMotifIssue(body) || (soloMotif && !kreaMotifHasScene(body) ? "人物已关闭，请在母题中填写可独立生成的正文。" : "");
    }
    const count = kreaCastLines(settings[section + "_fixed"]).length;
    if (!count) return section === "character" ? "请每行填写一位固定人物。" : "请填写固定服装。";
    const people = kreaCastPeople(settings);
    if (section === "clothing" && people > 0 && count !== 1 && count !== people) return `当前 ${people} 位人物，请填写 1 行共用服装，或按顺序填写 ${people} 行。`;
    return "";
  }
  if (section === "motif") {
    if (kreaCastView.loadError) return kreaCastView.loadError;
    if (!kreaCastView.library) return "正在读取母题库。";
    if (!kreaCastView.library.items.length) return "母题库为空，请新建或导入母题。";
    const check = kreaCastView.compatibility;
    if (check && !check.report) return "正在核对母题兼容条件。";
    if (check?.report?.error) return check.report.error;
    if (!kreaCastCount("motif")) return soloMotif ? "请至少选择一篇带独立正文的母题。" : "请至少选择一篇有组合正文的兼容母题。";
    return "";
  }
  if (section === "character" && (kreaCastView.invalidCountFor === settings || !Number.isSafeInteger(settings.people_count) || settings.people_count < 1)) return "请填写大于零的整数人数。";
  const entry = kreaCastView.totals.get(kreaCastPoolKey(section, settings[section + "_pool"]));
  if (entry?.error) return entry.error;
  if (entry?.count === undefined) return "正在核对可抽选的候选项。";
  if (section === "character" && entry.count < settings.people_count) return `需要 ${settings.people_count} 位不同人物，当前可用 ${entry.count} 位。`;
  if (section === "clothing" && !entry.count) return "请至少选择一套服装，或关闭服装卡使用人物原装。";
  return "";
}
function refreshKreaCompatibility() {
  const cast = draft.krea_cast;
  if (cast.motif_mode !== "pool" || !kreaCastView.library) {
    kreaCastView.compatibility = null;
    clearTimeout(kreaCastView.compatibilityTimer);
    return;
  }
  const payload = {model_profile: currentProfile(), width: Number(castElement("width").value),
    height: Number(castElement("height").value), krea_cast: cast, lora_managed_triggers: draft.managedTriggers || []};
  if (payload.model_profile === "moss_image") payload.prompt_source = "krea_cards";
  const body = JSON.stringify(payload);
  if (kreaCastView.compatibility?.body === body) return;
  clearTimeout(kreaCastView.compatibilityTimer);
  const entry = {body, report: null};
  kreaCastView.compatibility = entry;
  kreaCastView.compatibilityTimer = setTimeout(async () => {
    if (kreaCastView.compatibility !== entry) return;
    try { entry.report = await request("/api/krea-cast/compatibility", {method: "POST", body}); }
    catch (error) { entry.report = {eligible: 0, error: error.message}; }
    if (kreaCastActive() && kreaCastView.compatibility === entry) {
      renderKreaCast(); updateGenerationAvailability();
    }
  }, 160);
}
function kreaCastIssue() {
  if (!kreaCastActive()) return "";
  return Object.keys(kreaCastLabels).map(kreaCastAxisIssue).find(Boolean) || "";
}
function kreaCastRefreshTotals() {
  for (const section of ["character", "clothing"]) {
    if (draft.krea_cast[section + "_mode"] !== "pool" || draft.krea_cast.character_mode === "off") continue;
    const selection = draft.krea_cast[section + "_pool"];
    const key = kreaCastPoolKey(section, selection);
    if (kreaCastView.totals.has(key)) continue;
    if (kreaCastView.totals.size > 50) kreaCastView.totals.clear();
    const entry = {};
    kreaCastView.totals.set(key, entry);
    request(`/api/pools/${section}/query`, {
      method: "POST", body: JSON.stringify({model_profile: "anima", krea_cast: true, page: 1, limit: 1, selection_state: selection}),
    }).then(result => { entry.count = result.selected_total; }).catch(error => { entry.error = `${kreaCastLabels[section]}池读取失败：${error.message}`; }).finally(() => {
      if (!kreaCastActive() || kreaCastView.totals.get(key) !== entry) return;
      renderKreaCast();
      updateGenerationAvailability();
    });
  }
}
function renderKreaCast() {
  const panel = castElement("kreaCastControls");
  if (!panel) return;
  const active = kreaCastActive();
  panel.hidden = !active;
  const peopleSection = document.querySelector(".people-section");
  if (peopleSection) peopleSection.hidden = active || currentProfile() === "moss_image";
  if (!active) {
    const count = castElement("kreaCastPeopleCount");
    if (count) count.disabled = true;
    return;
  }
  const settings = draft.krea_cast;
  refreshKreaCompatibility();
  const people = kreaCastPeople(settings);
  const layout = initializeDimensionLayout(castElement("kreaCastAxes"));
  for (const section of Object.keys(kreaCastLabels)) {
    const row = castElement("kreaCastAxis-" + section);
    if (!row) continue;
    const mode = settings[section + "_mode"];
    const paused = section === "clothing" && settings.character_mode === "off";
    const changed = displayDimensionMode(row, mode);
    row.classList.toggle("cast-paused", paused);
    row.querySelectorAll("[data-mode], [data-manage]").forEach(button => { button.disabled = paused; });
    const total = kreaCastCount(section, false);
    const selection = settings[section + "_pool"];
    const selected = total ?? (selection.mode === "include" ? includedPoolIds(selection).size : null);
    row.querySelector(".dimension-heading small").textContent = selected === null ? "整个词库" : `${selected} 项已选`;
    const count = row.querySelector("[data-count]");
    count.disabled = section !== "character" || mode !== "pool";
    const unfinished = section === "character" && typeof draftNumbers !== "undefined" ? draftNumbers?.edit("krea_cast.people_count") : undefined;
    if (unfinished !== undefined && document.activeElement !== count) count.value = unfinished;
    else if (count.disabled || document.activeElement !== count && kreaCastView.invalidCountFor !== settings) {
      count.value = section === "character" && mode !== "fixed" ? settings.people_count : section === "motif" ? 1 : people;
    }
    const note = row.querySelector(".mode-note");
    if (paused) note.textContent = "人物关闭，穿搭已暂停";
    else if (section === "clothing") note.textContent = mode === "off" ? "使用人物原装" : mode === "pool" ? "每人一套，优先不同款" : "一行共用，多行逐人搭配";
    else if (section === "motif") {
      const report = kreaCastView.compatibility?.report;
      note.textContent = mode === "off" ? "使用人物与穿搭生成" : mode === "pool"
        ? report ? `本次 ${report.eligible} 篇可用` : "正在核对兼容条件"
        : settings.character_mode === "off" ? "固定原始正文" : "固定组合正文";
      note.title = Object.entries(report?.reasons || {}).map(([reason, n]) => `${reason}（${n} 篇）`).join("\n");
    }
    else note.textContent = mode === "off" ? "仅使用母题" : mode === "fixed" ? `${people} 位固定人物` : "同图人物不重复";
    const input = row.querySelector("[data-fixed]");
    input.disabled = mode !== "fixed" || paused;
    const value = settings[kreaFixedKey(section, settings)] || "", valueChanged = input.value !== value;
    if (section === "motif") {
      const label = settings.character_mode === "off" ? "固定原始正文" : "固定组合正文";
      input.placeholder = label; input.setAttribute("aria-label", label);
    }
    if (valueChanged && !input.dimensionComposing) input.value = value;
    const issue = kreaCastAxisIssue(section);
    const status = row.querySelector("[role=status]");
    if (status.textContent !== issue) status.textContent = issue;
    status.hidden = !issue;
    if (changed) positionDimensionIndicator(row, { immediate: !layout.observed.has(row) });
    if (changed || valueChanged || input.dimensionPromptMotion?.pending) syncDimensionPromptHeight(input, { keepCaret: document.activeElement === input });
    if (layout.observer && !layout.observed.has(row)) { layout.observed.add(row); layout.observer.observe(row); }
  }
  const wardrobe = castElement("kreaCastWardrobe");
  wardrobe.disabled = settings.character_mode === "off" || settings.clothing_mode === "off";
  wardrobe.closest("label").hidden = wardrobe.disabled;
  wardrobe.value = kreaWardrobeMode(settings);
  const emptyActions = castElement("kreaCastEmptyMotif");
  const focusInEmptyActions = emptyActions.contains(document.activeElement);
  emptyActions.hidden = !(settings.motif_mode === "pool" && kreaCastView.library?.items.length === 0 && !kreaCastView.loadError);
  if (emptyActions.hidden && focusInEmptyActions) castElement("openKreaMotifs").focus({ preventScroll: true });
  if (settings.motif_mode === "pool" && !kreaCastView.library && !kreaCastView.loading && !kreaCastView.loadError) void loadKreaMotifs();
  kreaCastRefreshTotals();
}
async function loadKreaMotifs({ throwOnError = false } = {}) {
  const revision = ++kreaCastView.revision;
  kreaCastView.loadError = "";
  kreaCastView.loading = request("/api/krea-motifs");
  try {
    const library = await kreaCastView.loading;
    if (revision === kreaCastView.revision) { kreaCastView.library = library; kreaCastView.compatibility = null; }
  } catch (error) {
    if (revision === kreaCastView.revision) kreaCastView.loadError = "母题库读取失败：" + error.message;
    if (throwOnError) throw error;
  } finally {
    if (revision === kreaCastView.revision) {
      kreaCastView.loading = null;
      if (kreaCastActive()) {
        renderKreaCast(); renderKreaMotifs(); updateGenerationAvailability();
      } else if (singleKreaMotifs()) renderKreaMotifs();
    }
  }
}
function kreaCastNode(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}
function kreaCastAction(text, action) {
  const button = kreaCastNode("button", text, "button ghost compact");
  button.type = "button";
  button.addEventListener("click", action);
  return button;
}
function kreaMotifShow(id, { immediate = false, focusTarget } = {}) {
  const dialog = castElement(id);
  if (id === "kreaMotifsDialog") {
    setPoolMoreSelection(false, { menu: castElement("kreaMotifMoreSelection"), immediate: true });
    showPoolSelectionFeedback(castElement("kreaMotifSelectionFeedback"), "");
  }
  dialog.dataset.motifSession = String(++kreaCastView.dialogSerial);
  dialog.dataset.motifOpener = document.activeElement?.id || "";
  // Let showModal focus the active category directly during an in-place switch.
  if (focusTarget) focusTarget.autofocus = true;
  try { motionDialog(dialog, true, { immediate }); }
  finally { if (focusTarget) focusTarget.autofocus = false; }
  const body = dialog.querySelector(".motif-form-body");
  if (body) body.scrollTop = 0;
}
function kreaMotifHide(id, session = null) {
  const dialog = castElement(id);
  if (session !== null && session !== dialog.dataset.motifSession) return;
  motionDialog(dialog, false);
}
function restoreKreaMotifFocus(openerId) {
  const opener = castElement(openerId);
  const pool = castElement("kreaMotifsDialog");
  const fallback = castElement(pool.open ? "kreaMotifSearch" : "openKreaMotifs");
  (opener?.getClientRects().length && !opener.disabled ? opener : fallback).focus({ preventScroll: true });
}
const kreaMotifFolderCache = new WeakMap();
const kreaMotifPersonalCache = new WeakMap();
function kreaMotifFolders(library, personal = false) {
  const cache = personal ? kreaMotifPersonalCache : kreaMotifFolderCache;
  if (cache.has(library)) return cache.get(library);
  const roots = [], ordered = [], itemFolders = new Map();
  const groups = personal ? library.folders || [] : library.groups;
  const byId = new Map(groups.map(group => [group.id, { ...group, children: [], count: 0 }]));
  for (const node of byId.values()) (byId.get(node.parentId)?.children || roots).push(node);
  function visit(node, ancestors) {
    node.path = [...ancestors, node.id];
    node.label = node.path.map(id => byId.get(id).name).join(" / ");
    ordered.push(node);
    for (const child of node.children) visit(child, node.path);
  }
  for (const root of roots) visit(root, []);
  for (const item of library.items) {
    const assigned = personal ? item.folder_ids || [] : item.group_ids;
    const ids = new Set(assigned.flatMap(id => byId.get(id)?.path || []));
    itemFolders.set(item.id, ids);
    for (const id of ids) byId.get(id).count++;
  }
  const index = { byId, roots, ordered, itemFolders };
  cache.set(library, index);
  return index;
}
function kreaMotifGroupOptions(select, first, nodes, selected) {
  select.replaceChildren(new Option(first, ""), ...nodes.map(node => new Option(node.label, node.id)));
  select.value = selected || "";
}
function kreaMotifTreeFocus(tree, id) {
  const rows = [...tree.querySelectorAll('[role="treeitem"]')];
  const target = rows.find(row => row.dataset.groupId === id) || rows.find(row => row.tabIndex === 0) || rows[0];
  if (target) {
    for (const row of rows) row.tabIndex = row === target ? 0 : -1;
    target.focus({ preventScroll: true });
    target.scrollIntoView({ block: "nearest" });
  }
}
function renderKreaMotifTree(index, total) {
  const tree = castElement("kreaMotifGroupFilter");
  const expanded = kreaCastView.expandedGroups, selected = kreaCastView.group;
  const key = JSON.stringify([selected, [...expanded]]);
  if (tree.motifIndex === index && tree.dataset.key === key) return;
  tree.motifIndex = index;
  tree.dataset.key = key;
  const focused = tree.contains(document.activeElement) ? document.activeElement.closest('[role="treeitem"]')?.dataset.groupId : undefined;
  const rows = [];
  function append(node, level) {
    const id = node?.id || "", name = node?.name || "全部母题";
    const row = kreaCastNode("div", undefined, "favorite-tree-row" + (id === selected ? " active" : ""));
    row.setAttribute("role", "treeitem");
    row.dataset.groupId = id;
    row.dataset.parentId = node?.parentId || "";
    row.style.setProperty("--tree-depth", level - 1);
    row.setAttribute("aria-level", String(level));
    row.setAttribute("aria-selected", String(id === selected));
    row.setAttribute("aria-label", name);
    row.tabIndex = -1;
    if (node?.children.length) {
      const open = expanded.has(id);
      row.setAttribute("aria-expanded", String(open));
      const toggle = kreaCastAction("›", () => {
        if (open) expanded.delete(id); else expanded.add(id);
        renderKreaMotifs();
        kreaMotifTreeFocus(tree, id);
      });
      toggle.className = "tree-disclosure";
      toggle.setAttribute("aria-label", (open ? "收起" : "展开") + name);
      toggle.tabIndex = -1;
      row.append(toggle);
    } else {
      row.append(kreaCastNode("span", undefined, "tree-spacer"));
    }
    const select = kreaCastAction(undefined, () => {
      const mobileOpen = castElement("kreaMotifSidebar").classList.contains("mobile-open");
      if (mobileOpen) setKreaMotifGroupsOpen(false);
      kreaCastView.group = id;
      kreaCastView.page = 1;
      castElement("kreaMotifList").scrollTop = 0;
      renderKreaMotifs();
      if (!mobileOpen) kreaMotifTreeFocus(tree, id);
    });
    select.className = "group-select";
    select.tabIndex = -1;
    select.setAttribute("aria-label", name);
    select.append(kreaCastNode("span", name), kreaCastNode("small", String(node?.count ?? total)));
    row.append(select);
    rows.push(row);
    if (node && expanded.has(id)) for (const child of node.children) append(child, level + 1);
  }
  append(null, 1);
  for (const root of index.roots) append(root, 1);
  tree.replaceChildren(...rows);
  (rows.find(row => row.dataset.groupId === selected) || rows[0]).tabIndex = 0;
  if (focused !== undefined) kreaMotifTreeFocus(tree, focused);
}
function handleKreaMotifTreeKey(event) {
  const row = event.target.closest('[role="treeitem"]');
  if (!row) return;
  const tree = event.currentTarget, rows = [...tree.children], pos = rows.indexOf(row);
  const open = row.getAttribute("aria-expanded"), id = row.dataset.groupId;
  let next;
  switch (event.key) {
    case "ArrowUp": next = rows[pos - 1]; break;
    case "ArrowDown": next = rows[pos + 1]; break;
    case "Home": next = rows[0]; break;
    case "End": next = rows.at(-1); break;
    case "ArrowRight":
      if (open === "false") row.querySelector(".tree-disclosure").click();
      else if (open === "true" && rows[pos + 1]?.dataset.parentId === id) next = rows[pos + 1];
      break;
    case "ArrowLeft":
      if (open === "true") row.querySelector(".tree-disclosure").click();
      else if (row.dataset.parentId) next = rows.find(r => r.dataset.groupId === row.dataset.parentId);
      break;
    case "Enter": case " ":
      (event.target.closest("button") || row.querySelector(".group-select")).click();
      break;
    default: return;
  }
  event.preventDefault();
  if (next) kreaMotifTreeFocus(tree, next.dataset.groupId);
}
function setKreaMotifGroupsOpen(open, immediate = false) {
  const sidebar = castElement("kreaMotifSidebar");
  const toggle = castElement("kreaMotifToggleGroups");
  if (!open && sidebar.contains(document.activeElement) && matchMedia("(max-width: 620px)").matches) {
    toggle.focus({ preventScroll: true });
  }
  setPoolSidebarOpen(open, { sidebar, toggle, label: "母题分组", immediate });
  castElement("kreaMotifList").inert = open;
  if (open) kreaMotifTreeFocus(castElement("kreaMotifGroupFilter"), kreaCastView.group);
}
function appendKreaMotifCover(container, item, loading) {
  if (typeof item?.cover_url !== "string" || !/^\/api\/(?:krea-motifs\/covers\/[\w-]+|entry-covers\/[a-f0-9]{64})\.webp$/.test(item.cover_url)) return;
  const cover = kreaCastNode("img", undefined, "motif-cover");
  cover.alt = item.title + "的封面";
  cover.loading = loading;
  cover.decoding = "async";
  cover.addEventListener("error", () => cover.remove(), { once: true });
  cover.src = item.cover_url;
  container.append(cover);
}
function kreaMotifLabel(item, groupNames, checkboxId, single, insertText) {
  const label = kreaCastNode("label", undefined, "krea-prompt-copy motif-summary");
  label.htmlFor = checkboxId;
  appendKreaMotifCover(label, item, "lazy");
  const details = kreaCastNode("span", undefined, "motif-details");
  const title = kreaCastNode("strong", item.title);
  title.id = checkboxId + "-title";
  details.append(title);
  if (item.author || item.adapted) {
    const credit = item.adapted
      ? (item.author ? "适龄改编 · 原作：" + item.author : "适龄改编")
      : "作者：" + item.author;
    details.append(kreaCastNode("span", credit, "motif-credit"));
  }
  if (groupNames.length) {
    const groups = kreaCastNode("span", undefined, "motif-categories");
    for (const name of groupNames) groups.append(kreaCastNode("span", name));
    details.append(groups);
  }
  const mixed = !single && draft.krea_cast.character_mode !== "off";
  details.append(kreaCastNode("span", mixed && item.composition_text ? item.composition_text : item.text, "krea-prompt-body"));
  if (mixed && !item.composition_text) details.append(kreaCastNode("small", "缺少组合正文，仅可独立使用。"));
  if (single && !insertText) details.append(kreaCastNode("small", "此母题仅含模板占位符，没有可插入的正文。"));
  if (!single && item.weight !== 1) details.append(kreaCastNode("em", `权重 ${item.weight}`));
  label.append(details);
  return label;
}
function kreaMotifResults(library, folders, selection, { query, group, folder, selectedOnly, favoritesOnly, page }) {
  const personal = folder && kreaMotifFolders(library, true);
  const ids = selection.mode === "all" ? new Set(selection.excluded_ids) : includedPoolIds(selection);
  const included = id => selection.mode === "all" ? !ids.has(id) : ids.has(id);
  const matches = [], selectedMatches = [];
  let selectedTotal = 0;
  for (const item of library.items) {
    const checked = included(item.id);
    if (checked) selectedTotal++;
    if (personal && !personal.itemFolders.get(item.id).has(folder)) continue;
    if ((group && !folders.itemFolders.get(item.id).has(group)) || (favoritesOnly && !item.favorite) || (selectedOnly && !checked)) continue;
    if (query && ![item.title, item.author, item.text, item.composition_text, ...item.group_ids.map(id => folders.byId.get(id)?.label)]
      .some(value => value?.toLocaleLowerCase().includes(query))) continue;
    matches.push(item);
    if (checked) selectedMatches.push(item.id);
  }
  const pages = Math.max(1, Math.ceil(matches.length / 32));
  page = Math.max(1, Math.min(page, pages));
  const pageItems = matches.slice((page - 1) * 32, page * 32);
  const selectedPage = pageItems.filter(item => included(item.id)).map(item => item.id);
  return { matches, selectedMatches, selectedTotal, page, pages, pageItems, selectedPage, included };
}
function renderKreaMotifs({ selectionOnly = false } = {}) {
  const dialog = castElement("kreaMotifsDialog");
  const single = singleKreaMotifs();
  if (!dialog.open || !(single || kreaCastActive())) return;
  const library = kreaCastView.library;
  const list = castElement("kreaMotifList");
  const status = castElement("kreaMotifListStatus");
  const selectionLabel = castElement("kreaMotifSelectionLabel");
  if (!library || kreaCastView.loadError) {
    selectionLabel.textContent = "";
    castElement("kreaMotifPage").textContent = "";
    for (const id of ["kreaMotifPrev", "kreaMotifNext", "kreaMotifSelectMatches", "kreaMotifDeselectPage", "kreaMotifDeselectMatches"]) castElement(id).disabled = true;
    list.replaceChildren(); status.textContent = kreaCastView.loadError || "读取中…"; return;
  }
  const selection = single ? { mode: "include", ids: [...SinglePoolUI.ids()], excluded_ids: [] } : draft.krea_cast.motif_pool;
  const query = castElement("kreaMotifSearch").value.trim().toLocaleLowerCase();
  const folders = kreaMotifFolders(library);
  if (!folders.byId.has(kreaCastView.group)) kreaCastView.group = "";
  const group = kreaCastView.group;
  renderKreaMotifTree(folders, library.items.length);
  const personal = kreaMotifFolders(library, true);
  if (!personal.byId.has(kreaCastView.folder)) kreaCastView.folder = "";
  kreaMotifGroupOptions(castElement("kreaMotifFolderFilter"), "不限收藏夹", personal.ordered, kreaCastView.folder);
  const selectedOnly = castElement("kreaMotifSelectedOnly").checked;
  const favoritesOnly = castElement("kreaMotifFavOnly").checked;
  const { matches, selectedMatches, selectedTotal, page, pages, pageItems, selectedPage, included } =
    kreaMotifResults(library, folders, selection, { query, group, folder: kreaCastView.folder, selectedOnly, favoritesOnly, page: kreaCastView.page });
  const feedback = castElement("kreaMotifSelectionFeedback");
  if (!selectionOnly) showPoolSelectionFeedback(feedback, "");
  const session = dialog.dataset.motifSession;
  const actionCurrent = () => dialog.open && dialog.dataset.motifSession === session && kreaCastView.library === library &&
    (single ? singleKreaMotifs() : kreaCastActive() && draft.krea_cast.motif_pool === selection);
  const selectMatches = castElement("kreaMotifSelectMatches");
  selectMatches.disabled = matches.length === selectedMatches.length;
  selectMatches.onclick = () => {
    if (single || selectMatches.disabled || !actionCurrent()) return;
    if (!setPoolItemsSelected(selection, matches.map(item => item.id), true)) return;
    kreaCastChanged(); renderKreaMotifs({ selectionOnly: true });
  };
  for (const [id, targets] of [["kreaMotifDeselectPage", selectedPage], ["kreaMotifDeselectMatches", selectedMatches]]) {
    const button = castElement(id);
    button.disabled = !targets.length;
    button.onclick = () => {
      if (single || button.disabled || !actionCurrent()) return;
      setPoolMoreSelection(false, { menu: castElement("kreaMotifMoreSelection"), immediate: true, restoreFocus: true });
      const removed = setPoolItemsSelected(selection, targets, false);
      if (!removed) return;
      kreaCastChanged(); renderKreaMotifs({ selectionOnly: true });
      showPoolSelectionFeedback(feedback, `已取消 ${removed} 项`);
    };
  }
  kreaCastView.page = page;
  status.textContent = `${matches.length} 条匹配 · 匹配中已选 ${selectedMatches.length} 条 · 全池已选 ${selectedTotal} 条`;
  selectionLabel.textContent = `已选择 · ${selectedTotal} 项${!single && draft.krea_cast.character_mode === "off" ? ` · ${kreaCastCount("motif")} 篇可独立生成` : ""}`;
  castElement("kreaMotifPage").textContent = `${kreaCastView.page} / ${pages}`;
  castElement("kreaMotifPrev").disabled = kreaCastView.page <= 1;
  castElement("kreaMotifNext").disabled = kreaCastView.page >= pages;
  if (selectionOnly && !selectedOnly) {
    for (const check of list.querySelectorAll('input[type="checkbox"]')) {
      check.checked = included(check.value);
      if (single) check.disabled = !check.checked && check.dataset.emptyMotif === "true";
      check.closest("article").classList.toggle("selected", check.checked);
    }
    return;
  }
  const scrollTop = list.scrollTop;
  const focusedControl = list.contains(document.activeElement) ? document.activeElement.id : "";
  list.replaceChildren(...pageItems.map(item => {
    const row = kreaCastNode("article", undefined, "krea-prompt-row" + (included(item.id) ? " selected" : ""));
    const check = kreaCastNode("input");
    check.type = "checkbox"; check.checked = included(item.id); check.value = item.id;
    row.dataset.itemId = item.id;
    const insertText = single ? singleKreaMotifText(item.text) : "";
    if (single) {
      check.dataset.emptyMotif = String(!insertText);
      check.disabled = !insertText && !check.checked;
      row.addEventListener("click", event => {
        if (!check.disabled && !event.target.closest("button, input, label")) check.click();
      });
    }
    check.addEventListener("change", () => {
      if (!actionCurrent()) return;
      if (single) SinglePoolUI.toggle(item.id, insertText);
      else { setPoolItemsSelected(selection, [item.id], check.checked); kreaCastChanged(); }
      renderKreaMotifs({ selectionOnly: true });
    });
    check.id = "motif-select-" + item.id;
    check.setAttribute("aria-labelledby", check.id + "-title");
    const groupNames = [...new Set([...folders.itemFolders.get(item.id)].map(id => folders.byId.get(id).name))];
    const label = kreaMotifLabel(item, groupNames, check.id, single, insertText);
    const actions = kreaCastNode("div", undefined, "krea-prompt-tools");
    const favorite = kreaCastAction(item.favorite ? "★" : "☆", () => mutateKreaMotif("kreaMotifListStatus", async () => {
      await motifRequest("/items/" + encodeURIComponent(item.id), "PATCH", {favorite: !item.favorite, entry_revision: item.entry_revision});
    }));
    favorite.dataset.storageWrite = "krea_motifs";
    favorite.id = "motif-favorite-" + item.id;
    favorite.setAttribute("aria-label", (item.favorite ? "取消收藏 " : "收藏 ") + item.title);
    const edit = kreaCastAction("编辑", () => openKreaMotifEditor(item));
    edit.id = "motif-edit-" + item.id;
    actions.append(favorite, edit, kreaCastAction("删除", () => {
      if (window.confirm(`删除母题“${item.title}”？将移除正文、收藏和分组关联，已选候选也会移除。已接收的批次和历史保持不变。`)) void mutateKreaMotif("kreaMotifListStatus", async () => {
        await motifRequest("/items/" + encodeURIComponent(item.id) + "?entry_revision=" + encodeURIComponent(item.entry_revision), "DELETE");
        return [item.id];
      });
    }));
    actions.lastElementChild.id = "motif-delete-" + item.id;
    actions.lastElementChild.dataset.storageWrite = "krea_motifs";
    row.append(check, label, actions); return row;
  }));
  if (!matches.length) list.append(kreaCastNode("p", library.items.length ? "没有符合筛选条件的母题。" : "还没有母题。可以新建一篇，或批量导入 JSON、CSV 文件。", "inline-empty"));
  if (selectionOnly) list.scrollTop = scrollTop;
  if (focusedControl) restoreKreaMotifFocus(focusedControl);
}
function motifRequest(path, method, body) {
  return request("/api/krea-motifs" + path, { method, ...(body === undefined ? {} : {body: JSON.stringify(body)}) });
}
async function mutateKreaMotif(statusId, action) {
  if (kreaCastView.busy) return;
  kreaCastView.busy = true;
  const status = castElement(statusId);
  const dialog = status.closest("dialog");
  const session = dialog.dataset.motifSession;
  try {
    const removed = await action(session) || [];
    await loadKreaMotifs();
    if (typeof sharedFavoritesChanged === "function") {
      sharedFavoritesChanged({ model_profile: "krea2", section: "motif", deletedItemIds: removed, refresh: false });
    } else if (removed.length) {
      kreaCastFilterCandidates("motif", id => !removed.includes(id));
      schedulePersist();
    }
    if (removed.length && kreaCastActive()) kreaCastChanged();
  } catch (error) {
    if (dialog.open && dialog.dataset.motifSession === session) {
      status.dataset.state = "error";
      status.textContent = error.message;
    }
  } finally { kreaCastView.busy = false; }
}
function updateKreaMotifSave() {
  const title = castElement("kreaMotifTitle"), text = castElement("kreaMotifText");
  const min = castElement("motifPeopleMin"), max = castElement("motifPeopleMax");
  max.setCustomValidity(min.value && max.value && min.valueAsNumber > max.valueAsNumber ? "最多人数须大于或等于最少人数" : "");
  castElement("kreaMotifSave").disabled = !title.value.trim() || !text.value.trim() || !castElement("kreaMotifWeight").validity.valid;
}
function selectMotifBodyTab(composition, focus = false) {
  for (const [name, active] of [["Original", !composition], ["Composition", composition]]) {
    const tab = castElement("motif" + name + "Tab");
    tab.setAttribute("aria-selected", String(active)); tab.tabIndex = active ? 0 : -1;
    castElement("motif" + name + "Panel").hidden = !active;
    if (focus && active) tab.focus();
  }
}
function openKreaMotifEditor(item = null) {
  kreaCastView.editingItem = item;
  const identity = castElement("kreaMotifIdentity");
  identity.value = item?.id || "";
  identity.closest("label").hidden = !item;
  castElement("kreaMotifEditorHeading").textContent = item ? "编辑母题" : "新建母题";
  castElement("kreaMotifTitle").value = item?.title || "";
  castElement("kreaMotifAuthorLabel").textContent = item?.adapted ? "原作作者" : "作者";
  castElement("kreaMotifAuthor").value = item?.author || "";
  const cover = castElement("kreaMotifEditorCover");
  cover.replaceChildren();
  if (item?.builtin) appendKreaMotifCover(cover, item, "eager");
  prepareEntryImage(castElement("motifCoverInput"), item);
  const sourceDetails = castElement("kreaMotifSources");
  sourceDetails.open = false;
  sourceDetails.hidden = !item?.sources?.length;
  castElement("kreaMotifSourceFiles").replaceChildren(...(item?.sources || []).map(name => kreaCastNode("li", name)));
  castElement("kreaMotifSourceNote").textContent = item?.source_note || "";
  castElement("kreaMotifText").value = item?.text || "";
  castElement("kreaMotifComposition").value = item?.composition_text || "";
  castElement("motifPeopleMin").value = item?.people_min ?? "";
  castElement("motifPeopleMax").value = item?.people_max ?? "";
  for (const [field, name] of [["aspects", "motifAspect"], ["required_zones", "motifZone"]]) {
    for (const input of document.getElementsByName(name)) input.checked = !!item?.[field]?.includes(input.value);
  }
  castElement("motifConditions").open = false;
  selectMotifBodyTab(false);
  castElement("kreaMotifWeight").value = item?.weight || 1;
  castElement("kreaMotifWeight").closest("label").hidden = singleKreaMotifs();
  castElement("kreaMotifEditorStatus").textContent = "";
  for (const personal of [false, true]) {
    const groups = kreaCastView.library ? kreaMotifFolders(kreaCastView.library, personal).ordered : [];
    const checks = castElement(personal ? "kreaMotifFolderChecks" : "kreaMotifGroupChecks");
    const ids = personal ? item?.folder_ids : item?.group_ids;
    checks.replaceChildren(...groups.map(group => {
      const label = kreaCastNode("label"); const input = kreaCastNode("input");
      input.type = "checkbox"; input.value = group.id; input.checked = !!ids?.includes(group.id);
      label.append(input, document.createTextNode(" " + group.label)); return label;
    }));
    if (!groups.length) checks.textContent = personal ? "暂无个人收藏夹，可在母题库中管理。" : "暂无分组";
  }
  updateKreaMotifSave();
  kreaMotifShow("kreaMotifEditor");
}
function setKreaMotifImportStatus(message, state = "") {
  const status = castElement("kreaMotifImportStatus");
  status.dataset.state = state;
  status.textContent = message;
}
function resetKreaMotifImport(message = "") {
  kreaCastView.validatedImport = null;
  castElement("kreaMotifImportPreview").replaceChildren();
  castElement("kreaMotifCommit").disabled = true;
  castElement("kreaMotifValidate").disabled = kreaCastView.fileLoading || !castElement("kreaMotifImportText").value.trim();
  setKreaMotifImportStatus(kreaCastView.fileLoading ? "正在读取文件…" : message);
  return ++kreaCastView.importRevision;
}
function clearKreaMotifFile() {
  kreaCastView.importFile = null;
  kreaCastView.originalFileText = null;
  kreaCastView.fileLoading = false;
  castElement("kreaMotifFile").value = "";
  castElement("kreaMotifFileName").textContent = "未选择文件";
}
function kreaMotifImportBody() {
  const content = kreaCastView.originalFileText ?? castElement("kreaMotifImportText").value;
  return {format: castElement("kreaMotifFormat").value, mode: castElement("kreaMotifImportMode").value, content};
}
function openKreaMotifImport() {
  castElement("kreaMotifImportForm").reset();
  clearKreaMotifFile();
  resetKreaMotifImport();
  kreaMotifShow("kreaMotifImportDialog");
  void setupCoverImport(castElement("kreaMotifImportDialog"), "motif");
}
function openKreaMotifBrowser({ immediate = false, focusTarget = castElement("kreaMotifSearch") } = {}) {
  kreaCastView.page = 1;
  setKreaMotifGroupsOpen(false, true);
  kreaMotifShow("kreaMotifsDialog", { immediate, focusTarget });
  renderKreaMotifs();
  castElement("kreaMotifList").scrollTop = 0;
  return loadKreaMotifs();
}
function createKreaCastCard(section, label) {
  const row = dimensionCardShell("krea-" + section, label);
  row.id = "kreaCastAxis-" + section;
  const manage = row.querySelector("[data-manage]");
  manage.id = kreaCastButtonIds[section];
  manage.setAttribute("aria-label", "管理" + label + "池");
  manage.addEventListener("click", () => {
    if (section === "motif") {
      manage.focus({ preventScroll: true });
      void openKreaMotifBrowser();
    } else {
      kreaCastView.totals.clear(); void openPool(section);
    }
  });
  for (const button of row.querySelectorAll("[data-mode]")) button.addEventListener("click", () => {
    draft.krea_cast[section + "_mode"] = button.dataset.mode;
    if (section === "character") kreaCastView.invalidCountFor = null;
    kreaCastChanged();
  });
  const input = row.querySelector("[data-fixed]");
  input.placeholder = {character: "每行一位人物，填写姓名及外貌", clothing: "一行全员共穿，多行按人物顺序搭配", motif: "填写母题正文，可使用 {{cast}}"}[section];
  function updateText() {
    const key = kreaFixedKey(section, draft.krea_cast);
    draft.krea_cast[key] = input.value;
    if (key === "motif_composition_fixed") draft.krea_cast.motif_composition_version = 2;
    syncDimensionPromptHeight(input, { keepCaret: true });
    kreaCastChanged();
  }
  input.addEventListener("input", updateText);
  input.addEventListener("compositionstart", () => { input.dimensionComposing = true; });
  input.addEventListener("compositionend", () => { input.dimensionComposing = false; updateText(); });
  input.addEventListener("select", () => syncDimensionPromptHeight(input, { keepCaret: true }));
  row.querySelector(".draw-count span").textContent = {character: "每张人数", clothing: "搭配人数", motif: "每张篇数"}[section];
  if (section === "character") {
    const count = row.querySelector("[data-count]");
    count.id = "kreaCastPeopleCount";
    count.addEventListener("input", () => {
      const value = count.valueAsNumber;
      const valid = Number.isSafeInteger(value) && value >= 1;
      kreaCastView.invalidCountFor = valid ? null : draft.krea_cast;
      if (valid) draft.krea_cast.people_count = value;
      kreaCastChanged();
    });
  } else if (section === "clothing") {
    const label = kreaCastNode("label", undefined, "compact-check cast-strip");
    const wardrobe = kreaCastNode("select");
    wardrobe.id = "kreaCastWardrobe";
    for (const [mode, title] of Object.entries(kreaWardrobeModes)) wardrobe.add(new Option(title, mode));
    wardrobe.addEventListener("change", () => {
      delete draft.krea_cast.strip_character_clothing;
      draft.krea_cast.wardrobe_mode = wardrobe.value;
      kreaCastChanged();
    });
    label.append(kreaCastNode("span", "换装方式"), wardrobe);
    row.append(label);
  }
  const status = kreaCastNode("p", "", "field-hint cast-issue");
  status.id = "kreaCastIssue-" + section; status.setAttribute("role", "status");
  row.append(status);
  if (section === "motif") {
    const actions = kreaCastNode("div", undefined, "krea-motifs-toolbar");
    actions.id = "kreaCastEmptyMotif"; actions.hidden = true;
    const create = kreaCastAction("新建母题", () => openKreaMotifEditor());
    const importButton = kreaCastAction("导入母题", openKreaMotifImport);
    create.id = "kreaCastCreateMotif"; importButton.id = "kreaCastImportMotif";
    actions.append(create, importButton); row.append(actions);
  }
  return row;
}
function initializeKreaCast() {
  const on = (id, event, fn) => castElement(id).addEventListener(event, fn);
  for (const id of ["width", "height"]) on(id, "input", () => { if (kreaCastActive()) kreaCastChanged(); });
  for (const [id, comp] of [["motifOriginalTab", false], ["motifCompositionTab", true]]) {
    on(id, "click", () => selectMotifBodyTab(comp));
    on(id, "keydown", event => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      selectMotifBodyTab(event.key === "End" || (event.key !== "Home" && !comp), true);
    });
  }
  on("kreaMotifsDialog", "close", () => {
    if (!castElement("kreaMotifsDialog").open && singleKreaMotifs()) SinglePoolUI.surfaceClosed();
  });
  for (const [section, label] of Object.entries(kreaCastLabels)) castElement("kreaCastAxes").append(createKreaCastCard(section, label));
  document.querySelectorAll("[data-motif-close]").forEach(button => button.addEventListener("click", () => kreaMotifHide(button.dataset.motifClose)));
  document.querySelectorAll(".motif-form-drawer").forEach(dialog => dialog.addEventListener("close", () => {
    if (dialog.id === "kreaMotifEditor" && !dialog.open) castElement("kreaMotifEditorCover").replaceChildren();
    // Saving can replace the opener row or hide the empty-library shortcuts.
    if (!(singleKreaMotifs() || kreaCastActive()) || document.querySelector("dialog:modal:not(#kreaMotifsDialog)")) return;
    if (document.activeElement === document.body || document.activeElement === castElement("kreaMotifsDialog")) {
      restoreKreaMotifFocus(dialog.dataset.motifOpener);
    }
  }));
  on("kreaMotifToggleGroups", "click", () => {
    setKreaMotifGroupsOpen(!castElement("kreaMotifSidebar").classList.contains("mobile-open"));
  });
  on("kreaMotifGroupFilter", "keydown", handleKreaMotifTreeKey);
  on("kreaMotifFolderFilter", "change", event => {
    kreaCastView.folder = event.target.value;
    kreaCastView.page = 1;
    renderKreaMotifs();
  });
  matchMedia("(max-width: 620px)").addEventListener("change", () => setKreaMotifGroupsOpen(false, true));
  for (const id of ["kreaMotifFavOnly","kreaMotifSelectedOnly","kreaMotifSearch"])
    on(id, id === "kreaMotifSearch" ? "input" : "change", () => { kreaCastView.page = 1; renderKreaMotifs(); });
  for (const [id, direction] of [["kreaMotifPrev",-1],["kreaMotifNext",1]]) on(id, "click", () => {
    kreaCastView.page += direction;
    castElement("kreaMotifList").scrollTop = 0;
    renderKreaMotifs();
  });
  for (const [id, mode] of [["kreaMotifAll","all"],["kreaMotifNone","include"]]) on(id, "click", () => {
    if (singleKreaMotifs()) return;
    if (id === "kreaMotifAll") setPoolMoreSelection(false, { menu: castElement("kreaMotifMoreSelection"), immediate: true, restoreFocus: true });
    Object.assign(draft.krea_cast.motif_pool, {mode, ids: [], excluded_ids: []}); renderKreaMotifs({ selectionOnly: true }); kreaCastChanged();
  });
  on("kreaMotifCreate", "click", () => openKreaMotifEditor());
  on("kreaMotifForm", "input", () => {
    castElement("kreaMotifEditorStatus").textContent = "";
    updateKreaMotifSave();
  });
  on("kreaMotifInsertSlot", "click", () => {
    const input = castElement("kreaMotifComposition");
    input.setRangeText(castElement("kreaMotifSlot").value, input.selectionStart, input.selectionEnd, "end");
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.focus();
  });
  on("kreaMotifForm", "submit", event => {
    event.preventDefault();
    void mutateKreaMotif("kreaMotifEditorStatus", async session => {
      const previous = kreaCastView.editingItem;
      const id = previous?.id;
      const text = castElement("kreaMotifText").value;
      const composition = castElement("kreaMotifComposition").value;
      // Textareas normalize CRLF and CR to LF. Preserve untouched source bytes.
      const edited = (key, value) => !previous || value !== previous[key].replace(/\r\n?/g, "\n");
      const selected = name => Array.from(document.getElementsByName(name)).filter(input => input.checked).map(input => input.value);
      const fields = {
        title: castElement("kreaMotifTitle").value,
        ...(previous ? {entry_revision: previous.entry_revision} : {}),
        ...(edited("text", text) ? {text} : {}),
        ...(edited("composition_text", composition) ? {composition_text: composition} : {}),
        people_min: castElement("motifPeopleMin").valueAsNumber || null,
        people_max: castElement("motifPeopleMax").valueAsNumber || null,
        aspects: selected("motifAspect"), required_zones: selected("motifZone"),
        author: castElement("kreaMotifAuthor").value.trim(),
        weight: Number(castElement("kreaMotifWeight").value),
        group_ids: [...castElement("kreaMotifGroupChecks").querySelectorAll("input:checked")].map(input => input.value),
        folder_ids: [...castElement("kreaMotifFolderChecks").querySelectorAll("input:checked")].map(input => input.value),
      };
      const file = castElement("motifCoverInput").files?.[0];
      const options = file ? entryImageRequest(file, fields, previous) : {body:JSON.stringify(fields)};
      await request("/api/krea-motifs/items" + (id ? "/" + encodeURIComponent(id) : ""),
        {method: id ? "PATCH" : "POST", ...options});
      kreaMotifHide("kreaMotifEditor", session);
    });
  });
  let personal = false;
  const activeGroup = () => personal ? kreaCastView.folder : kreaCastView.group;
  const groupForm = () => {
    const folders = kreaMotifFolders(kreaCastView.library, personal);
    const group = folders.byId.get(castElement("kreaMotifGroupSelect").value);
    castElement("kreaMotifGroupName").value = group?.name || "";
    kreaMotifGroupOptions(castElement("kreaMotifGroupParent"), "顶层目录",
      folders.ordered.filter(node => !group || !node.path.includes(group.id)), group ? group.parentId : activeGroup());
    castElement("kreaMotifGroupRemove").disabled = !group;
    castElement("kreaMotifGroupStatus").textContent = "";
  };
  const manageGroups = isPersonal => {
    if (!kreaCastView.library) return;
    personal = isPersonal;
    const label = personal ? "收藏夹" : "分组";
    castElement("kreaMotifGroupHeading").textContent = personal ? "个人收藏夹" : "母题分组";
    castElement("kreaMotifGroupSelectLabel").textContent = label;
    castElement("kreaMotifGroupNameLabel").textContent = label + "名称";
    castElement("kreaMotifGroupName").placeholder = "输入" + label + "名称";
    castElement("kreaMotifGroupRemove").textContent = "删除" + label;
    kreaMotifGroupOptions(castElement("kreaMotifGroupSelect"), "新增" + label, kreaMotifFolders(kreaCastView.library, personal).ordered, activeGroup());
    groupForm(); kreaMotifShow("kreaMotifGroupDialog");
  };
  on("kreaMotifGroups", "click", () => manageGroups(false));
  on("kreaMotifFolders", "click", () => manageGroups(true));
  on("kreaMotifGroupSelect", "change", groupForm);
  on("kreaMotifGroupForm", "submit", event => {
    event.preventDefault(); const id = castElement("kreaMotifGroupSelect").value;
    void mutateKreaMotif("kreaMotifGroupStatus", async session => {
      const parentId = castElement("kreaMotifGroupParent").value || null;
      const path = personal ? "/folders" : "/groups";
      await motifRequest(id ? path + "/" + encodeURIComponent(id) : path, id ? "PATCH" : "POST", {
        name: castElement("kreaMotifGroupName").value, parentId,
      });
      if (path === "/groups" && kreaCastView.library) {
        const ancestors = kreaMotifFolders(kreaCastView.library).byId.get(parentId)?.path || [];
        for (const ancestor of ancestors) kreaCastView.expandedGroups.add(ancestor);
      }
      kreaMotifHide("kreaMotifGroupDialog", session);
    });
  });
  on("kreaMotifGroupRemove", "click", () => {
    const id = castElement("kreaMotifGroupSelect").value;
    const folders = kreaMotifFolders(kreaCastView.library, personal), node = folders.byId.get(id);
    if (!node) return;
    const count = folders.ordered.filter(folder => folder.path.includes(id)).length;
    if (!window.confirm(`删除「${node.label}」及其子目录，共 ${count} 个文件夹？将解除 ${node.count} 条母题与这些目录的关联，保留母题正文。`)) return;
    void mutateKreaMotif("kreaMotifGroupStatus", async session => {
      await motifRequest((personal ? "/folders/" : "/groups/") + encodeURIComponent(id), "DELETE");
      kreaMotifHide("kreaMotifGroupDialog", session);
    });
  });
  on("kreaMotifImport", "click", openKreaMotifImport);
  for (const id of ["kreaMotifFormat", "kreaMotifImportMode", "kreaMotifImportText"]) on(id, "input", () => {
    if (id === "kreaMotifImportText" || (id === "kreaMotifFormat" && kreaCastView.fileLoading)) clearKreaMotifFile();
    resetKreaMotifImport(kreaCastView.validatedImport ? "内容或选项已更改，请重新检查。" : "");
  });
  on("kreaMotifFile", "change", async event => {
    const file = event.target.files?.[0];
    const dialog = castElement("kreaMotifImportDialog");
    const content = castElement("kreaMotifImportText");
    if (kreaCastView.importFile && !kreaCastView.fileLoading) content.value = "";
    kreaCastView.importFile = file;
    kreaCastView.originalFileText = null;
    kreaCastView.fileLoading = !!file;
    castElement("kreaMotifFileName").textContent = file?.name || "未选择文件";
    resetKreaMotifImport();
    if (!file) return;
    const current = () => kreaCastView.importFile === file && dialog.open;
    try {
      if (file.size > 5 * 1024 * 1024) throw new Error("导入文件超过 5 MiB");
      const text = await file.text();
      if (!current()) return;
      content.value = text;
      kreaCastView.originalFileText = text;
      castElement("kreaMotifFormat").value = file.name.toLowerCase().endsWith(".csv") ? "csv" : "json";
      kreaCastView.fileLoading = false;
      resetKreaMotifImport(text.trim() ? "" : "文件内容为空。");
    } catch (error) {
      if (!current()) return;
      clearKreaMotifFile();
      resetKreaMotifImport();
      const retained = content.value.trim() ? "。已保留原有内容。" : "";
      setKreaMotifImportStatus(error.message + retained, "error");
    }
  });
  on("kreaMotifValidate", "click", async () => {
    const body = kreaMotifImportBody(), key = JSON.stringify(body), dialog = castElement("kreaMotifImportDialog");
    const revision = resetKreaMotifImport("正在检查内容…");
    const current = () => dialog.open && revision === kreaCastView.importRevision;
    const validate = castElement("kreaMotifValidate");
    validate.disabled = true;
    try {
      const result = await motifRequest("/import/preview", "POST", body);
      if (!current()) return;
      if (result.valid) {
        const { showMotifPreview } = await import("./modules/motif-import.mjs");
        if (!current()) return;
        const selected = showMotifPreview(castElement("kreaMotifImportPreview"), result);
        setKreaMotifImportStatus(`共 ${result.summary.total} 条，新增 ${result.summary.new} 条，重复 ${result.summary.duplicates} 条。可更新 ${result.summary.updates} 条，默认保留本地。`, "success");
        kreaCastView.validatedImport = {key, previewId: result.preview_id, selected};
        castElement("kreaMotifCommit").disabled = false;
      } else {
        setKreaMotifImportStatus(result.errors.map(error => error.message).join("\n"), "error");
      }
    } catch (error) {
      if (current()) setKreaMotifImportStatus(error.message, "error");
    } finally {
      if (current()) validate.disabled = false;
    }
  });
  on("kreaMotifImportForm", "submit", event => {
    event.preventDefault(); const body = kreaMotifImportBody();
    const preview = kreaCastView.validatedImport;
    if (!preview || JSON.stringify(body) !== preview.key) return;
    void mutateKreaMotif("kreaMotifImportStatus", async session => {
      const payload = {...body, preview_id: preview.previewId, selected_ids: preview.selected()};
      resetKreaMotifImport("正在导入…");
      await motifRequest("/import", "POST", payload);
      kreaMotifHide("kreaMotifImportDialog", session);
    });
  });
}
