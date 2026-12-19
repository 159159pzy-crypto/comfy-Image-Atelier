const ArtworkExports = (() => {
  const endpoint = "/api/exports", pollInterval = 800;
  const activeStates = new Set(["queued", "running", "cancelling"]);
  const singleAttempts = new Map();
  const el = id => document.getElementById(id);
  let detailId = null, unavailable = "", initialized = false, batchSubmitting = false;

  function setMessage(node, message) {
    if (node.textContent !== message) node.textContent = message;
    node.hidden = !message;
  }

  function start(kind, records, mode) {
    return request(endpoint, { method: "POST", body: JSON.stringify({ kind, ...artworkLinks.selection(records), mode }) });
  }

  // Each accepted submission owns one serial poll and one native download in this page.
  async function waitForResult(task) {
    if (!task.id) throw new Error("无法确认导出任务，请重新导出。");
    const statusUrl = `${endpoint}/${encodeURIComponent(task.id)}`;
    let delay = pollInterval, offlineSince = null;
    while (activeStates.has(task.status)) {
      await new Promise(resolve => setTimeout(resolve, delay));
      let next;
      try {
        next = await request(statusUrl, { cache: "no-store", signal: globalThis.AbortSignal?.timeout?.(15000) });
      } catch (error) {
        if (error.status === 404) throw new Error("导出任务已不存在，请重新导出。");
        if (error.status === 410) throw new Error("导出文件已过期，请重新导出。");
        if (error.status && error.status < 500 && ![408, 429].includes(error.status)) throw error;
        offlineSince ??= Date.now();
        if (Date.now() - offlineSince >= 30 * 60 * 1000) throw new Error("长时间无法连接导出服务，请重新导出。");
        delay = Math.min(delay * 2, 8000);
        continue;
      }
      if (next.id !== task.id) throw new Error("无法确认导出任务，请重新导出。");
      task = next;
      delay = pollInterval;
      offlineSince = null;
    }
    return task;
  }

  function download(url) {
    const link = document.createElement("a");
    link.href = url;
    link.download = "";
    link.hidden = true;
    document.body.append(link);
    try { link.click(); } finally { link.remove(); }
  }

  async function deliver(task) {
    const result = await waitForResult(task);
    if (result.status === "ready" && result.download_url) {
      download(result.download_url);
      if (result.failed) {
        const reason = result.failures?.[0]?.reason;
        toast(`已导出 ${result.succeeded} 张，${result.failed} 张失败${reason ? "：" + reason : ""}。详见 ZIP 内的失败清单。`);
      }
      return;
    }
    if (result.status === "expired") throw new Error("导出文件已过期，请重新导出。");
    if (result.status === "cancelled") throw new Error("导出已取消。");
    const reason = result.failures?.[0]?.reason || "没有可供下载的文件。";
    throw new Error(result.kind === "batch" && result.failed ? `${result.failed} 张失败：${reason}` : reason);
  }

  function renderDetailStatus() {
    const attempt = singleAttempts.get(detailId);
    const busy = Boolean(attempt?.busy);
    const status = el("detailExportStatus");
    status.classList.toggle("is-error", Boolean(attempt?.error));
    setMessage(status, attempt?.error ? `下载失败：${attempt.error}` : "");
    el("detailDownload").setAttribute("aria-busy", String(busy));
    const disabled = busy || Boolean(unavailable);
    el("detailDownload").setAttribute("aria-disabled", String(disabled));
    el("detailDownload").disabled = Boolean(unavailable);
    el("detailDownload").title = unavailable || "下载";
    el("detailDownloadOriginal").disabled = disabled;
    el("detailDownloadClean").disabled = disabled;
  }

  function setMenu(open, focus = false) {
    if (open && (unavailable || singleAttempts.get(detailId)?.busy)) return;
    el("detailDownloadMenu").hidden = !open;
    el("detailDownload").setAttribute("aria-expanded", String(open));
    if (focus) (open ? el("detailDownloadOriginal") : el("detailDownload")).focus({ preventScroll: true });
  }

  function showRecord(record) {
    const id = record.artwork_ref;
    if (detailId !== id) setMenu(false);
    detailId = id;
    unavailable = artworkLinks.unavailable(record);
    renderDetailStatus();
  }

  async function single(mode) {
    const id = selectedRecord?.artwork_ref;
    if (!id || id !== detailId || unavailable || singleAttempts.get(id)?.busy) return;
    const record = selectedRecord;
    singleAttempts.set(id, { busy: true });
    setMenu(false, true);
    renderDetailStatus();
    try {
      await deliver(await start("single", [record], mode));
      singleAttempts.delete(id);
    } catch (error) {
      singleAttempts.set(id, { error: error.message });
      if (detailId !== id || !el("detailDialog").open) toast(`作品 #${record.id} 下载失败：${error.message}`);
    } finally {
      if (detailId === id) renderDetailStatus();
    }
  }

  function openBatch() {
    const count = artworkFavoritesState.selected.size;
    if (!count || batchSubmitting) return;
    el("exportBatchForm").reset();
    el("exportBatchConfirm").disabled = count > 500;
    el("exportBatchSummary").textContent = `已选 ${count} 张作品`;
    setMessage(el("exportBatchError"), count > 500 ? "每批最多导出 500 张，请减少选择。" : "");
    motionDialog(el("exportBatchDialog"), true);
  }

  async function batch(event) {
    event.preventDefault();
    if (batchSubmitting) return;
    const records = [...artworkFavoritesState.selected.values()];
    if (!records.length || records.length > 500) {
      setMessage(el("exportBatchError"), records.length ? "每批最多导出 500 张，请减少选择。" : "请先选择作品。");
      return;
    }
    const mode = el("exportBatchForm").elements.exportMode.value;
    batchSubmitting = true;
    el("exportBatchConfirm").disabled = true;
    setMessage(el("exportBatchError"), "");
    try {
      const task = await start("batch", records, mode);
      motionDialog(el("exportBatchDialog"), false);
      void deliver(task).catch(error => toast(`导出失败：${error.message}`));
    } catch (error) {
      setMessage(el("exportBatchError"), error.message);
    } finally {
      batchSubmitting = false;
      el("exportBatchConfirm").disabled = false;
    }
  }

  function initialize() {
    if (initialized) return;
    initialized = true;
    el("exportBatchForm").addEventListener("submit", batch);
    const closeBatch = () => { if (!batchSubmitting) motionDialog(el("exportBatchDialog"), false); };
    el("exportBatchClose").addEventListener("click", closeBatch);
    el("exportBatchCancel").addEventListener("click", closeBatch);
    el("exportBatchDialog").addEventListener("cancel", event => { event.preventDefault(); closeBatch(); });
    el("detailDownload").addEventListener("click", () => setMenu(el("detailDownloadMenu").hidden));
    el("detailDownload").addEventListener("keydown", event => {
      if (event.key === "ArrowDown") { event.preventDefault(); setMenu(true, true); }
    });
    el("detailDownloadOriginal").addEventListener("click", () => { void single("original"); });
    el("detailDownloadClean").addEventListener("click", () => { void single("clean"); });
    el("detailDialog").addEventListener("close", () => {
      if (!el("detailDialog").open) { setMenu(false); detailId = null; }
    });
    document.addEventListener("pointerdown", event => {
      if (!el("detailDownloadMenu").hidden && !event.target.closest("#detailDownloadControl")) setMenu(false);
    });
    document.addEventListener("keydown", event => {
      if (event.key !== "Escape" || el("detailDownloadMenu").hidden || !el("detailDialog").open) return;
      setMenu(false, true);
      event.preventDefault();
      event.stopPropagation();
    }, true);
  }

  return { initialize, openBatch, showRecord };
})();
