/**
 * @typedef {"models" | "loras"} Kind
 * @typedef {{environment_id:string, instance_id:string, online?:boolean, switch_id?:string|null, switch_epoch?:number}} Connection
 * @typedef {{kind:string, name:string, environment_id:string, fingerprint?:string}} Item
 * @typedef {{environment_id:string, instance_id?:string, switch_epoch?:number, model_profile:string,
 *   manager_available?:boolean, manager_url?:string, read_sequence:number, manager_warning?:string, classification_error?:string,
 *   resource_catalog?:Item[], classification_items?:Item[], items?:Item[]}} Inventory
 * @typedef {Connection & {status?:string, kind?:Kind, inventory?:Inventory}} Reply
 * @typedef {{running:boolean, revision:number, sequence:number, error:string, items?:Item[],
 *   readAt?:number, scannedAt?:number, url?:string}} Result
 * @typedef {{value:string}} Draft
 * @typedef {{owner:Connection, signal:AbortSignal, invalidate:()=>void, refresh:(kind:Kind)=>Promise<void>}} ScanSession
 */

/** The workbench middleware can reject a stale session before a route sets its own error code.
 * @param {unknown} error */
export function environmentChanged(error) {
  if (!error || typeof error !== "object") return false;
  const code = "code" in error && error.code;
  return code === "scan_environment_changed" || (!code && "status" in error && error.status === 409);
}

/**
 * The two local requests finish independently. Ordinary reads never start a
 * scan, and results belong to one live workbench connection.
 * @param {{request:(path:string, options?:RequestInit)=>Promise<Reply>,
 *   apply:(kind:Kind, inventory:Inventory)=>unknown, notify:()=>void, page?:EventTarget}} host
 */
