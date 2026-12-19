/** @typedef {{filename:string, title?:string, status:string, reason?:string, replaces?:boolean}} Match */
/** @typedef {{token:string, rows:Match[], missing:string[], matches:number}} Plan */

/**
 * File objects and an unapplied decision live only in this dialog. The same
 * bytes go back on confirmation, so the server can repeat every check.
 * @param {HTMLDialogElement} dialog
 * @param {string} section
 * @param {(count:number) => void} committed
 */
export function mountCoverImport(dialog, section, committed) {
  if (dialog.querySelector(".cover-import")) return;
  const template = /** @type {HTMLTemplateElement} */ (document.getElementById("coverImport"));
  const fragment = /** @type {DocumentFragment} */ (template.content.cloneNode(true));
  const panel = /** @type {HTMLElement} */ (fragment.querySelector(".cover-import"));
  const input = /** @type {HTMLInputElement} */ (panel.querySelector("input"));
  const apply = /** @type {HTMLButtonElement} */ (fragment.querySelector("[data-apply]"));
  const retry = /** @type {HTMLButtonElement} */ (panel.querySelector("[data-retry]"));
  const status = /** @type {HTMLElement} */ (panel.querySelector("[role=status]"));
  const results = /** @type {HTMLElement} */ (panel.querySelector("ol"));
  const missing = /** @type {HTMLDetailsElement} */ (panel.querySelector("details"));
  const help = /** @type {HTMLElement} */ (panel.querySelector("p"));
  const entries = /** @type {HTMLElement} */ (dialog.querySelector(".import-fields"));
  const itemsTab = /** @type {HTMLButtonElement} */ (dialog.querySelector("[data-items]"));
  const coversTab = /** @type {HTMLButtonElement} */ (dialog.querySelector("[data-covers]"));
  const actions = dialog.querySelectorAll("#commitImport, #kreaMotifValidate, #kreaMotifCommit");
  const close = dialog.querySelectorAll("#closeImport, #cancelImport, [data-motif-close]");
  entries.after(panel);
  dialog.querySelector(".dialog-actions, .motif-form-footer")?.append(apply);
  help.textContent = (section === "motif" ? "仅匹配已保存的自建母题。" : "仅匹配当前词池中已保存的自定义项。") +
    "文件名去掉扩展名后须与名称一致，重名或多图命中会跳过。每批最多 128 张 PNG、JPEG 或 WebP，合计不超过 20 MiB。";

  /** @param {boolean} covers */
  function select(covers) {
    itemsTab.setAttribute("aria-pressed", String(!covers));
    coversTab.setAttribute("aria-pressed", String(covers));
    panel.hidden = apply.hidden = !covers;
    entries.hidden = covers;
    actions.forEach(action => action.toggleAttribute("hidden", covers));
  }
  itemsTab.onclick = () => select(false);
  coversTab.onclick = () => select(true);

  /** @param {boolean} busy */
  function lock(busy) {
    input.disabled = itemsTab.disabled = coversTab.disabled = busy;
    close.forEach(button => button.toggleAttribute("disabled", busy));
  }
  /** @type {File[]} */
  let files = [];
  let token = "";
  let saving = false;
  /** @type {AbortController|undefined} */
  let controller;
  /** @type {string[]} */
  const urls = [];
  function reset() {
    token = "";
    apply.textContent = "确认配图";
    apply.disabled = true;
    retry.hidden = true;
    results.replaceChildren();
    missing.replaceChildren();
    missing.open = false;
    missing.hidden = true;
    status.textContent = "";
    for (const url of urls.splice(0)) URL.revokeObjectURL(url);
  }

  /** @param {Plan} plan */
  function show(plan) {
    if (!Array.isArray(plan.rows) || plan.rows.length !== files.length || !Array.isArray(plan.missing)
        || typeof plan.token !== "string" || !Number.isInteger(plan.matches)) throw new Error("配对结果不完整，请重新核对");
    for (const [index, row] of plan.rows.entries()) {
      const line = document.createElement("li");
      const text = document.createElement("span");
      if (row.status === "matched") {
        const img = document.createElement("img");
        const url = URL.createObjectURL(files[index]);
        urls.push(url);
        img.alt = "";
        img.loading = "lazy";
        img.src = url;
        line.append(img);
        text.textContent = row.filename + " → " + row.title + (row.replaces ? "（替换个人封面）" : "（设置封面）");
      } else {
        text.textContent = row.filename + " · 跳过 · " + row.reason;
      }
      line.append(text);
      results.append(line);
    }
    if (plan.missing.length) {
      missing.hidden = false;
      const summary = document.createElement("summary");
      summary.textContent = plan.missing.length + " 个词条没有对应图片";
      const names = document.createElement("p");
      names.textContent = plan.missing.join("、");
      missing.append(summary, names);
    }
    status.textContent = "匹配 " + plan.matches + " 项，跳过 " + (plan.rows.length - plan.matches) + " 张。尚未保存。";
    if (plan.matches) {
      token = plan.token;
      apply.textContent = "确认配图 " + plan.matches + " 项";
      apply.disabled = false;
    }
  }

  /** @param {boolean} submit */
  async function send(submit) {
    if (saving || (submit && !token)) return;
    controller?.abort();
    const current = controller = new AbortController();
    if (!submit) reset();
    if (!files.length) return;
    if (files.length > 128 || files.reduce((n, f) => n + f.size, 0) > 20 * 1024 * 1024) {
      status.textContent = "每批最多 128 张，合计不超过 20 MiB，请分批选择。";
      return;
    }
    const form = new FormData();
    form.append("review", JSON.stringify({token: submit ? token : undefined}));
    for (const file of files) form.append("image", file);
    saving = submit;
    retry.hidden = true;
    apply.disabled = true;
    lock(saving);
    status.textContent = submit ? "正在核对并保存…" : "正在核对图片和词条…";
    try {
      const response = await fetch("/api/entry-covers/" + section + (submit ? "/apply" : "/preview"),
        {method:"POST", body:form, signal:current.signal});
      const result = await response.json();
      if (current.signal.aborted) return;
      if (!response.ok) throw new Error(result.error || "请刷新后重新核对");
      if (!submit) return show(result);
      if (!Number.isInteger(result.updated) || !result.updated) throw new Error("未能核实保存结果，请刷新列表");
      committed(result.updated);
    } catch (error) {
      if (current.signal.aborted) return;
      reset();
      retry.hidden = false;
      status.textContent = (error instanceof Error ? error.message : "请求失败") +
        (submit ? "。请核对最新封面后再操作。" : "");
    } finally {
      if (!current.signal.aborted) {
        saving = false;
        lock(false);
      }
    }
  }
  reset();
  input.onchange = () => {
    files = Array.from(input.files || []);
    void send(false);
  };
  retry.onclick = () => void send(false);
  apply.onclick = () => void send(true);
  const events = new AbortController();
  dialog.addEventListener("cancel", event => { if (saving) event.preventDefault(); },
    {signal:events.signal, capture:true});
  dialog.addEventListener("submit", event => {
    if (!panel.hidden) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, {signal:events.signal, capture:true});
  dialog.addEventListener("close", () => {
    events.abort();
    controller?.abort();
    reset();
    lock(false);
    select(false);
    itemsTab.onclick = coversTab.onclick = null;
    panel.remove();
    apply.remove();
  }, {once:true});
}
