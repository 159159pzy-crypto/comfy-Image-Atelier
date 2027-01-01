/* Common dimensions are a small, shared catalog beside the base sampler controls. */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (root) {
    root.CommonDimensions = api;
    if (root.document) api.initializeCommonDimensions();
  }
})(typeof globalThis === "undefined" ? this : globalThis, function () {
  const endpoint = "/api/common-dimensions";
  const clone = value => JSON.parse(JSON.stringify(value));

  // Preserve nominal ratios after pixel alignment. Older servers used prose names.
  function dimensionLabel(item) {
    if (!item.id.startsWith("builtin:") || /^\d+:\d+$/.test(item.name)) return item.name;
    let a = item.width, b = item.height;
    while (b) [a, b] = [b, a % b];
    return `${item.width / a}:${item.height / a}`;
  }

  function createCommonDimensionsController({ request, widthInput, heightInput, currentProfile, warnInvalid,
    makeEvent = (type, input) => new input.ownerDocument.defaultView.Event(type, { bubbles: true }) }) {
    if (typeof request !== "function" || !widthInput || !heightInput) throw new TypeError("尺寸目录需要请求函数和宽高控件");
    let builtins = [], custom = [], revision = 0, pendingWrite = null;

    function profileBuiltins() {
      if (currentProfile?.() !== "moss_image") return builtins;
      const align = pixels => Math.round(pixels / 16) * 16;
      return builtins.map(item => ({ ...item, width: align(item.width), height: align(item.height) }));
    }
    function snapshot() { return { builtins: clone(profileBuiltins()), custom: clone(custom) }; }
    async function load() {
      const read = ++revision;
      // A quick close/reopen should see the result of the outgoing edit.
      if (pendingWrite) await pendingWrite.catch(() => {});
      if (read !== revision) return snapshot();
      const payload = await request(endpoint);
      if (read !== revision) return snapshot();
      if (!payload || !Array.isArray(payload.builtins) || !Array.isArray(payload.custom))
        throw new Error("常用尺寸列表格式无效");
      builtins = clone(payload.builtins);
      custom = clone(payload.custom);
      return snapshot();
    }
    function find(itemId) { return [...profileBuiltins(), ...custom].find(item => item.id === itemId) || null; }
    function apply(itemId) {
      const item = find(itemId);
      if (!item) return false;
      if (currentProfile?.() === "moss_image" && (item.width % 16 || item.height % 16)) {
        warnInvalid?.(item, "apply");
        return false;
      }
      widthInput.value = String(item.width);
      heightInput.value = String(item.height);
      for (const input of [widthInput, heightInput]) {
        input.dispatchEvent(makeEvent("input", input));
        input.dispatchEvent(makeEvent("change", input));
      }
      return true;
    }
    async function add(name) {
      const response = await request(endpoint, { method: "POST", body: JSON.stringify({
        name, width: Number(widthInput.value), height: Number(heightInput.value),
      }) });
      if (!response?.item) throw new Error("常用尺寸保存回执无效");
      custom = [...custom.filter(item => item.id !== response.item.id), clone(response.item)];
      return clone(response.item);
    }
    async function rename(itemId, name) {
      const response = await request(`${endpoint}/${encodeURIComponent(itemId)}`, {
        method: "PUT", body: JSON.stringify({ name }),
      });
      if (!response?.item) throw new Error("常用尺寸改名回执无效");
      custom = custom.map(item => item.id === itemId ? clone(response.item) : item);
      return clone(response.item);
    }
    async function remove(itemId) {
      const response = await request(`${endpoint}/${encodeURIComponent(itemId)}`, { method: "DELETE" });
      if (response?.deleted !== true) throw new Error("常用尺寸删除回执无效");
      custom = custom.filter(item => item.id !== itemId);
      return true;
    }
    async function write(action) {
      if (pendingWrite) throw new Error("正在保存常用尺寸");
      ++revision;
      pendingWrite = action();
      try { return await pendingWrite; }
      finally { pendingWrite = null; }
    }
    return {
      load, snapshot, apply,
      add: name => write(() => add(name)),
      rename: (id, name) => write(() => rename(id, name)),
      remove: id => write(() => remove(id)),
    };
  }

  function initializeCommonDimensions({ document = globalThis.document, request = globalThis.request,
    currentProfile = globalThis.currentProfile, notify = globalThis.toast } = {}) {
    if (!document) return null;
    const win = document.defaultView;
    const get = id => document.getElementById("commonDimensions" + id);
    const button = get("Toggle"), popover = get("Popover"), list = get("List"), status = get("Status");
    const nameInput = get("Name"), addButton = get("Add"), closeButton = get("Close");
    const widthInput = document.getElementById("width"), heightInput = document.getElementById("height");
    if (![button, popover, list, status, nameInput, addButton, closeButton, widthInput, heightInput].every(Boolean)) return null;

    const controller = createCommonDimensionsController({ request, widthInput, heightInput, currentProfile,
      warnInvalid(item) {
        message(`${item.width} × ${item.height} · MOSS 宽高须为 16 的倍数`);
        focusRow(item.id);
      } });
    let opened = false, session = 0, busy = false, editing = null;
    const clamp = (value, min, max) => Math.max(min, Math.min(max, value));

    function position() {
      if (!opened) return;
      // Use the fixed control box so the button's press animation cannot shift the panel.
      const rect = button.parentElement.getBoundingClientRect();
      const gap = 8, viewport = win.visualViewport;
      const x = viewport?.offsetLeft ?? 0, y = viewport?.offsetTop ?? 0;
      const right = x + (viewport?.width ?? win.innerWidth), bottom = y + (viewport?.height ?? win.innerHeight);
      popover.style.setProperty("--dimensions-height", `${bottom - y - 2 * gap}px`);
      const w = popover.offsetWidth, h = popover.offsetHeight;
      const beside = right - rect.right >= w + 2 * gap ? rect.right + gap
        : rect.left - x >= w + 2 * gap ? rect.left - gap - w : null;
      const left = clamp(beside ?? rect.right - w, x + gap, right - w - gap);
      const below = bottom - rect.bottom >= h + 2 * gap || bottom - rect.bottom > rect.top - y;
      const top = clamp(beside !== null ? rect.top : below ? rect.bottom + gap : rect.top - h - gap,
        y + gap, bottom - h - gap);
      popover.style.left = `${left}px`;
      popover.style.top = `${top}px`;
      popover.style.transformOrigin = `${clamp(rect.left + rect.width / 2 - left, 0, w)}px ${clamp(rect.top + rect.height / 2 - top, 0, h)}px`;
    }
    function message(text) {
      status.textContent = text;
      position();
    }
    function presence(visible, immediate) {
      const onComplete = () => {
        if (!opened && popover.hidePopover && popover.matches(":popover-open")) popover.hidePopover();
      };
      if (win.StudioMotion) {
        win.StudioMotion.presence(popover, visible, {
          from: { opacity: 0, scale: .97 }, response: visible ? .15 : .12, damping: 1, immediate, onComplete,
        });
      } else {
        popover.hidden = !visible;
        onComplete();
      }
    }
    function close({ restoreFocus = true, immediate = false } = {}) {
      if (!opened) return;
      opened = false;
      ++session;
      button.setAttribute("aria-expanded", "false");
      presence(false, immediate);
      if (restoreFocus) button.focus({ preventScroll: true });
    }
    function updateAddButton() {
      addButton.disabled = busy || !nameInput.value.trim();
      addButton.title = `添加当前尺寸 ${widthInput.value} × ${heightInput.value}`;
    }
    function setBusy(value) {
      busy = value;
      list.setAttribute("aria-busy", String(value));
      const renameInput = list.querySelector("input");
      if (renameInput) renameInput.readOnly = value;
      nameInput.readOnly = value;
      updateAddButton();
    }
    async function save(action, focusId, adding = false) {
      if (busy || !opened) return;
      const current = session;
      setBusy(true);
      try {
        const result = await action();
        if (adding) nameInput.value = "";
        if (current !== session) return;
        render();
        focusRow(adding ? result.id : focusId);
      } catch (error) {
        if (current === session) message(error.message);
        else notify?.(error.message);
      } finally {
        if (current === session) setBusy(false);
      }
    }
    function addCurrent() {
      const name = nameInput.value.trim();
      if (name) void save(() => controller.add(name), null, true);
    }
    function focusRow(id) {
      const row = [...list.children].find(node => node.dataset.id === id);
      (row?.querySelector(".common-dimensions-apply") ?? nameInput).focus({ preventScroll: true });
      row?.scrollIntoView({ block: "nearest" });
    }
    function actionButton(label, title, action, path) {
      const node = document.createElement("button");
      node.type = "button";
      node.className = "common-dimensions-action";
      node.title = title;
      node.setAttribute("aria-label", title);
      if (path) {
        const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        svg.setAttribute("viewBox", "0 0 24 24");
        svg.setAttribute("aria-hidden", "true");
        const line = document.createElementNS(svg.namespaceURI, "path");
        line.setAttribute("d", path);
        svg.append(line);
        node.append(svg);
      } else node.textContent = label;
      node.addEventListener("click", () => { if (!busy) action(); });
      return node;
    }
    function cancelEdit() {
      if (busy || !editing) return;
      const id = editing;
      render();
      focusRow(id);
    }
    function editRow(item, remove) {
      if (editing) render();
      editing = item.id;
      const target = [...list.children].find(node => node.dataset.id === item.id);
      const cancel = actionButton("取消", "取消", cancelEdit);
      if (remove) {
        const text = document.createElement("span");
        text.textContent = `删除“${item.name}”？`;
        text.title = text.textContent;
        const rows = [...list.querySelectorAll("[data-id]")];
        const index = rows.indexOf(target);
        const next = rows[index + 1] ?? rows[index - 1];
        const confirm = actionButton("删除", `确认删除 ${item.name}`,
          () => void save(() => controller.remove(item.id), next?.dataset.id));
        confirm.classList.add("is-danger");
        target.replaceChildren(text, cancel, confirm);
        cancel.focus({ preventScroll: true });
      } else {
        const input = document.createElement("input");
        input.value = item.name;
        input.setAttribute("aria-label", "新尺寸名称");
        input.maxLength = 64;
        const rename = () => {
          const name = input.value.trim();
          if (!name) { input.focus(); return; }
          if (name === item.name) { cancelEdit(); return; }
          void save(() => controller.rename(item.id, name), item.id);
        };
        input.addEventListener("keydown", event => {
          if (event.key !== "Enter" || event.isComposing || event.keyCode === 229) return;
          event.preventDefault();
          rename();
        });
        target.replaceChildren(input, cancel, actionButton("保存", "保存名称", rename));
        input.select();
      }
      message("");
    }
    function makeRow(item, editable) {
      const row = document.createElement("div");
      row.className = "common-dimensions-row";
      row.dataset.id = item.id;
      const apply = document.createElement("button");
      apply.type = "button";
      apply.className = "common-dimensions-apply";
      const name = document.createElement("strong"), dimensions = document.createElement("span");
      name.textContent = dimensionLabel(item);
      dimensions.textContent = `${item.width} × ${item.height}`;
      apply.title = `应用 ${name.textContent} · ${dimensions.textContent}`;
      apply.setAttribute("aria-label", apply.title);
      if (item.width === Number(widthInput.value) && item.height === Number(heightInput.value))
        apply.setAttribute("aria-current", "true");
      apply.append(name, dimensions);
      apply.addEventListener("click", event => {
        if (!busy && controller.apply(item.id)) close({ immediate: event.detail === 0 });
      });
      row.append(apply);
      if (editable) {
        row.append(
          actionButton("", `重命名 ${item.name}`, () => editRow(item, false),
            "m15 5 4 4M4 20l4-1L20 7a2.83 2.83 0 0 0-4-4L4 15l-1 5z"),
          actionButton("", `删除 ${item.name}`, () => editRow(item, true),
            "M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7M14 10v7"));
      }
      return row;
    }
    function render() {
      editing = null;
      const { builtins, custom } = controller.snapshot();
      list.replaceChildren(...builtins.map(item => makeRow(item, false)));
      if (custom.length) {
        const heading = document.createElement("h3");
        heading.textContent = "自定义";
        list.append(heading, ...custom.map(item => makeRow(item, true)));
      }
      message("");
    }
    async function refresh() {
      const current = ++session;
      editing = null;
      setBusy(true);
      list.textContent = "正在读取…";
      list.dataset.loading = "true";
      message("");
      try {
        await controller.load();
        if (current !== session) return;
        delete list.dataset.loading;
        render();
      } catch (error) {
        if (current !== session) return;
        delete list.dataset.loading;
        list.replaceChildren(actionButton("重试", "重新读取常用尺寸", refresh));
        message(error.message);
      } finally {
        if (current === session) setBusy(false);
      }
    }
    button.addEventListener("click", event => {
      const immediate = event.detail === 0;
      if (opened) { close({ immediate }); return; }
      opened = true;
      popover.hidden = false;
      if (popover.showPopover && !popover.matches(":popover-open")) popover.showPopover();
      button.setAttribute("aria-expanded", "true");
      void refresh();
      presence(true, immediate);
      closeButton.focus({ preventScroll: true });
    });
    closeButton.addEventListener("click", event => close({ immediate: event.detail === 0 }));
    document.addEventListener("keydown", event => {
      if (!opened || event.key !== "Escape" || event.isComposing || event.keyCode === 229) return;
      event.preventDefault();
      event.stopPropagation();
      if (editing && !busy) cancelEdit();
      else close({ immediate: true });
    }, true);
    function outside(event) {
      if (opened && !popover.contains(event.target) && !button.contains(event.target))
        close({ restoreFocus: false, immediate: event.type === "focusin" });
    }
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("focusin", outside);
    win.addEventListener("resize", position);
    win.visualViewport?.addEventListener("resize", position);
    document.addEventListener("scroll", event => {
      if (opened && event.target !== list) position();
    }, true);
    nameInput.addEventListener("input", updateAddButton);
    addButton.addEventListener("click", addCurrent);
    nameInput.addEventListener("keydown", event => {
      if (event.key !== "Enter" || event.isComposing || event.keyCode === 229) return;
      event.preventDefault();
      addCurrent();
    });
    return controller;
  }

  return { createCommonDimensionsController, initializeCommonDimensions, dimensionLabel };
});
