/* The directory belongs to the creative library. Editor choices belong to the
 * shared random draft. Never infer a deletion from the contents of a page. */
globalThis.CustomPools = (() => {
  const byId = id => document.getElementById(id);
  const isCustom = id => typeof id === "string" && /^pool-[a-f0-9]{32}$/.test(id);
  let editor, revision = -1, pools = [], signalKey, started = false;
  let manager, list, confirmation, deleting, busy = false, drag;
  let readSerial = 0, noticeInFlight = false, noticeChecked = false;
  const retired = id => revision >= 0 && isCustom(id) && !pools.some(pool => pool.id === id);

  function forSubmission(settings) {
    return editor?.sanitizeRandomSettings(settings, true) ?? settings;
  }

  // Keep only enabled evidence in the temporary browser import. Disabled
  // editor text is not proof of use. The normalized settings never carry it.
  function recoverLegacy(entry,profile) {
    const enabled = [];
    function remember(settings, mode) {
      if (!settings || typeof settings !== "object") return;
      const active = mode === undefined ? settings.random_expression === true || Boolean(settings.fixed_expression)
        : mode === "fixed" || mode === "pool";
      if (active) enabled.push(settings);
    }
    if (entry.settings.workbench !== "single") {
      remember(entry.settings,entry.profileDrafts?.[profile]?.modes?.expression);
      for (const peer of Object.values(entry.profileDrafts || {})) {
        if (peer?.modes?.expression && !peer.sourceSettings) peer.sourceSettings = {};
        remember(peer?.sourceSettings,peer?.modes?.expression);
      }
    }
    draftNumbers.recover(entry,profile);
    for (const source of enabled) source.random_expression = true;
  }

  function readDirectory(payload) {
    const definitions = payload.pool_definitions;
    if (!Array.isArray(definitions) || !Number.isSafeInteger(payload.pool_revision) || payload.pool_revision < 0
        || definitions.filter(item => item.kind === "builtin").map(item => item.id).join("/") !== "character/clothing/pose/background"
        || definitions.some(item => item.kind !== "builtin" && (item.kind !== "custom" || !isCustom(item.id)
          || typeof item.name !== "string" || !item.name.trim()))
        || new Set(definitions.map(item => item.id)).size !== definitions.length)
      throw new Error("提示词池目录不完整，请重新加载。");
    return definitions.filter(item => item.kind === "custom");
  }
  function rememberedGroups(key, id) {
    try { return new Set(JSON.parse(localStorage.getItem(key) || "{}")[id] || []); }
    catch { return new Set(); }
  }
  function remove(id) {
    const article = ui.dimensionList.querySelector(`[data-section="${id}"]`);
    if (article) {
      ui.dimensionList.dimensionLayout?.observer?.unobserve(article);
      const motion = article.querySelector("[data-fixed]").dimensionPromptMotion;
      motion?.measure?.remove();
      motion?.caretMeasure?.remove();
      if (article.contains(document.activeElement)) byId("manageCustomPools").focus({preventScroll:true});
      article.remove();
    }
    SinglePoolText.forget("anima", id, null);
    for (const state of [draft, ...Object.values(profileDrafts)]) {
      if (!state) continue;
      for (const key of ["modes","pools","counts","fixed"]) delete state[key]?.[id];
      delete state.promptPreviews?.["fixed_" + id];
    }
    draftNumbers?.forgetPool(id);
    for (const map of [SECTION_META, NATIVE_FACET_LABELS, poolViews, collapsedFavoriteGroups, collapsedCustomGroups])
      delete map[id];
    delete config.catalog.counts[id];
    delete PROMPT_FIELD_LABELS["fixed_" + id];
    customTreeInitialized.delete(id);
    poolSelectionStats.delete(id);
    for (const key of singleCatalogViews.keys()) if (key.endsWith(":" + id)) singleCatalogViews.delete(key);
  }
  function closeRemovedViews(removed) {
    if (!removed.length) return;
    if (removed.includes(activeSection) && ui.poolDrawer.classList.contains("open")) {
      ++customEditorSession;
      for (const key of ["customDialog","customGroupDialog","importDialog","favoriteDialog","favoriteSelectionDialog",
        "groupDialog","childGroupDialog","deleteGroupDialog","deleteCustomGroupDialog"]) {
        const dialog = byId(key);
        if (dialog?.open) motionDialog(dialog, false, {immediate:true, restoreFocus:false});
      }
      if (SinglePoolUI.active()) SinglePoolUI.close();
      else closePool();
      toast("当前提示词池已删除。");
    }
    if (removed.includes(activeSection)) activeSection = "character";
    if (removed.includes(suspendedCatalog?.activeSection)) suspendedCatalog.activeSection = "character";
    if (normalizationUndo?.changes?.some(item => removed.includes(item.field.slice(6)))) clearNormalizationUndo();
    invalidatePromptNormalization();
    ++poolTotalsRequest;
  }
  // Keep the focused node attached, including on engines without moveBefore.
  function order(parent, nodes) {
    const focus = nodes.find(node => node.contains(document.activeElement));
    const pivot = nodes.indexOf(focus);
    for (let i = 0; i < pivot; i++) {
      if (parent.children[i] !== nodes[i]) parent.insertBefore(nodes[i], parent.children[i] || null);
    }
    for (let i = nodes.length - 1; i > pivot; i--) {
      const next = nodes[i + 1] || null;
      if (nodes[i].parentNode !== parent || nodes[i].nextElementSibling !== next) parent.insertBefore(nodes[i], next);
    }
  }
  function apply(payload) {
    const next = readDirectory(payload);
    if (payload.pool_revision < revision) return;
    const previous = pools;
    const removed = previous.filter(old => !next.some(item => item.id === old.id)).map(item => item.id);
    const changed = revision < 0 || next.length !== previous.length
      || next.some((item,index) => item.id !== previous[index]?.id || item.name !== previous[index]?.name);
    if (started) closeRemovedViews(removed);
    pools = next;
    revision = config.pool_revision = payload.pool_revision;
    config.pool_definitions = payload.pool_definitions;
    for (const id of removed) remove(id);
    for (const {id, name, count} of pools) {
      SECTION_META[id] = {label:name, singular:name, kicker:"CUSTOM"};
      NATIVE_FACET_LABELS[id] = {categories:"分类", traits:"特征"};
      PROMPT_FIELD_LABELS["fixed_" + id] = "固定" + name;
      config.catalog.counts[id] = count;
      poolViews[id] ??= defaultView();
      collapsedFavoriteGroups[id] ??= rememberedGroups(GROUP_TREE_KEY,id);
      collapsedCustomGroups[id] ??= rememberedGroups(CUSTOM_GROUP_TREE_KEY,id);
      if (started) {
        draft.modes[id] ??= "off";
        draft.counts[id] ??= 1;
        draft.fixed[id] ??= "";
        draft.pools[id] ??= {mode:"include",ids:[],excluded_ids:[]};
      }
    }
    if (changed) {
      SECTIONS.splice(4, SECTIONS.length - 4, ...pools.map(item => item.id));
      const first = PROMPT_FIELD_NAMES.indexOf("fixed_background") + 1;
      PROMPT_FIELD_NAMES.splice(first, previous.length, ...pools.map(item => "fixed_" + item.id));
      editor.configureRandomPools(payload.pool_definitions);
      if (started) refreshViews();
    }
    if (deleting && deleting.revision !== revision) {
      motionDialog(confirmation, false);
      deleting = null;
      feedback("池目录已更新，请重新查看删除影响。", true);
    }
    if (manager.open) renderManager();
  }
  function refreshViews() {
    renderDimensions();
    const nodes = SECTIONS.map(id => ui.dimensionList.querySelector(`[data-section="${id}"]`));
    order(ui.dimensionList, nodes);
    for (const node of nodes.slice(4)) {
      const name = SECTION_META[node.dataset.section].label;
      node.querySelector(".dimension-heading strong").textContent = name;
      node.querySelector(".dimension-heading strong").title = name;
      node.querySelector(".dimension-icon").textContent = Array.from(name)[0];
      node.querySelector(".dimension-mode").setAttribute("aria-label", name + "模式");
      node.querySelector("[data-manage]").setAttribute("aria-label", "管理池 · " + name);
    }
    if (isCustom(activeSection) && SECTION_META[activeSection]) {
      const name = SECTION_META[activeSection].label;
      ui.poolTitle.textContent = name + "池";
      const all = ui.poolSidebar.querySelector(".collections .favorite-all-row .group-select span");
      if (all) all.textContent = "全部" + name;
      if (ui.importDialog.open) updateImportLabels();
      if (ui.favoriteSelectionDialog.open) updateFavoriteSelectionLabels();
    }
    SinglePoolUI.refresh();
    sharedFavoriteDirectoryChanged();
    updatePoolOverview();
    updateGenerationAvailability();
    if (typeof historyFiltersCatalogChanged === "function") historyFiltersCatalogChanged();
    // A cached options result may still offer redraw of a removed pool.
    if (regenerationOptions && selectedRecord && ui.detailDialog.open) {
      regenerationOptions = null;
      void loadRegenerationOptions().catch(error => toast(error.message));
    }
  }
  function feedback(text = "", error = false) {
    const node = byId("customPoolFeedback");
    node.textContent = text; node.hidden = !text; node.classList.toggle("error", error);
  }
  async function refresh() {
    const serial = ++readSerial;
    try {
      const data = await request("/api/custom-pools");
      if (serial === readSerial) apply(data);
    } catch (error) {
      if (serial !== readSerial) return;
      if (manager.open) feedback(error.message, true);
      else toast(error.message);
    }
  }
  async function mutate(suffix, body, success, conflict) {
    if (busy) return;
    busy = true; manager.setAttribute("aria-busy","true");
    feedback();
    try {
      const payload = await request("/api/custom-pools" + suffix, {
        method:"POST", body:JSON.stringify({revision, ...body}),
      });
      ++readSerial;
      apply(payload);
      try { localStorage.setItem(signalKey, String(revision)); } catch { /* Refresh on focus remains available. */ }
      success?.();
    } catch (error) {
      if (error.status === 409) {
        await refresh();
        if (conflict?.()) return;
      }
      feedback(error.message, true);
    } finally {
      busy = false; manager.removeAttribute("aria-busy");
    }
  }
  function openEntries(id) {
    motionDialog(manager, false, {immediate:true,restoreFocus:false});
    ui.dimensionList.querySelector(`[data-manage="${id}"]`)?.focus({preventScroll:true});
    void openPool(id).catch(error => toast(error.message));
  }
  function create(event) {
    event.preventDefault();
    const field = byId("customPoolName"), name = field.value.trim();
    if (!name || Array.from(name).length > 64) { feedback("名称需要 1 至 64 个字。",true); field.focus(); return; }
    const previous = new Set(pools.map(pool => pool.id));
    void mutate("", {name}, () => {
      const added = pools.find(pool => !previous.has(pool.id));
      if (field.value.trim() === name) field.value = "";
      if (added && manager.open) openEntries(added.id);
    });
  }
  function move(id, index) {
    const ids = pools.map(pool => pool.id), from = ids.indexOf(id);
    if (index === from || index < 0 || index >= ids.length || from < 0) return;
    ids.splice(from,1); ids.splice(index,0,id);
    void mutate("/reorder", {ids}, () => {
      const row = rowFor(id);
      row?.scrollIntoView({block:"nearest"});
      feedback(`已移至第 ${index + 1} 位。`);
    });
  }
  const rowFor = id => list.querySelector(`[data-pool-id="${id}"]`);
  function rename(row, editing) {
    const name = row.querySelector("[data-name]"), input = row.querySelector("input");
    name.hidden = !editing; input.hidden = !editing;
    row.querySelector("[data-action=rename]").hidden = editing;
    for (const action of ["save","cancel"]) row.querySelector(`[data-action="${action}"]`).hidden = !editing;
    if (editing) {
      input.dataset.originalName = input.value = name.textContent;
      input.focus(); input.select();
    }
    else row.querySelector("[data-action=rename]").focus({preventScroll:true});
  }
  function save(row) {
    if (busy) return;
    const input = row.querySelector("input"), name = input.value.trim();
    if (!name || Array.from(name).length > 64) { feedback("名称需要 1 至 64 个字。", true); return; }
    const id = row.dataset.poolId;
    if (SECTION_META[id]?.label === name) return rename(row,false);
    // A storage or focus refresh can advance the directory revision while
    // the user is typing. Compare with the name they actually started from.
    function checkName() {
      const current = SECTION_META[id]?.label;
      if (!current || current === input.dataset.originalName) return false;
      input.dataset.originalName = current;
      feedback(`其他窗口已改名为「${current}」。已保留输入，若要覆盖请再次保存。`, true);
      input.focus({preventScroll:true});
      return true;
    }
    if (checkName()) return;
    void mutate("/" + id + "/rename", {name}, () => {
      input.dataset.originalName = name;
      if (input.value.trim() === name) rename(row,false);
      feedback("名称已更新。");
    }, checkName);
  }
  async function askDelete(id) {
    const before = revision;
    try {
      const info = await request(`/api/custom-pools/${id}/impact`);
      if (!manager.open || before !== revision || busy || confirmation.open) return;
      const mode = draft.modes[id];
      const usage = mode === "pool" ? `随机抽取 ${draft.counts[id]} 项` : mode === "fixed" ? "使用固定提示词" : "关闭";
      byId("deletePoolTitle").textContent = `删除「${info.name}」？`;
      byId("deletePoolSummary").textContent =
        `将删除 ${info.count} 个词条、${info.favorites} 条收藏和池内分组，解除 ${info.covers} 张配图的关联。\n` +
        `当前随机稿为「${usage}」，已选 ${selectedCount(id)} 项。删除后会移除这份搭配，无法撤销。\n` +
        "单图中已插入的文字、历史作品和已排队任务会保留。";
      deleting = {id, revision, impact_revision:info.impact_revision};
      motionDialog(confirmation,true);
    } catch (error) { feedback(error.message,true); }
  }
  function makeRow(id) {
    const row = document.createElement("li");
    row.dataset.poolId = id;
    row.innerHTML = `<button type="button" class="pool-grip" data-action="drag" title="拖动排序，也可用上下方向键" aria-keyshortcuts="ArrowUp ArrowDown">⠿</button>
      <div class="pool-name">
        <button type="button" data-name data-action="open"></button>
        <input type="text" maxlength="128" hidden>
        <small></small>
      </div>
      <div class="directory-actions"></div>`;
    for (const [action,label] of [["up","↑"],["down","↓"],["rename","改名"],["save","保存"],["cancel","取消"],["delete","删除"]]) {
      const button = document.createElement("button");
      button.type = "button"; button.dataset.action = action;
      button.className = "button compact " + (action === "delete" ? "danger" : "ghost");
      button.textContent = label;
      button.hidden = action === "save" || action === "cancel";
      if (action !== "cancel") button.dataset.storageWrite = "custom_prompts";
      row.lastElementChild.append(button);
    }
    row.firstElementChild.dataset.storageWrite = "custom_prompts";
    return row;
  }
  function renderManager() {
    endDrag();
    for (const row of [...list.children]) if (retired(row.dataset.poolId)) row.remove();
    const nodes = pools.map(({id,name,count},i) => {
      const row = rowFor(id) || makeRow(id);
      const open = row.querySelector("[data-name]");
      open.textContent = name;
      open.title = "管理词条 · " + name;
      row.querySelector("input").setAttribute("aria-label","新名称 · " + name);
      row.querySelector("small").textContent = `${count} 个词条`;
      for (const [action,label] of [["up","上移"],["down","下移"],["drag","拖动排序"],["rename","改名"],["delete","删除"]]) {
        const button = row.querySelector(`[data-action="${action}"]`);
        button.setAttribute("aria-label", label + " · " + name);
        if (action === "up" || action === "down") button.setAttribute("aria-disabled", String(action === "up" ? !i : i === pools.length-1));
      }
      return row;
    });
    order(list, nodes);
    byId("customPoolEmpty").hidden = Boolean(nodes.length);
    protectStorageControls();
  }
  function click(event) {
    const button = event.target.closest("[data-action]");
    if (!button || busy || button.getAttribute("aria-disabled") === "true") return;
    const row = button.closest("li"), id = row.dataset.poolId;
    switch (button.dataset.action) {
      case "open": openEntries(id); break;
      case "rename": rename(row,true); break;
      case "cancel": rename(row,false); break;
      case "save": save(row); break;
      case "delete": void askDelete(id); break;
      case "up": move(id,pools.findIndex(item => item.id === id) - 1); break;
      case "down": move(id,pools.findIndex(item => item.id === id) + 1); break;
    }
  }
  function startDrag(event) {
    const grip = event.target.closest(".pool-grip");
    if (!grip || grip.disabled || busy || event.button !== 0 || drag) return;
    grip.focus({preventScroll:true}); grip.setPointerCapture(event.pointerId);
    const row = grip.closest("li");
    drag = {grip,row, pointer:event.pointerId, target:row};
    row.classList.add("moving");
  }
  function trackDrag(event) {
    if (!drag || event.pointerId !== drag.pointer) return;
    const bounds = list.getBoundingClientRect();
    if (event.clientY < bounds.top + 24) list.scrollTop -= 20;
    else if (event.clientY > bounds.bottom - 24) list.scrollTop += 20;
    const rows = [...list.children], target = rows.find(row => event.clientY < row.getBoundingClientRect().bottom) || rows.at(-1);
    drag.target.removeAttribute("data-drop");
    drag.target = target;
    if (target !== drag.row) target.dataset.drop = rows.indexOf(target) > rows.indexOf(drag.row) ? "after" : "before";
  }
  function endDrag(event) {
    if (!drag || event && event.pointerId !== drag.pointer) return;
    const {row,target} = drag;
    drag = null;
    row.classList.remove("moving"); target.removeAttribute("data-drop");
    if (event?.type === "pointerup") move(row.dataset.poolId, [...list.children].indexOf(target));
  }
  function bind() {
    byId("manageCustomPools").addEventListener("click", () => {
      feedback(); renderManager(); motionDialog(manager,true);
      byId("customPoolName").focus();
      void refresh();
    });
    manager.querySelector("[data-close]").addEventListener("click", () => motionDialog(manager,false));
    byId("createCustomPool").addEventListener("submit",create);
    list.addEventListener("click",click);
    list.addEventListener("keydown",event => {
      if (event.isComposing) return;
      const row = event.target.closest("li");
      if (row && event.target.matches("input") && ["Enter","Escape"].includes(event.key)) {
        event.preventDefault();
        if (event.key === "Escape") rename(row,false);
        else save(row);
      } else if (row && event.target.matches(".pool-grip") && ["ArrowUp","ArrowDown"].includes(event.key)) {
        event.preventDefault();
        move(row.dataset.poolId, [...list.children].indexOf(row) + (event.key === "ArrowUp" ? -1 : 1));
      }
    });
    list.addEventListener("pointerdown",startDrag);
    list.addEventListener("pointermove",trackDrag);
    for (const event of ["pointerup","pointercancel","lostpointercapture"]) list.addEventListener(event,endDrag);
    confirmation.querySelector("[data-cancel]").addEventListener("click",() => motionDialog(confirmation,false));
    confirmation.querySelector("form").addEventListener("submit",event => {
      event.preventDefault();
      if (!deleting || deleting.revision !== revision || busy) return;
      const {id, impact_revision} = deleting;
      deleting = null;
      motionDialog(confirmation,false);
      void mutate("/" + id + "/delete", {impact_revision}, () => {
        feedback("已删除自定义池。"); byId("customPoolName").focus();
      });
    });
    confirmation.addEventListener("close",() => { deleting = null; });
    byId("poolMigrationNotice").querySelector("button").addEventListener("click",() => { byId("poolMigrationNotice").hidden = true; });
    window.addEventListener("storage",event => { if (event.key === signalKey) void refresh(); });
    window.addEventListener("focus",() => { if (started && !document.hidden) void refresh(); });
    document.addEventListener("visibilitychange",() => { if (!document.hidden) void showNotice(); });
  }
  async function showNotice() {
    if (!started || !editor.consumePoolNotice || noticeInFlight || noticeChecked || document.hidden || singleWorkbenchActive()) return;
    noticeInFlight = true;
    try {
      if (await editor.consumePoolNotice()) byId("poolMigrationNotice").hidden = false;
      noticeChecked = true;
    } catch (error) { toast(error.message); }
    finally { noticeInFlight = false; }
  }
  function initialize(payload, modules, databaseId) {
    editor = modules;
    signalKey = "atelier:custom-pools:" + databaseId;
    manager = byId("customPoolsDialog");
    list = byId("customPoolList");
    confirmation = byId("deletePoolDialog");
    apply(payload);
    bind();
  }
  function ready() {
    started = true;
    if (pools.length) refreshViews();
    void showNotice();
  }
  function redrawChoices(settings, choices, preserve) {
    const parent = ui.redrawSections;
    const checked = new Set(preserve ? selectedRedrawSections() : []);
    for (const label of parent.querySelectorAll("[data-custom-redraw]")) label.remove();
    for (const {id,name} of Array.isArray(settings?.custom_pools) ? settings.custom_pools : []) {
      if (!isCustom(id) || !choices?.[id]) continue;
      const label = document.createElement("label"), input = document.createElement("input");
      input.type = "checkbox"; input.value = id; input.checked = checked.has(id);
      label.dataset.customRedraw = id;
      label.append(input,document.createTextNode(name || choices[id].label));
      parent.append(label);
    }
  }
  function prepareEntry(section,item) {
    const custom = isCustom(section);
    byId("customPoolMeta").hidden = !custom;
    byId("customSubtitleLabel").textContent = custom ? "备注" : "副标题";
    for (const key of ["categories","traits"]) {
      const input = byId(key === "categories" ? "customPoolCategories" : "customPoolTraits");
      input.value = (item?.[key] || []).join(", ");
    }
  }
  function entryFields(payload,previous) {
    for (const key of ["gender","hair","eye","copyright"]) delete payload[key];
    for (const key of ["categories","traits"]) {
      const input = byId(key === "categories" ? "customPoolCategories" : "customPoolTraits");
      if (previous && input.value === (previous[key] || []).join(", ")) delete payload[key];
      else payload[key] = input.value.split(/[,，]/).map(value => value.trim()).filter(Boolean);
    }
  }
  return {initialize,ready,showNotice,isCustom,retired,forSubmission,recoverLegacy,redrawChoices,prepareEntry,entryFields,
    setVisible(visible) { byId("manageCustomPools").hidden = !visible; },
    sanitize(settings) { return editor?.sanitizeRandomSettings(settings) ?? settings; }};
})();
