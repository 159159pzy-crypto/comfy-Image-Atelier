/**
 * @typedef {{updated:number, skipped_count:number, failure_count:number}} Counts
 * @typedef {Counts & {total:number, handled:number, current_name?:string}} Progress
 * @typedef {Partial<Counts> & {status:"completed"|"cancelled"|"rate_limited"|"failed"|"skipped",
 *   total?:number, unprocessed?:number, message?:string, refreshFailed?:boolean, failures?:{name:string,error:string}[]}} Result
 * @typedef {{stage:"scan"|"loras"|"models"|"refresh"|"done", progress:Progress|null,
 *   cancelling:boolean, note:string, results:Partial<Record<"loras"|"models", Result>>}} View
 */

/** @param {Partial<Counts>} row */
function counts(row) {
  return `已更新 ${row.updated} 项 · 已跳过 ${row.skipped_count} 项 · 失败 ${row.failure_count} 项`;
}

/** @param {"models"|"loras"} kind @param {Result} row */
function resultSection(kind, row) {
  const section = document.createElement("section");
  section.dataset.kind = kind;
  const heading = document.createElement("div");
  heading.className = "metadata-result-heading";
  const name = document.createElement("strong");
  name.textContent = kind === "loras" ? "LoRA" : "Checkpoint";
  const state = document.createElement("span");
  state.textContent = {
    completed: row.refreshFailed ? "工作台未更新" : row.failure_count ? "部分失败" : "已完成",
    cancelled: "已取消", rate_limited: "触发限流", failed: "获取失败", skipped: "未执行",
  }[row.status];
  if (row.status === "completed" && !row.failure_count && !row.refreshFailed) state.className = "success";
  heading.append(name, state);
  section.append(heading);
  if (row.updated !== undefined) {
    const totals = document.createElement("p");
    totals.textContent = counts(row) + (row.unprocessed !== undefined ? ` · 未执行 ${row.unprocessed} 项` : "");
    section.append(totals);
  }
  if (row.message) {
    const message = document.createElement("p");
    message.textContent = row.message;
    section.append(message);
  }
  if (row.failures?.length) {
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = `查看失败原因（${row.failures.length}）`;
    const list = document.createElement("ul");
    for (const failure of row.failures) {
      const item = document.createElement("li");
      const model = document.createElement("strong");
      model.textContent = failure.name;
      item.append(model, failure.error);
      list.append(item);
    }
    details.append(summary, list);
    section.append(details);
  }
  return section;
}

/** @param {{onCancel:()=>void}} callbacks */
export function createMetadataDialog({onCancel}) {
  /** @param {string} id */
  const get = id => /** @type {HTMLElement} */ (document.getElementById("metadata" + id));
  const dialog = /** @type {HTMLDialogElement} */ (get("Dialog"));
  const motion = /** @type {{StudioMotion?: {dialog:(node:HTMLDialogElement, open:boolean)=>void}}} */ (globalThis).StudioMotion;
  const steps = dialog.querySelectorAll(".metadata-steps li");
  const title = get("Title"), running = get("Running"), results = get("Results"), note = get("Note");
  const progressBar = get("Progress"), fill = /** @type {HTMLElement} */ (progressBar.firstElementChild);
  const handled = get("Handled"), percent = get("Percent"), current = get("Current"), totals = get("Counts");
  const cancel = /** @type {HTMLButtonElement} */ (get("Cancel"));
  const warning = get("Warning"), resume = get("Continue"), confirm = get("ConfirmCancel"), done = get("Done");
  /** @type {View["stage"]} */
  let stage = "done";

  // The app binds backdrop and Esc dismissal to all dialogs at startup.
  // Guard both in capture, before the shared motion handlers run.
  dialog.addEventListener("cancel", event => {
    if (stage !== "done") event.preventDefault();
  }, true);
  dialog.addEventListener("click", event => {
    if (stage !== "done" && event.target === dialog) event.preventDefault();
  }, true);
  done.addEventListener("click", () => {
    if (stage !== "done") return;
    if (motion) motion.dialog(dialog, false);
    else dialog.close();
  });
  function stop() {
    if (cancel.disabled || stage === "refresh" || stage === "done") return;
    warning.hidden = true;
    cancel.hidden = false;
    cancel.disabled = true;
    title.focus({preventScroll: true});
    onCancel();
  }
  cancel.addEventListener("click", () => {
    if (stage === "scan") return stop();
    cancel.hidden = true;
    warning.hidden = false;
    resume.focus();
  });
  resume.addEventListener("click", () => {
    warning.hidden = true;
    cancel.hidden = false;
    cancel.focus();
  });
  confirm.addEventListener("click", () => { if (!warning.hidden) stop(); });

  /** @param {View} view */
  function render(view) {
    const {progress, cancelling} = view;
    const changed = stage !== view.stage;
    stage = view.stage;
    if (changed || cancelling) warning.hidden = true;
    cancel.hidden = !warning.hidden || stage === "refresh" || stage === "done";
    cancel.disabled = cancelling;
    cancel.textContent = cancelling ? "正在停止…" : stage === "scan" ? "停止后续获取" : "取消获取";
    note.hidden = !view.note;
    note.textContent = view.note;
    if (stage === "done") return;
    if (changed) {
      let passed = true;
      for (const step of steps) {
        const key = step.getAttribute("data-stage");
        const row = key === "loras" || key === "models" ? view.results[key] : null;
        if (key === stage) {
          passed = false;
          step.setAttribute("aria-current", "step");
          progressBar.setAttribute("aria-label", step.textContent || "当前阶段进度");
        } else step.removeAttribute("aria-current");
        const issue = row && (row.status !== "completed" || row.failure_count);
        step.setAttribute("data-state", passed ? (issue ? "issue" : "complete") : "");
      }
      if (dialog.open) title.focus({preventScroll: true});
    }
    handled.textContent = progress ? `已处理 ${progress.handled} / ${progress.total}` : {
      scan: "正在扫描本地模型…", loras: "正在获取 LoRA 资料…", models: "正在获取 Checkpoint 资料…", refresh: "正在更新工作台资源…",
    }[stage];
    if (progress && progress.total > 0) {
      const ratio = Math.min(1, Math.max(0, progress.handled / progress.total));
      const value = ratio === 1 ? 100 : Math.min(99, Math.round(ratio * 100));
      percent.textContent = value + "%";
      progressBar.setAttribute("aria-valuenow", String(value));
      fill.style.transform = `scaleX(${ratio})`;
    } else {
      percent.textContent = "";
      progressBar.removeAttribute("aria-valuenow");
      fill.style.removeProperty("transform");
    }
    current.textContent = current.title = progress?.current_name ? "当前模型 " + progress.current_name : "";
    totals.textContent = progress ? counts(progress) : "";
  }

  function open() {
    title.textContent = "正在获取模型资料";
    results.replaceChildren();
    results.hidden = done.hidden = true;
    running.hidden = false;
    render({stage:"scan", progress:null, cancelling:false, note:"", results:{}});
    if (motion) motion.dialog(dialog, true);
    else dialog.showModal();
  }
  /** @param {View} view */
  function finish(view) {
    render({...view, stage:"done"});
    title.textContent = "获取结果";
    running.hidden = true;
    for (const kind of /** @type {const} */ (["loras", "models"])) {
      const row = view.results[kind];
      if (row) results.append(resultSection(kind, row));
    }
    results.hidden = done.hidden = false;
    done.focus({preventScroll: true});
  }
  return {open, render, finish};
}
