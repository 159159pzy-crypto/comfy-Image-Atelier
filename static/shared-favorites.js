/* Model-owned favorite editing and shared resource change notifications. */
const SHARED_FAVORITES_KEY = "anima-studio:favorites-updated";
const SHARED_FAVORITES_VIEW_KEY = "anima-studio:favorite-views:v1";
const sharedFavoritesState = {
  ready: false, profile: "", host: "", epoch: 0,
  views: {}, targets: {}, saveTargets: {}, editor: null, refreshTimer: null,
  changeRevision: 0, reconciled: new Map(), refreshFailed: false,
};

function favoriteSourceProfile() {
  if (globalThis.SinglePoolUI?.active()) return SinglePoolUI.source();
  const profile = currentProfile();
  if (profile !== "moss_image") return profile;
  if (typeof singleWorkbenchActive === "function" && singleWorkbenchActive()) {
    return document.getElementById("mossFavoriteSource")?.value === "anima" ? "anima" : "krea2";
  }
  return document.getElementById("mossPromptSource")?.value === "krea_cards" ? "krea2" : "anima";
}

// Source changes own cache invalidation; retrying this refresh never repeats a write.
function poolSourceChanged(change = {}, broadcast = true) {
  sharedFavoritesChanged({ ...change, sourceChange: true }, broadcast);
}
function prunePoolSourceSelections(profile, section, ids) {
  const deleted = new Set(ids || []);
  if (!deleted.size || profile !== "anima") return;
  const prune = state => {
    const selection = state?.pools?.[section];
    if (selection) for (const key of ["ids", "excluded_ids"]) selection[key] = (selection[key] || []).filter(id => !deleted.has(id));
  };
  if (typeof profileDrafts !== "undefined") {
    prune(profileDrafts.anima); prune(profileDrafts.moss_image);
  }
  if (typeof singleWorkbenchState !== "undefined") for (const workbench of Object.values(singleWorkbenchState.drafts || {})) {
    for (const [savedProfile, saved] of Object.entries(workbench || {})) {
      if (savedProfile === "anima" || savedProfile === "moss_image") prune(saved?.settings);
      prune(saved?.profileDrafts?.anima); prune(saved?.profileDrafts?.moss_image);
    }
  }
  if (typeof draft !== "undefined" && (currentProfile() === "moss_image" || favoriteSourceProfile() === "anima")) prune(draft);
  if (typeof schedulePersist === "function") schedulePersist();
}
function poolMutationError(error, context = {}) {
  const payload = error.payload || {};
  if (payload.source_committed === true) {
    poolSourceChanged({ ...context, ...payload });
    return `源词条已提交，关联同步未完成：${error.message}。请先刷新状态，不要重复提交。${payload.recovery_required ? "需要恢复存储后重试同步。" : ""}`;
  }
  return `${payload.source_committed === false ? "更改未提交，编辑内容已保留。" : ""}${error.message}${payload.recovery_required ? " 请恢复存储后重试，编辑内容已保留。" : ""}`;
}
async function ensurePoolReconciled(profile = favoriteSourceProfile(), section = sharedFavoritesView(profile).section) {
  if (profile !== "anima" || section === "artist") return;
  const key = `${profile}:${section}`, state = sharedFavoritesState;
  if (!state.reconciled.has(key)) {
    const pending = request(sharedFavoriteUrl(section, "/reconcile", profile), { method: "POST", body: "{}" })
      .then(result => {
        state.reconciled.set(key, true);
        if (result.deletedItemIds?.length || result.updatedItemIds?.length || result.favoritesSync?.updatedCount || result.favoritesSync?.deletedCount) sharedFavoritesChanged({ ...result, model_profile: profile, section, refresh: false }, false);
        return result;
      })
      .catch(error => { state.reconciled.delete(key); throw error; });
    state.reconciled.set(key, pending);
  }
  return state.reconciled.get(key);
}
function showPoolRefreshFailure(failed, message = "内容已保存，列表刷新失败。请重新刷新，操作不会重复提交。") {
  sharedFavoritesState.refreshFailed = failed;
  const notice = document.getElementById("poolRefreshNotice");
  if (!notice) return;
  notice.hidden = !failed;
  const text = document.getElementById("poolRefreshMessage");
  if (text) text.textContent = message;
}
async function refreshPoolLifecycle() {
  const state = sharedFavoritesState, profile = favoriteSourceProfile();
  const revision = state.changeRevision;
  const tasks = [];
  const singlePool = globalThis.SinglePoolUI?.active();
  if (profile === "anima") {
    if (!singlePool && typeof refreshPoolSelectionTotals === "function") tasks.push(refreshPoolSelectionTotals({ throwOnError: true }));
    if (typeof activeSection !== "undefined" && ui.poolDrawer?.classList.contains("open")) {
      const section = activeSection;
      tasks.push(Promise.all([loadFavorites(section, { throwOnError: true }), section === "artist" ? null : loadCustomGroups(section, { throwOnError: true })]).then(() => {
        if (profile === favoriteSourceProfile() && section === activeSection && revision === state.changeRevision) return loadPool({ throwOnError: true });
      }));
    }
  } else if ((!singlePool || SinglePoolUI.current("motif")) && typeof loadKreaMotifs === "function") tasks.push(loadKreaMotifs({ throwOnError: true }));
  const results = await Promise.allSettled(tasks);
  if (revision !== state.changeRevision || profile !== favoriteSourceProfile()) return;
  showPoolRefreshFailure(results.some(result => result.status === "rejected"));
}

