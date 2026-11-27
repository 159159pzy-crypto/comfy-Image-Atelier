/* Krea random composition state lives in the random workbench's profile draft.
 * The character and clothing sources belong to the shared Anima catalog. */
const kreaCastView = {
  library: null, loading: null, loadError: "", revision: 0, totals: new Map(),
  dialogSerial: 0, page: 1, invalidCountFor: null, editingId: "", validatedImport: null, fileRead: 0, busy: false,
};
const kreaCastLabels = { character: "人物", clothing: "服装", motif: "母题" };
const kreaCastButtonIds = { character: "kreaCastCharacters", clothing: "kreaCastClothing", motif: "openKreaMotifs" };
const castElement = id => document.getElementById(id);

function kreaCastSettings(value = {}) {
  const pool = source => ({
    mode: source?.mode === "include" ? "include" : "all",
    ids: [...new Set(source?.ids || [])], excluded_ids: [...new Set(source?.excluded_ids || [])],
    draw: normalizeDrawPolicy(source?.draw),
  });
  return {
    enabled: value?.enabled === true, people_count: value?.people_count ?? 1,
    outfit_mode: value?.outfit_mode === "original" ? "original" : "pool",
    character_pool: pool(value?.character_pool), clothing_pool: pool(value?.clothing_pool), motif_pool: pool(value?.motif_pool),
  };
}
function kreaCastActive() {
  return currentProfile() === "krea2" && draft?.krea_cast?.enabled === true
    && !(typeof singleWorkbenchActive === "function" && singleWorkbenchActive());
}
function kreaCastUsesCatalog(section) {
  return (section === "character" || section === "clothing") && kreaCastActive();
}
function kreaCastChanged() {
  renderKreaCast();
  updatePoolOverview();
  updateGenerationAvailability();
  schedulePersist();
}
function kreaCastSetIncluded(selection, id, checked) {
  const key = selection.mode === "all" ? "excluded_ids" : "ids";
  const ids = new Set(selection[key]);
  if (selection.mode === "all" ? !checked : checked) ids.add(id);
  else ids.delete(id);
  selection[key] = [...ids];
}
function kreaCastPoolKey(section, pool) {
  return JSON.stringify([section, pool.mode, pool.ids, pool.excluded_ids]);
}
function kreaCastCatalogChanged(section, removed, refresh) {
  kreaCastView.totals.clear();
  if (removed.length) {
    const ids = new Set(removed);
    const prune = settings => {
      const selection = settings?.krea_cast?.[section + "_pool"];
      if (selection) for (const key of ["ids", "excluded_ids"]) selection[key] = selection[key].filter(id => !ids.has(id));
    };
    if (currentProfile() === "krea2") prune(draft);
    prune(profileDrafts.krea2);
    const saved = typeof singleWorkbenchState !== "undefined" && singleWorkbenchState.drafts?.random?.krea2;
    prune(saved?.settings); prune(saved?.profileDrafts?.krea2);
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
function kreaCastCount(section) {
  const pool = draft.krea_cast[section + "_pool"];
  if (section === "motif") {
    if (!kreaCastView.library) return null;
    const ids = new Set(pool.mode === "all" ? pool.excluded_ids : pool.ids);
    let total = 0;
    for (const item of kreaCastView.library.items) if (pool.mode === "all" ? !ids.has(item.id) : ids.has(item.id)) total++;
    return total;
  }
  return kreaCastView.totals.get(kreaCastPoolKey(section, pool))?.count ?? null;
}
function kreaCastIssue() {
  if (!kreaCastActive()) return "";
  const settings = draft.krea_cast;
  if (kreaCastView.invalidCountFor === settings || !Number.isSafeInteger(settings.people_count) || settings.people_count < 1) return "请填写大于零的整数人数。";
  if (kreaCastView.loadError) return kreaCastView.loadError;
  if (kreaCastCount("motif") === 0) return kreaCastView.library?.items.length ? "请至少选一条母题。" : "母题库为空，请新建或导入自己的第一条母题。";
  for (const section of ["character", ...(settings.outfit_mode === "pool" ? ["clothing"] : [])]) {
    const entry = kreaCastView.totals.get(kreaCastPoolKey(section, settings[section + "_pool"]));
    if (entry?.error) return entry.error;
    if (entry?.count === undefined) return "正在核对可抽选的候选项。";
    if (section === "character" && entry.count < settings.people_count) return `需要 ${settings.people_count} 位不同人物，当前可抽 ${entry.count} 位。请增加人物候选或调整人数。`;
    if (section === "clothing" && !entry.count) return "请至少选择一套服装，或将服装来源设为人物原有服装。";
  }
  return kreaCastView.library ? "" : "正在读取母题库。";
}
function kreaCastRefreshTotals() {
  for (const section of ["character", "clothing"]) {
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
  panel.hidden = currentProfile() !== "krea2";
  castElement("kreaCastFields").hidden = !active;
  castElement("kreaCastPeopleCount").disabled = !active;
  const peopleSection = document.querySelector(".people-section");
  if (peopleSection) peopleSection.hidden = active;
  castElement("kreaCastMode").value = active ? "cast" : "classic";
  if (!active) return;
  const settings = draft.krea_cast;
  if (kreaCastView.invalidCountFor !== settings && document.activeElement !== castElement("kreaCastPeopleCount")) castElement("kreaCastPeopleCount").value = settings.people_count || "";
  castElement("kreaCastOutfitMode").value = settings.outfit_mode;
  for (const section of Object.keys(kreaCastLabels)) {
    const pool = settings[section + "_pool"];
    const row = castElement("kreaCastAxis-" + section);
    row.hidden = section === "clothing" && settings.outfit_mode === "original";
    const total = kreaCastCount(section);
    row.querySelector("[data-cast-total]").textContent = (pool.mode === "all" ? "整个词库" : "指定候选") + (total === null ? "" : ` · ${total} 项`);
    row.querySelector("[data-cast-draw]").value = pool.draw.mode;
    const recent = row.querySelector("[data-cast-recent]");
    recent.disabled = pool.draw.mode === "uniform";
    if (document.activeElement !== recent) recent.value = pool.draw.avoid_recent;
  }
  if (!kreaCastView.library && !kreaCastView.loading && !kreaCastView.loadError) void loadKreaMotifs();
  kreaCastRefreshTotals();
  castElement("kreaCastStatus").textContent = kreaCastIssue() || "";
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
  motionDialog(dialog, true);
}
function kreaMotifHide(id, session = null) {
  const dialog = castElement(id);
  if (session !== null && session !== dialog.dataset.motifSession) return;
  motionDialog(dialog, false);
}
function kreaMotifGroupOptions(select, first) {
  const selected = select.value;
  select.replaceChildren(new Option(first, ""), ...(kreaCastView.library?.groups || []).map(group => new Option(group.name, group.id)));
  if ([...select.options].some(option => option.value === selected)) select.value = selected;
}
function renderKreaMotifs() {
  const dialog = castElement("kreaMotifsDialog");
  if (!dialog.open || !kreaCastActive()) return;
  const library = kreaCastView.library;
  const list = castElement("kreaMotifList");
  const status = castElement("kreaMotifListStatus");
  if (!library || kreaCastView.loadError) {
    list.replaceChildren(); status.textContent = kreaCastView.loadError || "读取中…"; return;
  }
  const selection = draft.krea_cast.motif_pool;
  kreaMotifGroupOptions(castElement("kreaMotifGroupFilter"), "全部分组");
  const query = castElement("kreaMotifSearch").value.trim().toLocaleLowerCase();
  const group = castElement("kreaMotifGroupFilter").value;
  const selectedOnly = castElement("kreaMotifSelectedOnly").checked;
  const favoritesOnly = castElement("kreaMotifFavOnly").checked;
  const ids = new Set(selection.mode === "all" ? selection.excluded_ids : selection.ids);
  const included = id => selection.mode === "all" ? !ids.has(id) : ids.has(id);
  const matches = library.items.filter(item => (!query || (item.title + " " + item.text).toLocaleLowerCase().includes(query))
    && (!group || item.group_ids.includes(group)) && (!favoritesOnly || item.favorite)
    && (!selectedOnly || included(item.id)));
  const pages = Math.max(1, Math.ceil(matches.length / 32));
  kreaCastView.page = Math.min(kreaCastView.page, pages);
  status.textContent = `${matches.length} 条匹配 · ${kreaCastCount("motif")} 条候选`;
  castElement("kreaMotifPage").textContent = `${kreaCastView.page} / ${pages}`;
  castElement("kreaMotifPrev").disabled = kreaCastView.page <= 1;
  castElement("kreaMotifNext").disabled = kreaCastView.page >= pages;
  list.replaceChildren(...matches.slice((kreaCastView.page - 1) * 32, kreaCastView.page * 32).map(item => {
    const row = kreaCastNode("article", undefined, "krea-motif-row");
    const label = kreaCastNode("label");
    const check = kreaCastNode("input");
    check.type = "checkbox"; check.checked = included(item.id);
    check.addEventListener("change", () => { kreaCastSetIncluded(selection, item.id, check.checked); kreaCastChanged(); renderKreaMotifs(); });
    const copy = kreaCastNode("span"); copy.append(kreaCastNode("strong", item.title), kreaCastNode("small", item.text));
    label.append(check, copy);
    const actions = kreaCastNode("div", undefined, "krea-motifs-toolbar");
    const favorite = kreaCastAction(item.favorite ? "★" : "☆", () => mutateKreaMotif("kreaMotifListStatus", async () => {
      await motifRequest("/items/" + encodeURIComponent(item.id), "PATCH", {favorite: !item.favorite});
    }));
    favorite.dataset.storageWrite = "krea_motifs";
    favorite.setAttribute("aria-label", (item.favorite ? "取消收藏 " : "收藏 ") + item.title);
    actions.append(favorite, kreaCastAction("编辑", () => openKreaMotifEditor(item)), kreaCastAction("删除", () => {
      if (window.confirm(`删除母题“${item.title}”？`)) void mutateKreaMotif("kreaMotifListStatus", async () => {
        await motifRequest("/items/" + encodeURIComponent(item.id), "DELETE");
      });
    }));
    actions.lastElementChild.dataset.storageWrite = "krea_motifs";
    row.append(label, actions); return row;
  }));
  if (!matches.length) list.append(kreaCastNode("p", library.items.length ? "没有符合筛选条件的母题。" : "还没有母题。可以新建一篇，或批量导入 JSON、CSV 文件。", "inline-empty"));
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
    if (kreaCastActive()) {
      const ids = new Set(kreaCastView.library?.items.map(item => item.id));
      if (!kreaCastView.loadError && ids) for (const field of ["ids","excluded_ids"]) {
        const pool = draft.krea_cast.motif_pool;
        pool[field] = pool[field].filter(id => ids.has(id));
      }
      kreaCastChanged();
    }
  } catch (error) {
    if (dialog.open && dialog.dataset.motifSession === session) status.textContent = error.message;
  } finally { kreaCastView.busy = false; }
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
  kreaMotifShow("kreaMotifEditor");
}
function resetKreaMotifImport() {
  kreaCastView.validatedImport = null;
  castElement("kreaMotifCommit").disabled = true;
  castElement("kreaMotifImportStatus").textContent = "";
}
function kreaMotifImportBody() {
  return {format: castElement("kreaMotifFormat").value, mode: castElement("kreaMotifImportMode").value, content: castElement("kreaMotifImportText").value};
}
function initializeKreaCast() {
  const on = (id, event, fn) => castElement(id).addEventListener(event, fn);
  for (const [section, label] of Object.entries(kreaCastLabels)) {
    const row = kreaCastNode("section", undefined, "krea-cast-axis"); row.id = "kreaCastAxis-" + section;
    const text = kreaCastNode("div"); text.append(kreaCastNode("strong", label));
    const total = kreaCastNode("small"); total.dataset.castTotal = ""; text.append(total);
    const button = kreaCastAction(section === "motif" ? "管理母题库" : "管理" + label + "池", () => {
      if (section === "motif") { kreaCastView.page = 1; kreaMotifShow("kreaMotifsDialog"); renderKreaMotifs(); void loadKreaMotifs(); }
      else { kreaCastView.totals.clear(); void openPool(section); }
    });
    button.id = kreaCastButtonIds[section]; row.append(text, button);
    const draw = kreaCastNode("label", "抽选方式", "field");
    const select = kreaCastNode("select"); select.dataset.castDraw = ""; select.append(new Option("洗牌袋", "bag"), new Option("完全随机", "uniform")); draw.append(select);
    const recent = kreaCastNode("label", "避开最近抽取", "field");
    const field = kreaCastNode("input"); field.type = "number"; field.min = "0"; field.max = "500"; field.step = "1"; field.dataset.castRecent = ""; recent.append(field);
    select.addEventListener("change", () => { draft.krea_cast[section + "_pool"].draw.mode = select.value; kreaCastChanged(); });
    field.addEventListener("change", () => { draft.krea_cast[section + "_pool"].draw.avoid_recent = Math.min(500, Math.max(0, Math.trunc(field.valueAsNumber || 0))); kreaCastChanged(); });
    row.append(draw, recent); castElement("kreaCastAxes").append(row);
  }
  on("kreaCastMode", "change", event => {
    draft.krea_cast ??= kreaCastSettings();
    draft.krea_cast.enabled = event.target.value === "cast";
    invalidatePoolContext(); renderKreaPromptPool(); kreaCastChanged();
  });
  on("kreaCastPeopleCount", "input", event => {
    const value = event.target.valueAsNumber;
    const valid = Number.isSafeInteger(value) && value >= 1;
    kreaCastView.invalidCountFor = valid ? null : draft.krea_cast;
    if (valid) draft.krea_cast.people_count = value;
    kreaCastChanged();
  });
  on("kreaCastOutfitMode", "change", event => { draft.krea_cast.outfit_mode = event.target.value; kreaCastChanged(); });
  document.querySelectorAll("[data-motif-close]").forEach(button => button.addEventListener("click", () => kreaMotifHide(button.dataset.motifClose)));
  for (const id of ["kreaMotifFavOnly","kreaMotifSelectedOnly","kreaMotifGroupFilter","kreaMotifSearch"])
    on(id, id === "kreaMotifSearch" ? "input" : "change", () => { kreaCastView.page = 1; renderKreaMotifs(); });
  for (const [id, direction] of [["kreaMotifPrev",-1],["kreaMotifNext",1]]) on(id, "click", () => { kreaCastView.page += direction; renderKreaMotifs(); });
  for (const [id, mode] of [["kreaMotifAll","all"],["kreaMotifNone","include"]]) on(id, "click", () => {
    Object.assign(draft.krea_cast.motif_pool, {mode, ids: [], excluded_ids: []}); renderKreaMotifs(); kreaCastChanged();
  });
  on("kreaMotifCreate", "click", () => openKreaMotifEditor());
  on("kreaMotifInsertSlot", "click", () => {
    const input = castElement("kreaMotifText");
    input.setRangeText(castElement("kreaMotifSlot").value, input.selectionStart, input.selectionEnd, "end");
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
  on("kreaMotifImport", "click", () => { ++kreaCastView.fileRead; castElement("kreaMotifImportForm").reset(); resetKreaMotifImport(); kreaMotifShow("kreaMotifImportDialog"); });
  for (const id of ["kreaMotifFormat","kreaMotifImportMode","kreaMotifImportText"]) on(id, "input", resetKreaMotifImport);
  on("kreaMotifFile", "change", async event => {
    const file = event.target.files?.[0]; const read = ++kreaCastView.fileRead; resetKreaMotifImport(); if (!file) return;
    try {
      if (file.size > 5 * 1024 * 1024) throw new Error("导入文件超过 5 MiB");
      const text = await file.text();
      if (read !== kreaCastView.fileRead || !castElement("kreaMotifImportDialog").open) return;
      castElement("kreaMotifImportText").value = text;
      castElement("kreaMotifFormat").value = file.name.toLowerCase().endsWith(".csv") ? "csv" : "json";
    } catch (error) { castElement("kreaMotifImportStatus").textContent = error.message; }
  });
  on("kreaMotifValidate", "click", async () => {
    const body = kreaMotifImportBody(), key = JSON.stringify(body), dialog = castElement("kreaMotifImportDialog");
    const session = dialog.dataset.motifSession;
    const current = () => dialog.open && dialog.dataset.motifSession === session && key === JSON.stringify(kreaMotifImportBody());
    resetKreaMotifImport();
    try {
      const result = await motifRequest("/import/preview", "POST", body);
      if (!current()) return;
      castElement("kreaMotifImportStatus").textContent = result.valid
        ? `共 ${result.summary.total} 条，新增 ${result.summary.new} 条，重复 ${result.summary.duplicates} 条。`
        : result.errors.map(error => `第 ${error.row} 行：${error.message}`).join("\n");
      if (result.valid) { kreaCastView.validatedImport = key; castElement("kreaMotifCommit").disabled = false; }
    } catch (error) { if (current()) castElement("kreaMotifImportStatus").textContent = error.message; }
  });
  on("kreaMotifImportForm", "submit", event => {
    event.preventDefault(); const body = kreaMotifImportBody();
    if (JSON.stringify(body) !== kreaCastView.validatedImport) return;
    if (body.mode === "replace" && !window.confirm("用导入文件替换当前母题库？")) return;
    void mutateKreaMotif("kreaMotifImportStatus", async session => { await motifRequest("/import", "POST", body); kreaMotifHide("kreaMotifImportDialog", session); });
  });
}
