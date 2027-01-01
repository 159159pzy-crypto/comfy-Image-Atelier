/* Shared fixed-artist grammar for the directory and hand-authored field.
   Keep in step with prompt_lex.artist_tags, including legacy @a@b. */
(function initializeArtistLibrary(root) {
  "use strict";
  function names(value, special = []) {
    const values = new Map(), known = special.map(name => name.toLowerCase());
    const push = raw => {
      let token = raw.trim(), match;
      while ((match = /^\((.*):-?\d+(?:\.\d+)?\)$/.exec(token))) token = match[1].trim();
      const name = token.replace(/^(?:@|by )/i, "").trim();
      if (name && !values.has(name.toLowerCase())) values.set(name.toLowerCase(), name);
    };
    function add(token) {
      if (!token) return;
      if (/[()[\]{}'"\\“”‘’「」『』]/.test(token)) return push(token);
      let start = 0;
      const lower = token.toLowerCase();
      for (const split of token.matchAll(/\s+(?=@)|(?<=[\p{L}\p{N}_])(?=@)/gu)) {
        if (split.index <= start) continue;
        const offset = start + (token[start] === "@" ? 1 : lower.startsWith("by ", start) ? 3 : 0);
        if (known.some(name => offset + name.length > split.index && lower.startsWith(name, offset)
            && (!token[offset + name.length] || /[@\s]/.test(token[offset + name.length])))) continue;
        push(token.slice(start, split.index));
        start = split.index + split[0].length;
      }
      push(token.slice(start));
    }
    const pairs = { "(": ")", "[": "]", "{": "}" }, stack = [];
    const quotes = { '"': '"', "'": "'", "“": "”", "‘": "’", "「": "」", "『": "』" };
    let start = 0;
    for (let i = 0; i < value.length; i++) {
      const c = value[i];
      if (c === "\\") { i++; continue; }
      if (quotes[c] && !(c === "'" && /[\p{L}\p{N}_]/u.test(value[i - 1] || ""))) {
        let j = i + 1;
        for (; j < value.length && value[j] !== quotes[c]; j++) if (value[j] === "\\") j++;
        if (j < value.length) { i = j; continue; }
      }
      if (pairs[c]) stack.push(pairs[c]);
      else if (stack.length && stack.at(-1) === c) stack.pop();
      else if (!stack.length && /[,，､\n\r]/.test(c)) {
        add(value.slice(start, i).trim()); start = i + 1;
      }
    }
    add(value.slice(start).trim());
    return [...values.values()];
  }
  function append(source, items, special) {
    const seen = new Set(names(source, special).map(name => name.toLowerCase())), fresh = [];
    for (const item of items) {
      const trigger = (item.trigger || item.name || "").trim(), key = trigger.toLowerCase();
      if (trigger && !seen.has(key)) { fresh.push("@" + trigger); seen.add(key); }
    }
    const separator = !fresh.length || !source.trim() ? "" : /[,，､]\s*$/.test(source) ? (/\s$/.test(source) ? "" : " ") : ", ";
    const text = source + separator + fresh.join(", ");
    if ([...text].length > 20000) throw new Error("追加后超过 20,000 个字符，请减少勾选人数。");
    return { text, added: fresh.length };
  }
  function localized(en, zh, mode) {
    if (!zh || mode === "en") return en;
    return mode === "bilingual" && zh !== en ? zh + " / " + en : zh;
  }
  function cardCaption(item, mode) {
    return {
      title: localized(item.name, item.nickname, mode),
      score: item.score == null ? "" : Math.round(item.score * 100) + "%"
    };
  }
  if (typeof module !== "undefined" && module.exports) module.exports = { names, append, cardCaption };
  if (!root.document) return;

  const $ = id => document.getElementById(id), dialog = $("artistLibraryDialog"), grid = $("artistLibraryGrid"),
    sidebar = $("artistSidebar"), field = $("manual_artist"), search = $("artistLibrarySearch"),
    selected = $("artistOnlySelected"), language = $("artistLanguage"), sort = $("artistSort"),
    toggle = $("artistToggleSidebar"), staged = new Map(), mobile = matchMedia("(max-width: 620px)");
  const api = "/api/animadex/artists", esc = root.escapeHtml;
  const previews = root.PoolBrowser.createPreviewLoader(grid);
  const json = (url, data, method = "POST", signal) =>
    root.request(url, { method, body: JSON.stringify(data), signal });
  const display = (element, open) => root.motionDialog(element, open);
  const blankFilters = () => ({ collection: "", custom_group: "", categories: [], score: "", count_bucket: "", source: "" });
  let filters = blankFilters(), page = 1, data = { items: [], groups: [], customGroups: [], pages: 1 };
  let special = [], generation = 0, session = 0, loading = false, saving = false;
  let searchTimer, pollTimer, feedbackTimer, controller, status, batchController;
  const fixedNames = () => names(field.value, special);
  const groups = custom => (custom ? data.customGroups : data.groups) || [];
  const key = item => (item.trigger || item.name).toLowerCase();
  const collapsed = { favorite: new Set(), custom: new Set() };
  const selection = () => [...staged.values()];
  function message(element, text) {
    element.textContent = text || "";
    element.hidden = !text;
  }
  function notify(text) {
    clearTimeout(feedbackTimer);
    $("artistFeedback").textContent = text;
    feedbackTimer = setTimeout(() => { $("artistFeedback").textContent = ""; }, 2500);
  }
  function error(text, retry = false) {
    const box = $("artistLibraryError");
    box.hidden = !text;
    box.querySelector("span").textContent = text || "";
    $("artistRetry").hidden = !retry;
  }
  function ask(title, text) {
    const modal = $("artistConfirm");
    $("artistConfirmTitle").textContent = title;
    $("artistConfirmText").textContent = text;
    modal.returnValue = "";
    return new Promise(resolve => {
      modal.addEventListener("close", () => resolve(modal.returnValue === "confirm"), { once: true });
      display(modal, true);
    });
  }
  function openForm(id) {
    const modal = $(id);
    const opener = document.activeElement;
    const cardId = opener.closest(".artist-card")?.dataset.artistId;
    const group = opener.closest(".favorite-tree-row")?.dataset.groupId;
    const tree = opener.closest(".custom-group-section") ? ".custom-group-section" : ".collections";
    // Saving may replace both the grid and the tree before native focus restoration runs.
    modal.addEventListener("close", () => {
      if (modal.open || !dialog.open || !root.StudioMotion.target(dialog) || dialog.contains(document.activeElement)) return;
      let target = opener;
      if (!opener.isConnected && cardId) {
        const card = [...grid.children].find(node => node.dataset.artistId === cardId);
        target = card?.querySelector(opener.classList.contains("item-edit") ? ".item-edit" : ".favorite-settings");
      } else if (!opener.isConnected && opener.closest(".facet-section")) {
        const section = sidebar.querySelector(tree);
        const row = [...(section?.querySelectorAll("[data-group-id]") || [])].find(node => node.dataset.groupId === group);
        target = row?.querySelector(".collection-edit") || section?.querySelector(".facet-heading button");
      }
      (target?.isConnected && !target.disabled && !target.closest("[inert]") ? target : search).focus({ preventScroll: true });
    }, { once: true });
    message(modal.querySelector(".field-error"), "");
    display(modal, true);
  }
  function setSidebar(open, immediate = false) {
    root.setPoolSidebarOpen(open, { immediate, sidebar, toggle });
  }
  function params() {
    return { ...filters, local_only: filters.source === "local", favorites_only: filters.source === "favorites",
      selected_names: fixedNames(), selected_only: selected.checked, q: search.value.trim(), sort: sort.value,
      page, limit: 36 };
  }
  function refreshControls() {
    const count = staged.size, disabled = loading || saving || !!batchController, fixed = fixedNames().length;
    $("artistPreviousPage").disabled = disabled || page <= 1;
    $("artistNextPage").disabled = disabled || page >= data.pages;
    $("artistPageLabel").textContent = `${page} / ${data.pages || 1}`;
    $("artistSelectionLabel").textContent = `已勾选 ${count.toLocaleString()} 位 · 固定画师 ${fixed} 位`;
    $("artistResultSummary").textContent = data.total == null ? "" : `匹配 ${data.total.toLocaleString()} 位 · 本页 ${data.items.length} 位`;
    $("artistAppendStaged").disabled = saving || !!batchController || (loading && !!count);
    $("artistAppendStaged").textContent = count ? "追加所选" : "完成";
    $("artistClearStaged").disabled = saving || (!count && !batchController);
    $("artistManageSelection").disabled = disabled || !count;
    $("artistSelectPage").disabled = disabled || !data.items.length;
    $("artistAppendFiltered").disabled = disabled || !data.total;
    $("artistDeselectMatches").disabled = disabled || !count || !data.total;
    $("artistDeselectPage").disabled = disabled || !data.items.some(item => staged.has(item.id));
    for (const card of grid.querySelectorAll(".artist-card")) {
      const checked = staged.has(card.dataset.artistId);
      card.querySelector("input").checked = checked;
      card.classList.toggle("selected", checked);
    }
  }
  function cancelQuery() {
    generation++;
    previews.stop();
    controller?.abort();
    cancelBatch();
    clearTimeout(searchTimer);
  }
  function cancelBatch() {
    batchController?.abort();
    batchController = null;
  }
  function load(reset = false, delay = 0) {
    cancelQuery();
    if (reset) page = 1;
    loading = true;
    grid.setAttribute("aria-busy", "true");
    refreshControls();
    if (delay) searchTimer = setTimeout(() => load(), delay);
    else return query(generation);
  }
  async function query(ticket) {
    controller = new AbortController();
    error("");
    try {
      const queryArgs = params();
      const result = await json(api + "/query", queryArgs, "POST", controller.signal);
      if (ticket !== generation || !dialog.open) return;
      special = result.special_triggers || special;
      if (selected.checked && JSON.stringify(queryArgs.selected_names) !== JSON.stringify(fixedNames())) return load();
      const changed = data.page !== result.page || data.items[0]?.id !== result.items[0]?.id;
      data = result;
      page = data.page || 1;
      for (const item of data.items) if (staged.has(item.id)) staged.set(item.id, item);
      renderSidebar();
      renderCards(changed);
    } catch (e) {
      if (ticket !== generation) return;
      error(e.message || "无法读取画师目录", true);
      grid.replaceChildren();
      data = { ...data, items: [], pages: 1, total: null };
      page = 1;
    } finally {
      if (ticket === generation) {
        loading = false;
        grid.removeAttribute("aria-busy");
        refreshControls();
      }
    }
  }
  async function checkStatus(epoch) {
    clearTimeout(pollTimer);
    try {
      const result = await root.request("/api/animadex/status");
      if (epoch !== session || !dialog.open) return;
      const becameReady = status && !status.snapshot_ready && result.snapshot_ready;
      status = result;
      special = result.special_triggers || special;
      const sync = result.sync, terminal = !sync || ["failed", "not_configured", "ready", "idle", "completed"].includes(sync.state);
      message($("artistLibraryStatus"), result.snapshot_ready ? "" : terminal
        ? "离线目录尚未就绪，仍可使用本地画师。请在启动器检查 AnimaDex 设置。"
        : `${sync.message || "正在准备目录"} ${sync.percent || 0}%`);
      if (becameReady) load(true);
      if (!terminal && !result.snapshot_ready) pollTimer = setTimeout(() => checkStatus(epoch), 1200);
    } catch (e) {
      if (epoch === session) message($("artistLibraryStatus"), "目录状态暂不可用");
    }
  }
  function filterChanged() {
    if (mobile.matches) setSidebar(false);
    load(true);
  }
  function groupPath(group, custom) {
    const labels = [], seen = new Set();
    while (group && !seen.has(group.id)) {
      seen.add(group.id);
      labels.unshift(group.id === "default" ? "我的收藏" : group.name);
      group = groups(custom).find(item => item.id === group.parentId);
    }
    return labels.join(" / ");
  }
  function toggleTree(custom, id) {
    const type = custom ? "custom" : "favorite", set = collapsed[type];
    if (set.has(id)) set.delete(id); else set.add(id);
    root.renderPoolSidebarAnimated(new Set(), type, { sidebar, renderTree });
  }
  function renderTree(tree, type) {
    const custom = type === "custom", filter = custom ? "custom_group" : "collection";
    const all = groups(custom);
    root.renderFavoriteTree(tree, { filters: { collection: filters[filter] } }, {
      custom, label: "不限分组", count: "", collapsed: collapsed[type],
      path: group => groupPath(group, custom),
      children: parent => all.filter(item => (item.parentId || null) === parent),
      toggle: id => toggleTree(custom, id),
      select(id) {
        filters[filter] = id;
        if (!custom && id) filters.source = "";
        filterChanged();
      },
      edit: group => editGroup(custom, group.isSystem ? null : group, group.isSystem ? group.id : "")
    });
  }
  const labels = { "Anime Coloring": "动画上色", "Unique": "独特画风", "Webmaster Curated": "站长精选",
    "__uncategorized__": "未分类" };
  const category = value => localized(value === "__uncategorized__" ? "Uncategorized" : value, labels[value], language.value);
  function renderSidebar() {
    const fragment = document.createDocumentFragment(), facets = data.facets || {};
    const sources = document.createElement("section");
    sources.className = "facet-section";
    for (const [value, title, count] of [["", "全部画师", data.pool_total], ["favorites", "全部收藏", data.favorite_total], ["local", "本地画师", data.local_total]]) {
      const button = document.createElement("button");
      button.type = "button";
      button.classList.toggle("active", filters.source === value && (value !== "" || (!filters.collection && !filters.custom_group)));
      button.dataset.artistSource = value;
      button.innerHTML = `<span>${title}</span><small>${esc(count)}</small>`;
      button.onclick = () => {
        filters.source = value; filters.collection = "";
        if (!value) filters.custom_group = "";
        filterChanged();
      };
      sources.append(button);
    }
    fragment.append(sources);
    for (const custom of [false, true]) {
      const section = document.createElement("section"), title = custom ? "自定义分组" : "收藏分组";
      section.className = "facet-section " + (custom ? "custom-group-section" : "collections");
      section.innerHTML = `<div class="facet-heading"><h3>${title}</h3><button type="button" title="新建${title}" aria-label="新建${title}">+</button></div><div></div>`;
      section.querySelector("button").onclick = () => editGroup(custom);
      renderTree(section.lastElementChild, custom ? "custom" : "favorite");
      fragment.append(section);
    }
    for (const [title, items, kind] of [["画风分类", facets.categories, "categories"], ["评分", facets.score, "score"], ["作品数量", facets.count, "count_bucket"]]) {
      const options = (items || []).map(item => ({ ...item, value: String(item.value) }));
      const section = root.sidebarSection(title, options, kind, filters[kind], kind === "categories", {
        filters, change: filterChanged,
        label: item => kind === "categories" ? category(item.value) : item.label
      });
      if (section) fragment.append(section);
    }
    const top = sidebar.scrollTop;
    const buttons = [...sidebar.querySelectorAll("button")], focus = buttons.indexOf(document.activeElement);
    sidebar.replaceChildren(fragment);
    sidebar.scrollTop = top;
    if (focus >= 0 && !sidebar.inert) sidebar.querySelectorAll("button")[focus]?.focus({ preventScroll: true });
  }

  function renderCards(reset = false) {
    previews.stop();
    const fixed = new Set(fixedNames().map(name => name.toLowerCase()));
    const fragment = document.createDocumentFragment(), scroll = grid.scrollTop;
    const focus = document.activeElement;
    const focusedId = focus.closest(".artist-card")?.dataset.artistId;
    for (const item of data.items) {
      const card = document.createElement("article");
      card.className = "artist-card pool-item" + (item.favorite ? " favorite" : "");
      card.dataset.artistId = item.id;
      const added = fixed.has(key(item)), { title, score } = cardCaption(item, language.value);
      const heart = item.favorite ? "取消收藏" : "加入收藏";
      card.innerHTML = `<label class="artist-card-pick"><input type="checkbox" aria-label="勾选 ${esc(item.name)}">
        <div class="artist-card-content"><h3>${esc(title)}</h3></div>
        </label><div class="artist-card-actions"><div class="item-tools">
          <button class="favorite-toggle artist-card-favorite ${item.favorite ? "active" : ""}" type="button" aria-label="${heart}" title="${heart}" aria-pressed="${!!item.favorite}">${item.favorite ? "♥" : "♡"}</button>
          <button class="favorite-settings" type="button" title="收藏与分组" aria-label="收藏与分组">⋮</button>
          ${item.origin === "custom" ? '<button class="item-edit artist-card-edit" type="button" title="编辑本地画师" aria-label="编辑本地画师">✎</button>' : ""}
        </div>
        ${score ? '<span class="artist-card-metrics"><span>评分 </span><b>' + score + "</b></span>" : ""}
        <button type="button" class="button ghost compact artist-card-add" ${added ? "disabled" : ""} title="${added ? "已在固定画师" : "追加到固定画师"}">${added ? "已固定" : "追加"}</button></div>`;
      const pick = card.querySelector("label");
      function placeholder(text) {
        const node = document.createElement("span");
        node.className = "artist-card-placeholder";
        node.innerHTML = `<b>${esc(Array.from(item.name)[0]?.toUpperCase())}</b>${text}`;
        return node;
      }
      if (item.preview) {
        const image = document.createElement("img");
        image.className = "artist-card-image";
        image.decoding = "async";
        image.alt = item.name + " 画风缩略图";
        image.onerror = () => image.replaceWith(placeholder("预览暂不可用"));
        image.dataset.preview = item.preview;
        pick.prepend(image);
      } else pick.prepend(placeholder("暂无预览"));
      pick.querySelector("input").onchange = event => {
        cancelBatch();
        if (event.target.checked) staged.set(item.id, item); else staged.delete(item.id);
        refreshControls();
      };
      card.querySelector(".favorite-toggle").onclick = () => mutate(dialog, async () => {
        await json("/api/favorites/artist/item?model_profile=anima",
          { name: item.name, artistId: item.id, favorite: !item.favorite }, "PUT");
        return item.favorite ? "已取消收藏" : "已加入收藏";
      });
      card.querySelector(".favorite-settings").onclick = () => openSelection([item]);
      card.querySelector(".artist-card-add").onclick = () => appendToField([item], false);
      if (item.origin === "custom") card.querySelector(".item-edit").onclick = () => editCustom(item);
      fragment.append(card);
    }
    if (!data.items.length) {
      const empty = document.createElement("div");
      empty.className = "pool-empty";
      empty.textContent = selected.checked ? "没有匹配的固定画师" : "没有匹配的画师";
      fragment.append(empty);
    }
    grid.replaceChildren(fragment);
    grid.scrollTop = reset ? 0 : scroll;
    if (dialog.open) previews.start();
    if (focusedId) {
      const card = [...grid.children].find(node => node.dataset.artistId === focusedId);
      const last = card?.querySelector(focus.tagName === "INPUT" ? "input" : "." + focus.classList[0]);
      (last && !last.disabled ? last : card?.querySelector("input") || search).focus({ preventScroll: true });
    }
    refreshControls();
  }
  async function selectMatches(remove) {
    if (loading || saving || batchController) return;
    const task = new AbortController();
    batchController = task;
    refreshControls();
    try {
      const matches = await json(api + "/query", { ...params(), names_only: true }, "POST", task.signal);
      if (task !== batchController || !dialog.open) return;
      for (const item of matches.items) {
        if (remove) staged.delete(item.id); else staged.set(item.id, item);
      }
      notify(`已${remove ? "取消" : "勾选"} ${matches.items.length.toLocaleString()} 位匹配画师`);
    } catch (e) {
      if (task === batchController) error(e.message);
    } finally {
      if (task === batchController) { batchController = null; refreshControls(); }
    }
  }
  async function appendToField(items, batch) {
    if (!items.length) return display(dialog, false);
    error("");
    const source = field.value;
    let result;
    try { result = append(source, items, special); }
    catch (e) { error(e.message); return; }
    if (!result.added) {
      if (batch) { staged.clear(); refreshControls(); }
      return notify("所选画师均已在固定画师中");
    }
    if (batch && !await ask("追加固定画师", `已勾选 ${items.length} 位，去重后将新增 ${result.added} 位画师。${result.added < items.length ? "已在名单中的画师会跳过。" : ""}`)) return;
    if (source !== field.value) return error("固定画师已变化，请重新核对后追加。");
    field.value = result.text;
    field.dispatchEvent(new Event("input", { bubbles: true }));
    field.dispatchEvent(new Event("change", { bubbles: true }));
    for (const item of items) staged.delete(item.id);
    notify(`已追加 ${result.added} 位画师`);
    if (selected.checked) load(); else renderCards();
  }
  async function mutate(modal, run, reset = false) {
    if (saving) return;
    const epoch = session, box = modal.querySelector(".field-error");
    const showError = text => box ? message(box, text) : error(text);
    showError("");
    saving = true;
    const controls = [...modal.querySelectorAll("button:enabled, input:enabled, select:enabled")];
    const focus = document.activeElement;
    const focusId = focus.closest(".artist-card")?.dataset.artistId;
    const focusButton = focus.classList[0];
    for (const control of controls) control.disabled = true;
    modal.setAttribute("aria-busy", "true");
    try {
      const text = await run();
      if (modal !== dialog) display(modal, false);
      if (typeof root.singleWorkbenchFavoritesChanged === "function")
        root.singleWorkbenchFavoritesChanged({ section: "artist", model_profile: "anima" });
      if (dialog.open) {
        await load(reset && epoch === session);
        if (epoch === session) notify(text);
      }
    } catch (e) { showError(e.message || "保存失败"); }
    finally {
      for (const control of controls) if (control.isConnected) control.disabled = false;
      modal.removeAttribute("aria-busy");
      saving = false;
      refreshControls();
      if (root.StudioMotion.target(modal)) {
        const card = focusId && [...grid.children].find(node => node.dataset.artistId === focusId);
        const target = focus.isConnected ? focus : card && focusButton && card.querySelector("." + focusButton);
        (target || search).focus({ preventScroll: true });
      }
    }
  }
  function fillGroups(select, custom, empty, current = "", exclude = "") {
    const rows = groups(custom), options = [];
    if (empty) options.push(new Option(empty, ""));
    for (const group of rows) {
      if (exclude) {
        let node = group;
        while (node && node.id !== exclude) node = rows.find(item => item.id === node.parentId);
        if (node) continue;
      }
      options.push(new Option(groupPath(group, custom), group.id));
    }
    select.replaceChildren(...options);
    if (current && options.some(option => option.value === current)) select.value = current;
  }
  function editGroup(custom, group = null, parentId = "") {
    const modal = $("artistGroupDialog"), groupTitle = custom ? "自定义分组" : "收藏分组";
    const url = (custom ? api + "/groups" : "/api/favorites/artist/groups") + (group ? "/" + encodeURIComponent(group.id) : "");
    $("artistGroupTitle").textContent = (group ? "编辑" : "新建") + groupTitle;
    $("artistGroupName").value = group?.name || "";
    fillGroups($("artistGroupParent"), custom, "无上级分组", group?.parentId || parentId, group?.id);
    $("artistGroupDelete").hidden = !group;
    $("artistGroupDelete").onclick = async () => {
      if (!await ask("删除" + groupTitle, `删除“${group.name}”？画师条目会保留。`)) return;
      mutate(modal, async () => {
        await root.request(url + (custom ? "" : "?deleteItems=0"), { method: "DELETE" });
        filters[custom ? "custom_group" : "collection"] = "";
        return "分组已删除";
      }, true);
    };
    $("artistGroupForm").onsubmit = event => {
      event.preventDefault();
      mutate(modal, async () => {
        const parent = $("artistGroupParent").value;
        await json(url, { name: $("artistGroupName").value.trim(), parentId: parent || null }, group ? "PUT" : "POST");
        collapsed[custom ? "custom" : "favorite"].delete(parent);
        return "分组已保存";
      });
    };
    openForm(modal.id);
  }
  function openSelection(items) {
    const modal = $("artistSelectionDialog"), ids = items.map(item => item.id);
    const first = items.length === 1 ? items[0] : null;
    $("artistManageTitle").textContent = `收藏与分组 · ${ids.length} 位`;
    fillGroups($("artistFavoriteTarget"), false, "", filters.collection || first?.groupIds?.[0]);
    fillGroups($("artistGroupTarget"), true, "不分组", filters.custom_group || first?.customGroupId);
    for (const [id, action] of [["artistFavoriteStaged", "add"], ["artistUnfavoriteStaged", "remove"], ["artistMoveStaged", "move"]]) {
      $(id).disabled = action !== "move" && !groups(false).length;
      $(id).onclick = async () => {
        const groupId = $("artistFavoriteTarget").value, customGroupId = $("artistGroupTarget").value;
        if (ids.length > 1 && !await ask($(id).textContent, `确认对 ${ids.length} 位画师执行“${$(id).textContent}”？`)) return;
        mutate(modal, async () => {
          if (action === "add") await json(api + "/favorite-selection", { ids, groupIds: [groupId] });
          if (action === "remove") await json(api + "/favorite-group-selection", { ids, groupId, favorite: false });
          if (action === "move") await json(api + "/group-selection", { ids, customGroupId });
          return `已更新 ${ids.length} 位画师的分组`;
        });
      };
    }
    openForm(modal.id);
  }
  function editCustom(item = null) {
    const modal = $("artistCustomDialog"), input = $("artistCustomPreview"), box = $("artistPreviewBox");
    const url = api + "/custom" + (item ? "/" + encodeURIComponent(item.id) : "");
    $("artistCustomTitle").textContent = item ? "编辑本地画师" : "添加本地画师";
    $("artistCustomName").value = item?.name || "";
    $("artistCustomNickname").value = item?.nickname || "";
    fillGroups($("artistCustomGroup"), true, "不分组", item ? item.customGroupId : filters.custom_group);
    input.value = "";
    let removePreview = false, previewUrl;
    const updatePreview = () => {
      if (previewUrl) URL.revokeObjectURL(previewUrl);
      const file = input.files[0];
      previewUrl = file ? URL.createObjectURL(file) : "";
      const preview = previewUrl || (!removePreview && item?.preview);
      box.hidden = !preview;
      if (preview) box.querySelector("img").src = preview;
      else box.querySelector("img").removeAttribute("src");
    };
    input.onchange = updatePreview;
    updatePreview();
    $("artistRemovePreview").onclick = () => { removePreview = true; input.value = ""; updatePreview(); };
    modal.onclose = () => { if (previewUrl) URL.revokeObjectURL(previewUrl); };
    $("artistCustomDelete").hidden = !item;
    $("artistCustomDelete").onclick = async () => {
      if (!await ask("删除本地画师", `删除“${item.name}”及其收藏和本地预览图？`)) return;
      mutate(modal, async () => {
        await root.request(url, { method: "DELETE" });
        staged.delete(item.id);
        return "本地画师已删除";
      });
    };
    $("artistCustomForm").onsubmit = event => {
      event.preventDefault();
      mutate(modal, async () => {
        const file = input.files[0], method = item ? "PUT" : "POST";
        const entry = { name: $("artistCustomName").value.trim(), nickname: $("artistCustomNickname").value.trim(),
          customGroupId: $("artistCustomGroup").value, removePreview: !file && removePreview };
        let saved;
        if (file) {
          const form = new FormData();
          form.append("entry", JSON.stringify(entry));
          form.append("image", file, file.name);
          saved = await root.request(url, { method, headers: {}, body: form });
        } else saved = await json(url, entry, method);
        if (item && staged.has(item.id)) staged.set(item.id, saved);
        return "本地画师已保存";
      }, !item);
    };
    openForm(modal.id);
  }

  let importTicket = 0, pendingImport = null;
  const importDialog = $("artistImportDialog"), importFile = $("artistImportFile"), importSave = $("artistImportSave");
  async function previewImport() {
    const ticket = ++importTicket, file = importFile.files[0];
    const summary = $("artistImportSummary"), results = $("artistImportRows"), box = importDialog.querySelector(".field-error");
    results.replaceChildren();
    importSave.disabled = true;
    pendingImport = null;
    summary.textContent = file ? "正在检查文件…" : "选择 JSON 或 CSV 文件预览。";
    message(box, "");
    if (!file) return;
    try {
      const text = (await file.text()).replace(/^\uFEFF/, "");
      if (ticket !== importTicket) return;
      const payload = { conflict: $("artistImportConflict").value };
      if (/\.json$/i.test(file.name)) {
        const value = JSON.parse(text);
        payload.rows = Array.isArray(value) ? value : value?.items;
        if (!Array.isArray(payload.rows)) throw new Error("JSON 需要画师列表或包含 items 的对象。");
      } else payload.csv = text;
      const preview = await json(api + "/import/preview", payload);
      if (ticket !== importTicket) return;
      const actions = { create: "新增", update: "覆盖", skip: "跳过", error: "错误" };
      summary.textContent = `${file.name} · 新增 ${preview.createCount} · 覆盖 ${preview.updateCount} · 跳过 ${preview.skipCount} · 错误 ${preview.errorCount}`;
      results.innerHTML = preview.rows.map(row => {
        const details = [row.nickname, row.customGroup, ...(row.groups || [])].filter(Boolean).join(" · ");
        return `<div class="import-row" data-status="${row.action === "update" ? "conflict" : esc(row.action)}">
          <span>${esc(row.row)}</span><span class="import-status">${actions[row.action]}</span>
          <span>${esc(row.name)}</span><span>${esc(row.message || details)}</span></div>`;
      }).join("");
      if (!preview.errorCount && (preview.createCount || preview.updateCount)) {
        pendingImport = { ...payload, revision: preview.revision };
        importSave.disabled = false;
      }
    } catch (e) {
      if (ticket !== importTicket) return;
      summary.textContent = file.name;
      message(box, e instanceof SyntaxError ? "JSON 格式有误，请检查文件。" : e.message);
    }
  }
  $("artistImport").onclick = () => {
    importFile.value = "";
    $("artistImportConflict").value = "skip";
    previewImport();
    openForm("artistImportDialog");
  };
  importFile.onchange = previewImport;
  $("artistImportConflict").onchange = previewImport;
  importDialog.onclose = () => { importTicket++; pendingImport = null; };
  $("artistImportForm").onsubmit = event => {
    event.preventDefault();
    if (pendingImport) mutate(importDialog, async () => {
      const result = await json(api + "/import", pendingImport);
      return `已导入 ${result.importedCount} 位画师`;
    }, true);
  };
  $("artistMore").onclick = () => {
    const cache = status?.cache;
    $("artistCacheUsage").textContent = cache ? `角色与画师预览缓存 · ${(cache.used_bytes / 1048576).toFixed(1)} MB / ${Math.round(cache.quota_bytes / 1048576)} MB` : "角色与画师预览缓存";
    openForm("artistMoreDialog");
  };
  $("artistCacheClear").onclick = async () => {
    if (!await ask("清理预览缓存", "将清除已缓存的角色和画师缩略图，包括收藏预览。之后按需重新下载。")) return;
    mutate($("artistMoreDialog"), async () => {
      await root.request("/api/animadex/cache", { method: "DELETE" });
      checkStatus(session);
      return "预览缓存已清理";
    });
  };
  $("openArtistLibrary").onclick = () => {
    session++;
    status = null;
    staged.clear();
    setSidebar(false, true);
    notify("");
    message($("artistLibraryStatus"), "");
    display(dialog, true);
    if (!mobile.matches) search.focus({ preventScroll: true });
    checkStatus(session);
    load(true);
  };
  for (const close of document.querySelectorAll("[data-artist-close]")) close.onclick = () => display(close.closest("dialog"), false);
  for (const modal of document.querySelectorAll('dialog[id^="artist"]')) {
    modal.addEventListener("cancel", event => {
      if (modal.hasAttribute("aria-busy")) event.preventDefault();
      else if (modal === dialog && sidebar.classList.contains("mobile-open")) {
        event.preventDefault(); setSidebar(false); toggle.focus();
      }
    }, true);
    modal.addEventListener("click", event => {
      if (modal.hasAttribute("aria-busy") && event.target === modal) event.preventDefault();
    }, true);
  }
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    session++; cancelQuery();
    clearTimeout(pollTimer);
    clearTimeout(feedbackTimer);
  });
  sidebar.addEventListener("keydown", event => {
    if (event.target.closest("button") && ["Enter", " "].includes(event.key)) return;
    root.handleGroupTreeKeydown(event, {
      group: (custom, id) => groups(custom).find(item => item.id === id),
      toggle: toggleTree,
    });
  });
  mobile.addEventListener("change", () => setSidebar(false, true));
  toggle.onclick = () => setSidebar(!sidebar.classList.contains("mobile-open"));
  // Chromium consumes Escape on a nonempty search field before dialog.cancel.
  search.onkeydown = event => {
    if (event.key !== "Escape" || event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    event.stopPropagation();
    if (saving) return;
    if (sidebar.classList.contains("mobile-open")) { setSidebar(false); toggle.focus(); }
    else display(dialog, false);
  };
  search.oninput = event => { if (!event.isComposing) load(true, 160); };
  search.oncompositionend = () => load(true, 160);
  sort.onchange = selected.onchange = () => load(true);
  language.onchange = () => { renderSidebar(); renderCards(); };
  $("artistClearFilters").onclick = () => {
    filters = blankFilters(); selected.checked = false; search.value = "";
    filterChanged();
  };
  $("artistRetry").onclick = () => { checkStatus(session); load(); };
  $("artistPreviousPage").onclick = () => { page--; load(); };
  $("artistNextPage").onclick = () => { page++; load(); };
  $("artistSelectPage").onclick = () => {
    for (const item of data.items) staged.set(item.id, item);
    refreshControls();
  };
  $("artistAppendFiltered").onclick = () => selectMatches(false);
  $("artistDeselectMatches").onclick = () => { display($("artistMoreDialog"), false); selectMatches(true); };
  $("artistDeselectPage").onclick = () => {
    display($("artistMoreDialog"), false);
    for (const item of data.items) staged.delete(item.id);
    refreshControls();
  };
  $("artistClearStaged").onclick = () => { cancelBatch(); staged.clear(); error(""); refreshControls(); };
  $("artistManageSelection").onclick = () => openSelection(selection());
  $("artistAppendStaged").onclick = () => appendToField(selection(), true);
  $("artistAddCustom").onclick = () => editCustom();
})(globalThis);