function sharedFavoriteUrl(section, suffix = "", profile = favoriteSourceProfile()) {
  return `/api/favorites/${section}${suffix}${suffix.includes("?") ? "&" : "?"}model_profile=${encodeURIComponent(profile)}`;
}
function sharedFavoritesView(profile = favoriteSourceProfile()) {
  const view = sharedFavoritesState.views[profile] ||= { section: "character", groups: {} };
  if (profile === "krea2") view.section = "motif";
  else if (![...SECTIONS, "artist"].includes(view.section)) view.section = "character";
  return view;
}
function sharedFavoritesRememberView() {
  try { localStorage.setItem(SHARED_FAVORITES_VIEW_KEY, JSON.stringify(sharedFavoritesState.views)); } catch { /* Optional UI preference. */ }
}
function sharedFavoriteTarget(workbench) {
  const remembered = sharedFavoritesState.targets[workbench];
  if (remembered && document.contains(remembered)) return remembered;
  return document.getElementById(workbench === "single" ? "single_positive_prompt" : "extra_prompt");
}
function sharedFavoriteSource(target, preserve = false) {
  if (!target) return "";
  const start = target.selectionStart ?? 0, end = target.selectionEnd ?? start;
  const text = end > start ? target.value.slice(start, end) : target.value;
  return preserve ? text : text.trim();
}
function sharedFavoriteCapturedSource(workbench) {
  const target = sharedFavoritesState.saveTargets[workbench] || sharedFavoriteTarget(workbench);
  const text = sharedFavoriteSource(target, favoriteSourceProfile() === "krea2");
  const start = target?.selectionStart ?? 0, end = target?.selectionEnd ?? start;
  const whole = end === start || (start === 0 && end === target.value.length);
  const metadata = whole && typeof promptPoolMetadataForText === "function"
    ? promptPoolMetadataForText(currentProfile(), text, target) : null;
  return { text, metadata };
}
function sharedFavoritesResetModel() {
  const state = sharedFavoritesState;
  const host = currentProfile(), profile = favoriteSourceProfile();
  if (!state.ready || (state.profile === profile && state.host === host)) return;
  if (state.host !== host) { state.targets = {}; state.saveTargets = {}; }
  state.host = host; state.profile = profile;
  state.epoch++;
  state.editor = null;
  for (const id of ["sharedFavoriteDialog", "favoriteDialog", "favoriteSelectionDialog", "groupDialog", "childGroupDialog", "deleteGroupDialog"]) {
    const dialog = document.getElementById(id);
    if (dialog?.open) motionDialog(dialog, false);
  }
  if (typeof favoritesData !== "undefined") { favoritesData = { groups: [], items: [], favorite_keys: [] }; favoritesAvailable = false; ++favoritesRequest; }
  if (ui.poolDrawer.classList.contains("open")) closePool();
}
function sharedFavoriteProtect(control, section, custom = false) {
  control.toggleAttribute("data-favorite-extension-write", /^pool-[a-f0-9]{32}$/.test(section));
  control.toggleAttribute("data-favorite-custom-write", custom && section !== "motif" && section !== "artist");
  if (section === "motif") control.setAttribute("data-storage-write", "krea_motifs");
  else control.removeAttribute("data-storage-write");
}
function sharedFavoriteGroupName(group, groups) {
  const names = [group.id === "default" ? "我的收藏" : group.name], seen = new Set([group.id]);
  for (let parent = groups.find(item => item.id === group.parentId); parent && !seen.has(parent.id); parent = groups.find(item => item.id === parent.parentId)) {
    seen.add(parent.id); names.unshift(parent.id === "default" ? "我的收藏" : parent.name);
  }
  return names.join(" / ");
}
function sharedFavoriteRenderChecks(groups, selected = ["default"]) {
  document.getElementById("sharedFavoriteGroups").replaceChildren(...groups.map(group => {
    const label = document.createElement("label"); label.className = "favorite-group-check";
    const checkbox = document.createElement("input"); checkbox.type = "checkbox"; checkbox.value = group.id; checkbox.checked = selected.includes(group.id);
    const name = document.createElement("span"); name.textContent = sharedFavoriteGroupName(group, groups);
    label.append(checkbox, name); return label;
  }));
}
function sharedFavoriteEditorError(message = "") {
  const error = document.getElementById("sharedFavoriteError");
  error.textContent = message; error.hidden = !message;
}
async function sharedFavoriteEditorGroups(editor, selected) {
  const token = ++editor.request, section = editor.section;
  document.getElementById("sharedFavoriteSave").disabled = true;
  document.getElementById("sharedFavoriteCreateGroup").disabled = true;
  document.getElementById("sharedFavoriteGroups").replaceChildren();
  try {
    if (section !== "motif" && sharedFavoritesState.reconciled.get(`${editor.profile}:${section}`) !== true) await ensurePoolReconciled(editor.profile, section);
    if (sharedFavoritesState.editor !== editor || editor.profile !== favoriteSourceProfile() || token !== editor.request || section !== editor.section) return;
    const data = await request(section === "motif" ? "/api/krea-motifs/folders" : sharedFavoriteUrl(section, "", editor.profile));
    if (sharedFavoritesState.editor !== editor || editor.profile !== favoriteSourceProfile() || token !== editor.request || section !== editor.section) return;
    editor.data = section === "motif" ? { groups: data.folders } : data;
    const groups = editor.data.groups || [];
    const available = selected?.filter(id => groups.some(group => group.id === id));
    sharedFavoriteRenderChecks(groups, available?.length ? available : section === "motif" ? [] : ["default"]);
    sharedFavoriteEditorError();
    sharedFavoriteValidate();
  } catch (error) { if (sharedFavoritesState.editor === editor && token === editor.request) sharedFavoriteEditorError(error.message); }
}
function sharedFavoriteValidate() {
  const editor = sharedFavoritesState.editor;
  const save = document.getElementById("sharedFavoriteSave");
  const blocked = !editor?.data || editor.busy || editor.groupBusy;
  save.disabled = blocked || !document.getElementById("sharedFavoriteText").value.trim()
    || !document.getElementById("sharedFavoriteName").value.trim();
  if (editor) {
    sharedFavoriteProtect(save, editor.section, true);
    const createGroup = document.getElementById("sharedFavoriteCreateGroup");
    createGroup.disabled = Boolean(blocked);
    sharedFavoriteProtect(createGroup, editor.section);
    document.getElementById("sharedFavoriteSection").disabled = editor.busy || editor.groupBusy || editor.profile === "krea2";
  }
  if (typeof protectStorageControls === "function") protectStorageControls();
}
function sharedFavoriteOpen(workbench, { section = null, text = null, metadata = null } = {}) {
  const profile = favoriteSourceProfile(), view = sharedFavoritesView(profile);
  section = profile === "krea2" ? "motif" : section || (view.section === "artist" ? "character" : view.section);
  const editor = { profile, section, workbench, request: 0, data: null, busy: false };
  sharedFavoritesState.editor = editor;
  document.getElementById("sharedFavoriteHeading").textContent = section === "motif" ? "收藏为母题" : "收藏提示词 · Anima";
  const captured = text === null ? sharedFavoriteCapturedSource(workbench) : { text, metadata };
  const content = captured.text;
  document.getElementById("sharedFavoriteName").value = captured.metadata?.title || content.trim().split(/\r?\n/)[0].slice(0, 80);
  const subtitle = document.getElementById("sharedFavoriteSubtitle");
  subtitle.value = captured.metadata?.subtitle || ""; subtitle.closest("label").hidden = section === "motif";
  const textarea = document.getElementById("sharedFavoriteText"); textarea.value = content; textarea.readOnly = false;
  const hint = document.getElementById("sharedFavoriteTextHint");
  hint.hidden = false;
  hint.textContent = section === "motif" ? "收藏到个人收藏夹。已有相同正文时只增加收藏归属，保留原文与分组。" : "保存后加入对应池并收藏，不自动勾选随机生成。";
  const label = section === "motif" ? "个人收藏夹" : "分组";
  document.getElementById("sharedFavoriteGroupLabel").textContent = label + "（可多选）";
  document.getElementById("sharedFavoriteCreateGroup").textContent = "新建" + label;
  document.getElementById("sharedFavoriteNewGroup").placeholder = "新" + label + "名称";
  document.getElementById("sharedFavoriteNewGroup").setAttribute("aria-label", "新建" + label + "名称");
  const category = document.getElementById("sharedFavoriteSection");
  category.replaceChildren(...(profile === "krea2" ? ["motif"] : SECTIONS).map(value => new Option(value === "motif" ? "母题" : SECTION_META[value]?.label || value, value)));
  category.value = section; category.disabled = profile === "krea2";
  document.getElementById("sharedFavoriteNewGroup").value = "";
  sharedFavoriteEditorError(); sharedFavoriteValidate();
  motionDialog(document.getElementById("sharedFavoriteDialog"), true);
  void sharedFavoriteEditorGroups(editor, view.groups[section] && view.groups[section] !== "__all__" ? [view.groups[section]] : ["default"]);
}
function sharedFavoriteDirectoryChanged() {
  const editor = sharedFavoritesState.editor;
  if (!editor || editor.profile !== "anima") return;
  const select = document.getElementById("sharedFavoriteSection");
  select.replaceChildren(...SECTIONS.map(id => new Option(SECTION_META[id].label, id)));
  if (SECTIONS.includes(editor.section)) { select.value = editor.section; return; }
  // Preserve typed content and require an explicit new destination.
  ++editor.request;
  editor.data = null;
  editor.section = "";
  editor.groupBusy = false;
  select.selectedIndex = -1;
  document.getElementById("sharedFavoriteGroups").replaceChildren();
  sharedFavoriteValidate();
  sharedFavoriteEditorError("原目标池已删除，请重新选择收藏位置。");
}
async function sharedFavoriteSave(event) {
  event.preventDefault();
  const editor = sharedFavoritesState.editor;
  if (!editor?.data || editor.profile !== favoriteSourceProfile() || editor.busy || editor.groupBusy) return;
  const rawText = document.getElementById("sharedFavoriteText").value;
  const text = rawText.trim(), title = document.getElementById("sharedFavoriteName").value.trim();
  const subtitle = document.getElementById("sharedFavoriteSubtitle").value.trim();
  const groupIds = [...document.querySelectorAll("#sharedFavoriteGroups input:checked")].map(input => input.value);
  const motif = editor.section === "motif";
  if (!title || !text || (!motif && !groupIds.length)) { sharedFavoriteEditorError(!title ? "主标题不能为空" : !text ? "提示词内容不能为空" : "请选择至少一个收藏分组"); return; }
  editor.busy = true; sharedFavoriteValidate(); sharedFavoriteEditorError();
  try {
    const body = motif ? { title, text: rawText, folder_ids: groupIds } : { title, subtitle, text, groupIds };
    const url = motif ? "/api/krea-motifs/favorite-text" : sharedFavoriteUrl(editor.section, "/text", editor.profile);
    const result = await request(url, { method: "POST", body: JSON.stringify(body) });
    if (motif) sharedFavoritesChanged({ model_profile: "krea2", section: "motif", updatedItemIds: [result.id] });
    if (sharedFavoritesState.editor !== editor || editor.profile !== favoriteSourceProfile()) return;
    motionDialog(document.getElementById("sharedFavoriteDialog"), false); sharedFavoritesState.editor = null;
    toast(motif ? "已收藏母题" : "已收藏并加入词池");
  } catch (error) { if (sharedFavoritesState.editor === editor) sharedFavoriteEditorError(poolMutationError(error, { model_profile: editor.profile, section: editor.section })); }
  finally { editor.busy = false; if (sharedFavoritesState.editor === editor) sharedFavoriteValidate(); }
}
async function sharedFavoriteCreateGroup() {
  const editor = sharedFavoritesState.editor, name = document.getElementById("sharedFavoriteNewGroup").value.trim();
  if (!editor?.data || !name || editor.busy || editor.groupBusy || editor.profile !== favoriteSourceProfile()) return;
  const section = editor.section, token = editor.request;
  editor.groupBusy = true; sharedFavoriteValidate();
  try {
    const before = new Set((editor.data?.groups || []).map(group => group.id));
    const motif = section === "motif";
    const result = await request(motif ? "/api/krea-motifs/folders" : sharedFavoriteUrl(section, "/groups", editor.profile), { method: "POST", body: JSON.stringify({ name }) });
    if (motif) sharedFavoritesChanged({ model_profile: "krea2", section: "motif" });
    if (sharedFavoritesState.editor !== editor || editor.section !== section || editor.request !== token) return;
    const selected = [...document.querySelectorAll("#sharedFavoriteGroups input:checked")].map(input => input.value);
    const data = motif ? { groups: [...editor.data.groups, result] } : result;
    selected.push(...(data.groups || []).filter(group => !before.has(group.id)).map(group => group.id));
    editor.data = data; sharedFavoriteRenderChecks(data.groups || [], selected); document.getElementById("sharedFavoriteNewGroup").value = ""; sharedFavoriteEditorError();
  } catch (error) { if (sharedFavoritesState.editor === editor && editor.section === section && editor.request === token) sharedFavoriteEditorError(error.message); }
  finally {
    if (sharedFavoritesState.editor === editor && editor.section === section && editor.request === token) {
      editor.groupBusy = false;
      sharedFavoriteValidate();
    }
  }
}
function sharedFavoritesChanged(change = {}, broadcast = true) {
  const { model_profile = favoriteSourceProfile(), section = sharedFavoritesView(model_profile).section, deletedItemIds = [], updatedItemIds = [], refresh = true } = change;
  const state = sharedFavoritesState;
  if (model_profile === "krea2" && section !== "motif") return;
  if (deletedItemIds.length) globalThis.SinglePoolText?.forget(model_profile, section, deletedItemIds);
  if (deletedItemIds.length && typeof singleWorkbenchState !== "undefined") {
    singleWorkbenchState.randomDraft?.removeCandidates(section, deletedItemIds, broadcast);
  }
  prunePoolSourceSelections(model_profile, section, deletedItemIds);
  if (typeof kreaCastCatalogChanged === "function" && model_profile === "anima" && ["character", "clothing"].includes(section)) kreaCastCatalogChanged(section, deletedItemIds, refresh);
  if (broadcast) {
    try { localStorage.setItem(SHARED_FAVORITES_KEY, JSON.stringify({ model_profile, section, deletedItemIds, updatedItemIds, sourceChange: Boolean(change.sourceChange), nonce: `${Date.now()}-${Math.random()}` })); } catch { /* Same-page refresh remains available. */ }
  }
  if (section === "motif" && model_profile === "krea2") {
    if (deletedItemIds.length && typeof kreaCastFilterCandidates === "function") {
      const deleted = new Set(deletedItemIds);
      kreaCastFilterCandidates("motif", id => !deleted.has(id));
      schedulePersist();
    }
    if (refresh && typeof kreaCastView !== "undefined") {
      ++kreaCastView.revision;
      kreaCastView.library = null; kreaCastView.loading = null; kreaCastView.loadError = "";
    }
  }
  if (model_profile !== favoriteSourceProfile()) return;
  state.changeRevision++;
  if (model_profile === "anima") {
    if (typeof favoritesRequest !== "undefined") favoritesRequest++;
    if (typeof customGroupsRequest !== "undefined") customGroupsRequest++;
    if (typeof poolRequest !== "undefined") poolRequest++;
    if (typeof poolSelectionOperation !== "undefined") poolSelectionOperation = null;
    if (typeof poolResultContext !== "undefined") poolResultContext = "";
    if (typeof ui !== "undefined" && ui.poolGrid) ui.poolGrid.inert = true;
    if (typeof favoritesData !== "undefined" && typeof activeSection !== "undefined" && activeSection === section) {
      favoritesData = { groups: [], items: [], favorite_keys: [] }; favoritesAvailable = false;
    }
    if (typeof poolSelectionStats !== "undefined") poolSelectionStats.delete(section);
    if (typeof poseItemCache !== "undefined") for (const id of [...deletedItemIds, ...updatedItemIds]) poseItemCache.delete(id);
  }
  if (!state.ready || !refresh) return;
  clearTimeout(state.refreshTimer);
  state.refreshTimer = setTimeout(() => { if (model_profile === favoriteSourceProfile()) void refreshPoolLifecycle(); }, 0);
}
function initializeSharedFavorites() {
  const state = sharedFavoritesState;
  if (state.ready) return;
  document.getElementById("poolRefreshRetry")?.addEventListener("click", () => void refreshPoolLifecycle());
  try { state.views = JSON.parse(localStorage.getItem(SHARED_FAVORITES_VIEW_KEY) || "{}") || {}; } catch { state.views = {}; }
  document.getElementById("singleFavoriteOpen").addEventListener("click", () => SinglePoolUI.open());
  const save = document.getElementById("singleFavoriteSave");
  let selectedSource = null;
  save.addEventListener("pointerdown", () => { selectedSource = sharedFavoriteCapturedSource("single"); });
  save.addEventListener("pointercancel", () => { selectedSource = null; });
  save.addEventListener("pointerleave", () => { selectedSource = null; });
  save.addEventListener("click", () => {
    sharedFavoriteOpen("single", selectedSource || sharedFavoriteCapturedSource("single"));
    selectedSource = null;
  });
  for (const target of document.querySelectorAll("[data-single-prompt], #singleProcessedPrompt")) {
    for (const type of ["focus", "input", "select"]) target.addEventListener(type, () => {
      state.targets.single = target; state.saveTargets.single = target;
    });
  }
  for (const target of document.querySelectorAll("#rewriteResult, #reverseResult")) {
    for (const type of ["focus", "input", "select"]) target.addEventListener(type, () => { state.saveTargets.single = target; });
  }
  document.getElementById("sharedFavoriteForm").addEventListener("submit", sharedFavoriteSave);
  document.getElementById("sharedFavoriteText").addEventListener("input", sharedFavoriteValidate);
  document.getElementById("sharedFavoriteName").addEventListener("input", sharedFavoriteValidate);
  document.getElementById("sharedFavoriteSection").addEventListener("change", event => {
    const editor = state.editor;
    if (!editor || editor.busy || editor.groupBusy) return;
    editor.section = event.target.value; editor.data = null; void sharedFavoriteEditorGroups(editor);
  });
  document.getElementById("sharedFavoriteCreateGroup").addEventListener("click", sharedFavoriteCreateGroup);
  for (const button of document.querySelectorAll("[data-close-shared-favorite]")) button.addEventListener("click", () => motionDialog(document.getElementById(button.dataset.closeSharedFavorite), false));
  document.getElementById("sharedFavoriteDialog").addEventListener("close", event => { if (!event.currentTarget.open) state.editor = null; });
  window.addEventListener("storage", event => {
    if (event.key !== SHARED_FAVORITES_KEY || !event.newValue) return;
    try { const message = JSON.parse(event.newValue); if (message.model_profile && message.section) sharedFavoritesChanged(message, false); } catch { /* Ignore legacy/non-JSON notifications. */ }
  });
  window.addEventListener("focus", () => sharedFavoritesChanged({ model_profile: favoriteSourceProfile() }, false));
  state.ready = true; sharedFavoritesResetModel();
}
