/* Krea random composition state lives in the random workbench's profile draft.
 * The character and clothing sources belong to the shared Anima catalog. */
const kreaCastView = {
  library: null, loading: null, loadError: "", revision: 0, totals: new Map(),
  dialogSerial: 0, page: 1, group: "", invalidCountFor: null, editingId: "", busy: false,
  validatedImport: null, importRevision: 0, importFile: null, fileLoading: false,
};
const kreaCastLabels = { character: "人物", clothing: "服装", motif: "母题" };
const kreaCastButtonIds = { character: "kreaCastCharacters", clothing: "kreaCastClothing", motif: "openKreaMotifs" };
const castElement = id => document.getElementById(id);

function kreaCastSettings(value = {}) {
  const pool = source => ({
    mode: source?.mode === "include" ? "include" : "all",
    ids: [...(source?.mode === "include" ? includedPoolIds(source) : new Set(source?.ids))], excluded_ids: [...new Set(source?.excluded_ids || [])],
  });
  const settings = {
    enabled: true, version: 2, people_count: value?.people_count ?? 1,
    strip_character_clothing: value?.strip_character_clothing !== false,
    character_pool: pool(value?.character_pool), clothing_pool: pool(value?.clothing_pool), motif_pool: pool(value?.motif_pool),
  };
  for (const section of Object.keys(kreaCastLabels)) {
    const existing = value?.[section + "_mode"];
    const legacyOriginal = section === "clothing" && value?.outfit_mode === "original";
    settings[section + "_mode"] = ["off", "pool", "fixed"].includes(existing) ? existing : legacyOriginal ? "off" : "pool";
    settings[section + "_fixed"] = typeof value?.[section + "_fixed"] === "string" ? value[section + "_fixed"] : "";
  }
  return settings;
}
function kreaCastActive() {
  return (currentProfile() === "krea2" || currentProfile() === "moss_image" && castElement("mossPromptSource")?.value === "krea_cards") && draft?.krea_cast?.enabled === true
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
function kreaCastCount(section, requireScene = draft.krea_cast.character_mode === "off") {
  const pool = draft.krea_cast[section + "_pool"];
  if (section === "motif") {
    if (!kreaCastView.library) return null;
    const ids = pool.mode === "all" ? new Set(pool.excluded_ids) : includedPoolIds(pool);
    let total = 0;
    for (const item of kreaCastView.library.items) {
      if (requireScene && !kreaMotifHasScene(item.text)) continue;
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
    if (section === "motif") return kreaFixedMotifIssue(settings.motif_fixed) || (soloMotif && !kreaMotifHasScene(settings.motif_fixed) ? "人物已关闭，请在母题中填写可独立生成的正文。" : "");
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
    if (!kreaCastCount("motif")) return soloMotif ? "请至少选择一篇带独立正文的母题。" : "请至少选择一篇母题。";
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
    if (count.disabled || document.activeElement !== count && kreaCastView.invalidCountFor !== settings) {
      count.value = section === "character" && mode !== "fixed" ? settings.people_count : section === "motif" ? 1 : people;
    }
    const note = row.querySelector(".mode-note");
    if (paused) note.textContent = "人物关闭，穿搭已暂停";
    else if (section === "clothing") note.textContent = mode === "off" ? "使用人物原装" : mode === "pool" ? "每人一套，优先不同款" : "一行共用，多行逐人搭配";
    else if (section === "motif") {
      const available = settings.character_mode === "off" && mode === "pool" ? kreaCastCount("motif") : total;
      if (available !== total) note.textContent = `${available} 篇可独立生成`;
      else note.textContent = mode === "off" ? "使用人物与穿搭生成" : mode === "pool" ? "每张抽一篇" : "使用固定母题";
    }
    else note.textContent = mode === "off" ? "仅使用母题" : mode === "fixed" ? `${people} 位固定人物` : "同图人物不重复";
    const input = row.querySelector("[data-fixed]");
    input.disabled = mode !== "fixed" || paused;
    const value = settings[section + "_fixed"], valueChanged = input.value !== value;
    if (valueChanged && !input.dimensionComposing) input.value = value;
    const issue = kreaCastAxisIssue(section);
    const status = row.querySelector("[role=status]");
    if (status.textContent !== issue) status.textContent = issue;
    status.hidden = !issue;
    if (changed) positionDimensionIndicator(row, { immediate: !layout.observed.has(row) });
    if (changed || valueChanged || input.dimensionPromptMotion?.pending) syncDimensionPromptHeight(input, { keepCaret: document.activeElement === input });
    if (layout.observer && !layout.observed.has(row)) { layout.observed.add(row); layout.observer.observe(row); }
  }
  const strip = castElement("kreaCastStripClothing");
  strip.disabled = settings.character_mode === "off" || settings.clothing_mode === "off";
  strip.closest("label").hidden = strip.disabled;
  strip.checked = settings.strip_character_clothing;
  const emptyActions = castElement("kreaCastEmptyMotif");
  const focusInEmptyActions = emptyActions.contains(document.activeElement);
  emptyActions.hidden = !(settings.motif_mode === "pool" && kreaCastView.library?.items.length === 0 && !kreaCastView.loadError);
  if (emptyActions.hidden && focusInEmptyActions) castElement("openKreaMotifs").focus({ preventScroll: true });
  if (settings.motif_mode === "pool" && !kreaCastView.library && !kreaCastView.loading && !kreaCastView.loadError) void loadKreaMotifs();
  kreaCastRefreshTotals();
}
async function loadKreaMotifs() {
  const revision = ++kreaCastView.revision;
  kreaCastView.loadError = "";
  kreaCastView.loading = request("/api/krea-motifs");
  try {
    const library = await kreaCastView.loading;
    if (revision === kreaCastView.revision) kreaCastView.library = library;
  } catch (error) {
    if (revision === kreaCastView.revision) kreaCastView.loadError = "母题库读取失败：" + error.message;
  } finally {
    if (revision === kreaCastView.revision) {
      kreaCastView.loading = null;
      if (kreaCastActive()) {
        renderKreaCast(); renderKreaMotifs(); updateGenerationAvailability();
      }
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
function kreaMotifShow(id) {
  const dialog = castElement(id);
  dialog.dataset.motifSession = String(++kreaCastView.dialogSerial);
  dialog.dataset.motifOpener = document.activeElement?.id || "";
  motionDialog(dialog, true);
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
function kreaMotifGroupOptions(select, first) {
  const selected = select.value;
  select.replaceChildren(new Option(first, ""), ...(kreaCastView.library?.groups || []).map(group => new Option(group.name, group.id)));
  if ([...select.options].some(option => option.value === selected)) select.value = selected;
}
function setKreaMotifGroupsOpen(open, immediate = false) {
  const sidebar = castElement("kreaMotifSidebar");
  const toggle = castElement("kreaMotifToggleGroups");
  if (!open && sidebar.contains(document.activeElement) && matchMedia("(max-width: 620px)").matches) {
    toggle.focus({ preventScroll: true });
  }
  setPoolSidebarOpen(open, { sidebar, toggle, label: "母题分组", immediate });
  castElement("kreaMotifList").inert = open;
  if (open) sidebar.querySelector("button[aria-pressed=true]")?.focus({ preventScroll: true });
}
function renderKreaMotifs() {
  const dialog = castElement("kreaMotifsDialog");
  if (!dialog.open || !kreaCastActive()) return;
  const library = kreaCastView.library;
  const list = castElement("kreaMotifList");
  const status = castElement("kreaMotifListStatus");
  const selectionLabel = castElement("kreaMotifSelectionLabel");
  if (!library || kreaCastView.loadError) {
    selectionLabel.textContent = "";
    castElement("kreaMotifPage").textContent = "";
    for (const id of ["kreaMotifPrev", "kreaMotifNext", "kreaMotifSelectMatches"]) castElement(id).disabled = true;
    list.replaceChildren(); status.textContent = kreaCastView.loadError || "读取中…"; return;
  }
  const selection = draft.krea_cast.motif_pool;
  const query = castElement("kreaMotifSearch").value.trim().toLocaleLowerCase();
  if (!library.groups.some(group => group.id === kreaCastView.group)) kreaCastView.group = "";
  const group = kreaCastView.group;
  const groups = castElement("kreaMotifGroupFilter");
  const groupKey = JSON.stringify([group, library.groups]);
  if (groups.dataset.key !== groupKey) {
    groups.dataset.key = groupKey;
    groups.replaceChildren(...[{id: "", name: "全部母题"}, ...library.groups].map(item => {
      const button = kreaCastAction(item.name, () => {
        if (castElement("kreaMotifSidebar").classList.contains("mobile-open")) setKreaMotifGroupsOpen(false);
        kreaCastView.group = item.id;
        kreaCastView.page = 1;
        list.scrollTop = 0;
        renderKreaMotifs();
      });
      button.className = item.id === group ? "active" : "";
      button.setAttribute("aria-pressed", String(item.id === group));
      return button;
    }));
  }
  const selectedOnly = castElement("kreaMotifSelectedOnly").checked;
  const favoritesOnly = castElement("kreaMotifFavOnly").checked;
  const ids = selection.mode === "all" ? new Set(selection.excluded_ids) : includedPoolIds(selection);
  const included = id => selection.mode === "all" ? !ids.has(id) : ids.has(id);
  const matches = library.items.filter(item => (!query || (item.title + " " + item.text).toLocaleLowerCase().includes(query))
    && (!group || item.group_ids.includes(group)) && (!favoritesOnly || item.favorite)
    && (!selectedOnly || included(item.id)));
  const pages = Math.max(1, Math.ceil(matches.length / 32));
  const selectMatches = castElement("kreaMotifSelectMatches");
  selectMatches.disabled = !matches.length || matches.every(item => included(item.id));
  selectMatches.onclick = () => {
    setPoolItemsSelected(selection, matches.map(item => item.id), true);
    kreaCastChanged(); renderKreaMotifs();
  };
  kreaCastView.page = Math.min(kreaCastView.page, pages);
  status.textContent = `${matches.length} 条匹配 · ${kreaCastCount("motif")} 条候选`;
  selectionLabel.textContent = `已选择 · ${kreaCastCount("motif", false)} 项`;
  castElement("kreaMotifPage").textContent = `${kreaCastView.page} / ${pages}`;
  castElement("kreaMotifPrev").disabled = kreaCastView.page <= 1;
  castElement("kreaMotifNext").disabled = kreaCastView.page >= pages;
  const focusedControl = list.contains(document.activeElement) ? document.activeElement.id : "";
  list.replaceChildren(...matches.slice((kreaCastView.page - 1) * 32, kreaCastView.page * 32).map(item => {
    const row = kreaCastNode("article", undefined, "krea-prompt-row" + (included(item.id) ? " selected" : ""));
    const label = kreaCastNode("label");
    const check = kreaCastNode("input");
    check.type = "checkbox"; check.checked = included(item.id);
    check.addEventListener("change", () => { setPoolItemsSelected(selection, [item.id], check.checked); kreaCastChanged(); renderKreaMotifs(); });
    check.id = "motif-select-" + item.id;
    label.htmlFor = check.id; label.className = "krea-prompt-copy";
    label.append(kreaCastNode("strong", item.title), kreaCastNode("span", item.text, "krea-prompt-body"));
    if (item.weight !== 1) label.append(kreaCastNode("em", `权重 ${item.weight}`));
    const actions = kreaCastNode("div", undefined, "krea-prompt-tools");
    const favorite = kreaCastAction(item.favorite ? "★" : "☆", () => mutateKreaMotif("kreaMotifListStatus", async () => {
      await motifRequest("/items/" + encodeURIComponent(item.id), "PATCH", {favorite: !item.favorite});
    }));
    favorite.dataset.storageWrite = "krea_motifs";
    favorite.id = "motif-favorite-" + item.id;
    favorite.setAttribute("aria-label", (item.favorite ? "取消收藏 " : "收藏 ") + item.title);
    const edit = kreaCastAction("编辑", () => openKreaMotifEditor(item));
    edit.id = "motif-edit-" + item.id;
    actions.append(favorite, edit, kreaCastAction("删除", () => {
      if (window.confirm(`删除母题“${item.title}”？`)) void mutateKreaMotif("kreaMotifListStatus", async () => {
        await motifRequest("/items/" + encodeURIComponent(item.id), "DELETE");
      });
    }));
    actions.lastElementChild.id = "motif-delete-" + item.id;
    actions.lastElementChild.dataset.storageWrite = "krea_motifs";
    row.append(check, label, actions); return row;
  }));
  if (!matches.length) list.append(kreaCastNode("p", library.items.length ? "没有符合筛选条件的母题。" : "还没有母题。可以新建一篇，或批量导入 JSON、CSV 文件。", "inline-empty"));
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
    await action(session);
    await loadKreaMotifs();
    if (!kreaCastView.loadError && Array.isArray(kreaCastView.library?.items)) {
      const ids = new Set(kreaCastView.library.items.map(item => item.id));
      kreaCastFilterCandidates("motif", id => ids.has(id));
      schedulePersist();
    }
    if (kreaCastActive()) kreaCastChanged();
  } catch (error) {
    if (dialog.open && dialog.dataset.motifSession === session) {
      status.dataset.state = "error";
      status.textContent = error.message;
    }
  } finally { kreaCastView.busy = false; }
}
function updateKreaMotifSave() {
  const title = castElement("kreaMotifTitle"), text = castElement("kreaMotifText");
  castElement("kreaMotifSave").disabled = !title.value.trim() || !text.value.trim() || !castElement("kreaMotifWeight").validity.valid;
}
function openKreaMotifEditor(item = null) {
  kreaCastView.editingId = item?.id || "";
  castElement("kreaMotifEditorHeading").textContent = item ? "编辑母题" : "新建母题";
  castElement("kreaMotifTitle").value = item?.title || "";
  castElement("kreaMotifText").value = item?.text || "";
  castElement("kreaMotifWeight").value = item?.weight || 1;
  castElement("kreaMotifEditorStatus").textContent = "";
  const groups = kreaCastView.library?.groups || [];
  castElement("kreaMotifGroupChecks").replaceChildren(...groups.map(group => {
    const label = kreaCastNode("label"); const input = kreaCastNode("input");
    input.type = "checkbox"; input.value = group.id; input.checked = !!item?.group_ids.includes(group.id);
    label.append(input, document.createTextNode(" " + group.name)); return label;
  }));
  if (!groups.length) castElement("kreaMotifGroupChecks").textContent = "暂无分组";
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
  castElement("kreaMotifCommit").disabled = true;
  castElement("kreaMotifValidate").disabled = kreaCastView.fileLoading || !castElement("kreaMotifImportText").value.trim();
  setKreaMotifImportStatus(kreaCastView.fileLoading ? "正在读取文件…" : message);
  return ++kreaCastView.importRevision;
}
function clearKreaMotifFile() {
  kreaCastView.importFile = null;
  kreaCastView.fileLoading = false;
  castElement("kreaMotifFile").value = "";
  castElement("kreaMotifFileName").textContent = "未选择文件";
}
function kreaMotifImportBody() {
  return {format: castElement("kreaMotifFormat").value, mode: castElement("kreaMotifImportMode").value, content: castElement("kreaMotifImportText").value};
}
function openKreaMotifImport() {
  castElement("kreaMotifImportForm").reset();
  clearKreaMotifFile();
  resetKreaMotifImport();
  kreaMotifShow("kreaMotifImportDialog");
}
function createKreaCastCard(section, label) {
  const row = dimensionCardShell("krea-" + section, label);
  row.id = "kreaCastAxis-" + section;
  const manage = row.querySelector("[data-manage]");
  manage.id = kreaCastButtonIds[section];
  manage.setAttribute("aria-label", "管理" + label + "池");
  manage.addEventListener("click", () => {
    if (section === "motif") {
      kreaCastView.page = 1;
      setKreaMotifGroupsOpen(false, true);
      manage.focus({ preventScroll: true });
      kreaMotifShow("kreaMotifsDialog");
      renderKreaMotifs();
      castElement("kreaMotifList").scrollTop = 0;
      void loadKreaMotifs();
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
    draft.krea_cast[section + "_fixed"] = input.value;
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
    const stripLabel = kreaCastNode("label", undefined, "compact-check cast-strip");
    const strip = kreaCastNode("input");
    strip.type = "checkbox"; strip.id = "kreaCastStripClothing";
    strip.addEventListener("change", () => { draft.krea_cast.strip_character_clothing = strip.checked; kreaCastChanged(); });
    stripLabel.append(strip, kreaCastNode("span", "剔除人物自带服装"));
    row.append(stripLabel);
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
  for (const [section, label] of Object.entries(kreaCastLabels)) castElement("kreaCastAxes").append(createKreaCastCard(section, label));
  document.querySelectorAll("[data-motif-close]").forEach(button => button.addEventListener("click", () => kreaMotifHide(button.dataset.motifClose)));
  document.querySelectorAll(".motif-form-drawer").forEach(dialog => dialog.addEventListener("close", () => {
    // Saving can replace the opener row or hide the empty-library shortcuts.
    if (!kreaCastActive() || document.querySelector("dialog:modal:not(#kreaMotifsDialog)")) return;
    if (document.activeElement === document.body || document.activeElement === castElement("kreaMotifsDialog")) {
      restoreKreaMotifFocus(dialog.dataset.motifOpener);
    }
  }));
  on("kreaMotifToggleGroups", "click", () => {
    setKreaMotifGroupsOpen(!castElement("kreaMotifSidebar").classList.contains("mobile-open"));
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
    Object.assign(draft.krea_cast.motif_pool, {mode, ids: [], excluded_ids: []}); renderKreaMotifs(); kreaCastChanged();
  });
  on("kreaMotifCreate", "click", () => openKreaMotifEditor());
  on("kreaMotifForm", "input", () => {
    castElement("kreaMotifEditorStatus").textContent = "";
    updateKreaMotifSave();
  });
  on("kreaMotifInsertSlot", "click", () => {
    const input = castElement("kreaMotifText");
    input.setRangeText(castElement("kreaMotifSlot").value, input.selectionStart, input.selectionEnd, "end");
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.focus();
  });
  on("kreaMotifForm", "submit", event => {
    event.preventDefault();
    void mutateKreaMotif("kreaMotifEditorStatus", async session => {
      const id = kreaCastView.editingId;
      await motifRequest(id ? "/items/" + encodeURIComponent(id) : "/items", id ? "PATCH" : "POST", {
        title: castElement("kreaMotifTitle").value, text: castElement("kreaMotifText").value,
        weight: Number(castElement("kreaMotifWeight").value),
        group_ids: [...castElement("kreaMotifGroupChecks").querySelectorAll("input:checked")].map(input => input.value),
      });
      kreaMotifHide("kreaMotifEditor", session);
    });
  });
  const groupForm = () => {
    const group = kreaCastView.library?.groups.find(group => group.id === castElement("kreaMotifGroupSelect").value);
    castElement("kreaMotifGroupName").value = group?.name || "";
    castElement("kreaMotifGroupRemove").disabled = !group;
    castElement("kreaMotifGroupStatus").textContent = "";
  };
  on("kreaMotifGroups", "click", () => {
    kreaMotifGroupOptions(castElement("kreaMotifGroupSelect"), "新增分组"); groupForm(); kreaMotifShow("kreaMotifGroupDialog");
  });
  on("kreaMotifGroupSelect", "change", groupForm);
  on("kreaMotifGroupForm", "submit", event => {
    event.preventDefault(); const id = castElement("kreaMotifGroupSelect").value;
    void mutateKreaMotif("kreaMotifGroupStatus", async session => {
      await motifRequest(id ? "/groups/" + encodeURIComponent(id) : "/groups", id ? "PATCH" : "POST", {name: castElement("kreaMotifGroupName").value});
      kreaMotifHide("kreaMotifGroupDialog", session);
    });
  });
  on("kreaMotifGroupRemove", "click", () => {
    const id = castElement("kreaMotifGroupSelect").value;
    if (!id || !window.confirm("删除这个分组并解除母题的分组关系？")) return;
    void mutateKreaMotif("kreaMotifGroupStatus", async session => {
      await motifRequest("/groups/" + encodeURIComponent(id), "DELETE"); kreaMotifHide("kreaMotifGroupDialog", session);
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
        setKreaMotifImportStatus(`共 ${result.summary.total} 条，新增 ${result.summary.new} 条，重复 ${result.summary.duplicates} 条。`, "success");
        kreaCastView.validatedImport = key;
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
    if (JSON.stringify(body) !== kreaCastView.validatedImport) return;
    if (body.mode === "replace" && !window.confirm("用导入文件替换当前母题库？")) return;
    void mutateKreaMotif("kreaMotifImportStatus", async session => { await motifRequest("/import", "POST", body); kreaMotifHide("kreaMotifImportDialog", session); });
  });
}