export function createResourceScans({ request, apply, notify, page = globalThis.window }) {
  const kinds = /** @type {const} */ (["models", "loras"]);
  /** @type {Map<string, Draft>} */
  const drafts = new Map();
  /** @type {Connection | null} */
  let connection = null;
  /** @type {Connection | null} */
  let last = null;
  /** @type {{owner:Connection, controller:AbortController} | null} */
  let active = null;
  /** @type {Partial<Record<Kind, Result>>} */
  let results = {};
  /** @param {string} kind @returns {Result} */
  function result(kind) {
    return results[kind === "loras" ? "loras" : "models"] ||= { revision: 0, sequence: 0, error: "", running: false };
  }
  /** @param {Item} item */
  const key = item => JSON.stringify([item.environment_id, item.kind, item.name.replaceAll("\\", "/"), item.fingerprint || ""]);

  /** @param {Connection | null} status */
  function connect(status) {
    const next = status?.online && status.environment_id && status.instance_id && !status.switch_id ? status : null;
    const changed = status?.instance_id && last && (last.instance_id !== status.instance_id ||
      (last.switch_epoch ?? 0) !== (status.switch_epoch ?? 0) || status.switch_id);
    if (changed) { last = null; results = {}; }
    if (!changed && connection?.environment_id === next?.environment_id && connection?.instance_id === next?.instance_id) return false;
    connection = next;
    active?.controller.abort();
    active = null;
    if (next) {
      if (last?.environment_id !== next.environment_id || last?.instance_id !== next.instance_id) results = {};
      last = next;
    } else {
      for (const row of Object.values(results)) {
        if (row.running) Object.assign(row, { running: false, error: "连接中断，无法确认扫描状态" });
      }
    }
    notify();
    return true;
  }
  /** @param {{environment_id:string, instance_id?:string, switch_id?:string|null, switch_epoch?:number}} payload */
  function matches(payload) {
    return Boolean(connection && payload?.environment_id === connection.environment_id && !payload.switch_id &&
      (payload.switch_epoch ?? 0) === (connection.switch_epoch ?? 0) &&
      (!payload.instance_id || payload.instance_id === connection.instance_id));
  }
  /** @param {Kind} kind @param {Inventory} payload */
  function observe(kind, payload, scanned = false) {
    if (!matches(payload) || payload.manager_available === false) return;
    const items = kind === "models" ? payload.resource_catalog?.filter(item => item.kind === "models")
      : payload.classification_items || payload.items;
    if (!Array.isArray(items)) return;
    const row = result(kind);
    if ((!scanned && row.error && row.items) || row.sequence > payload.read_sequence) return;
    Object.assign(row, { items, url: payload.manager_url, readAt: Date.now(), sequence: payload.read_sequence || 0 });
    if (scanned) Object.assign(row, { error: "", running: false, scannedAt: row.readAt });
    notify();
  }
  /** @param {string} kind */
  function changed(kind, { keepList = false } = {}) {
    const row = result(kind);
    row.revision++;
    if (keepList) return;
    delete row.items;
    delete row.readAt;
  }
  /** @param {Kind} kind @param {string} profile @param {{owner:Connection, controller:AbortController}} attempt */
  async function run(kind, profile, attempt, readOnly = false) {
    const row = result(kind), revision = row.revision;
    const {signal} = attempt.controller;
    row.running = !readOnly;
    notify();
    try {
      const receipt = readOnly ? null : await request("/api/resources/scan", { signal, method: "POST", body: JSON.stringify({
        kind, model_profile: profile, environment_id: attempt.owner.environment_id, instance_id: attempt.owner.instance_id,
        switch_epoch: attempt.owner.switch_epoch ?? 0,
      }) });
      if (active !== attempt || signal.aborted) return;
      if (receipt?.environment_id && !matches(receipt)) attempt.controller.abort();
      if (!readOnly && (receipt?.status !== "success" || receipt.kind !== kind || !matches(receipt) ||
          receipt.instance_id !== attempt.owner.instance_id)) throw new Error("未收到当前环境的完整扫描结果");
      const inventory = readOnly ? /** @type {Inventory} */ (await request(
        `/api/${kind === "models" ? "resources" : "loras"}?model_profile=${encodeURIComponent(profile)}&refresh=1`, {signal}))
        : receipt?.inventory;
      if (active !== attempt || signal.aborted) return;
      if (inventory?.environment_id && !matches(inventory)) attempt.controller.abort();
      if (!inventory || !matches(inventory) || (readOnly && inventory.instance_id !== attempt.owner.instance_id) ||
          !Number.isSafeInteger(inventory.read_sequence) || inventory.read_sequence <= 0 ||
          inventory.model_profile !== profile || inventory.manager_available === false ||
          inventory.manager_warning || inventory.classification_error ||
          !Array.isArray(kind === "models" ? inventory.resource_catalog : inventory.classification_items)) {
        throw new Error(readOnly ? "获取后未能重新读取插件清单" : "未收到当前环境的完整扫描结果");
      }
      // A previously completed HTTP reply can outlive a process restart.
      const live = await request("/api/status", {signal});
      if (active !== attempt || signal.aborted) return;
      if (!live.online || !matches(live) || live.instance_id !== attempt.owner.instance_id) {
        attempt.controller.abort();
        throw new Error("生成环境已变化，已忽略原扫描结果");
      }
      if (row.revision !== revision || row.sequence > inventory.read_sequence) {
        throw new Error("扫描期间资源或设置已更新，已忽略旧结果，请重新扫描");
      }
      observe(kind, inventory, !readOnly);
      await apply(kind, inventory);
    } catch (error) {
      if (environmentChanged(error)) attempt.controller.abort();
      if (active === attempt && !signal.aborted) row.error = error instanceof Error && error.message || "本地扫描失败";
    } finally {
      if (active === attempt) {
        if (signal.aborted) row.error = "生成环境已变化，已忽略原扫描结果";
        row.running = false;
        notify();
      }
    }
  }
  /** @param {string} profile @param {(session:ScanSession)=>Promise<void>} [afterScan] */
  async function scan(profile, afterScan) {
    if (active || !connection) return;
    const attempt = active = {owner: connection, controller: new AbortController()};
    // A reload can reject fetch before pagehide. Stop the session before that
    // rejection can be mistaken for a recoverable failure of one category.
    const invalidate = () => attempt.controller.abort();
    page?.addEventListener("beforeunload", invalidate);
    page?.addEventListener("pagehide", invalidate);
    try {
      await Promise.all(kinds.map(kind => run(kind, profile, attempt)));
      if (afterScan) await afterScan({
        owner: attempt.owner, signal: attempt.controller.signal,
        invalidate,
        refresh: kind => run(kind, profile, attempt, true),
      });
    } finally {
      page?.removeEventListener("beforeunload", invalidate);
      page?.removeEventListener("pagehide", invalidate);
      if (active === attempt) { active = null; notify(); }
    }
  }
  return {
    connect, matches, observe, result, changed, scan,
    get busy() { return Boolean(active); },
    get connected() { return Boolean(connection); },
    /** @param {Item} item @param {string} value */
    edit(item, value) { drafts.set(key(item), { value }); },
    /** @param {Item} item */
    draft(item) { return drafts.get(key(item)); },
    /** @param {Item} item @param {Draft | undefined} previous */
    saved(item, previous) {
      if (drafts.get(key(item)) === previous) drafts.delete(key(item));
      changed(item.kind);
    },
  };
}
