/** @typedef {{id:string, entry_revision:string, title:string}} Target */
/** @typedef {{filename:string, title?:string, status:string, reason?:string, replaces?:boolean}} Match */
/** @typedef {{token:string, rows:Match[], missing:string[], matches:number}} Plan */

/**
 * File objects and an unapplied decision live only in this dialog. The same
 * bytes go back on confirmation, so the server can repeat every check.
 * @param {string} section
 * @param {Target|null} item
 * @param {(count:number) => void} committed
 */
export function openCoverDialog(section, item, committed) {
  const dialog = /** @type {HTMLDialogElement} */ (document.getElementById("entryCoverDialog"));
  if (dialog.open) return;
  const input = /** @type {HTMLInputElement} */ (dialog.querySelector("input"));
  const apply = /** @type {HTMLButtonElement} */ (dialog.querySelector("[data-apply]"));
  const retry = /** @type {HTMLButtonElement} */ (dialog.querySelector("[data-retry]"));
  const cancel = /** @type {HTMLButtonElement} */ (dialog.querySelector("[data-close]"));
  const status = /** @type {HTMLElement} */ (dialog.querySelector("[role=status]"));
  const results = /** @type {HTMLElement} */ (dialog.querySelector("ol"));
  const missing = /** @type {HTMLDetailsElement} */ (dialog.querySelector("details"));
  const title = /** @type {HTMLElement} */ (dialog.querySelector("h2"));
  const help = /** @type {HTMLElement} */ (dialog.querySelector("p"));
  const target = item ? {id:item.id, entry_revision:item.entry_revision} : undefined;
  const name = ({character:"人物", clothing:"服装", pose:"姿势", background:"背景", expression:"表情", motif:"母题"})[section];
  if (!name) throw new Error("当前分类不支持配图");
  title.textContent = item ? "更换封面 · " + item.title : name + "批量配图";
  help.textContent = (item ? "请核对所选图片和目标词条。" :
    "仅匹配当前分类。去掉扩展名后，文件名须与完整名称或别名一致。重名和多图命中会跳过。每批最多 128 张。") +
    "支持 PNG、JPEG 和 WebP，合计不超过 20 MiB。确认后替换匹配项的个人封面，原文件不变。";
  input.value = "";
  input.multiple = !item;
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
    apply.textContent = "确认替换";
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
      apply.textContent = "确认替换 " + plan.matches + " 项";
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
    form.append("review", JSON.stringify({ target, token: submit ? token : undefined }));
    for (const file of files) form.append("image", file);
    saving = submit;
    retry.hidden = true;
    apply.disabled = true;
    input.disabled = cancel.disabled = saving;
    status.textContent = submit ? "正在核对并保存…" : "正在核对图片和词条…";
    try {
      const response = await fetch("/api/entry-covers/" + section + (submit ? "/apply" : "/preview"),
        {method:"POST", body:form, signal:current.signal});
      const result = await response.json();
      if (current.signal.aborted) return;
      if (!response.ok) throw new Error(result.error || "请刷新后重新核对");
      if (!submit) return show(result);
      if (!Number.isInteger(result.updated) || !result.updated) throw new Error("未能核实保存结果，请刷新列表");
      dialog.close();
      committed(result.updated);
    } catch (error) {
      if (current.signal.aborted) return;
      reset();
      retry.hidden = false;
      status.textContent = (error instanceof Error ? error.message : "请求失败") +
        (submit ? "。请核对最新封面后再操作。" : "");
    } finally {
      if (!current.signal.aborted) saving = input.disabled = cancel.disabled = false;
    }
  }
  reset();
  input.disabled = cancel.disabled = false;
  input.onchange = () => {
    files = Array.from(input.files || []);
    void send(false);
  };
  retry.onclick = () => void send(false);
  apply.onclick = () => void send(true);
  cancel.onclick = () => dialog.close();
  dialog.oncancel = event => { if (saving) event.preventDefault(); };
  dialog.onclose = () => {
    controller?.abort();
    reset();
    files = [];
    input.value = "";
    input.onchange = cancel.onclick = retry.onclick = apply.onclick = null;
    dialog.oncancel = dialog.onclose = null;
  };
  dialog.showModal();
}
