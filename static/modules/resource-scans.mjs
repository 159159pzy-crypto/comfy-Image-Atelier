/**
 * @typedef {"models" | "loras"} Kind
 * @typedef {{environment_id:string, instance_id:string, online?:boolean, switch_id?:string|null, switch_epoch?:number}} Connection
 * @typedef {{kind:string, name:string, environment_id:string, fingerprint?:string}} Item
 * @typedef {{environment_id:string, instance_id?:string, switch_epoch?:number, model_profile:string,
 *   manager_available?:boolean, manager_url?:string, read_sequence:number,
 *   resource_catalog?:Item[], classification_items?:Item[], items?:Item[]}} Inventory
 * @typedef {Connection & {status?:string, kind?:Kind, inventory?:Inventory}} Reply
 * @typedef {{running:boolean, revision:number, sequence:number, error:string, items?:Item[],
 *   readAt?:number, scannedAt?:number, url?:string}} Result
 * @typedef {{value:string}} Draft
 */

/**
 * The two local requests finish independently. Ordinary reads never start a
 * scan, and results belong to one live workbench connection.
 * @param {{request:(path:string, options?:RequestInit)=>Promise<Reply>,
 *   apply:(kind:Kind, inventory:Inventory)=>unknown, notify:()=>void}} host
 */
export function createResourceScans({ request, apply, notify }) {
  const kinds = /** @type {const} */ (["models", "loras"]);
  /** @type {Map<string, Draft>} */
  const drafts = new Map();
  /** @type {Connection | null} */
  let connection = null;
  /** @type {Connection | null} */
  let last = null;
  /** @type {{owner:Connection} | null} */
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
  /** @param {Kind} kind @param {string} profile @param {{owner:Connection}} attempt */
  async function run(kind, profile, attempt) {
    const row = result(kind), revision = row.revision;
    row.running = true;
    notify();
    try {
      const receipt = await request("/api/resources/scan", { method: "POST", body: JSON.stringify({
        kind, model_profile: profile, environment_id: attempt.owner.environment_id, instance_id: attempt.owner.instance_id,
        switch_epoch: attempt.owner.switch_epoch ?? 0,
      }) });
      if (active !== attempt) return;
      if (receipt?.status !== "success" || receipt.kind !== kind || !matches(receipt) ||
          receipt.instance_id !== attempt.owner.instance_id || !receipt.inventory || !matches(receipt.inventory) ||
          !Number.isSafeInteger(receipt.inventory.read_sequence) || receipt.inventory.read_sequence <= 0 ||
          receipt.inventory.model_profile !== profile || receipt.inventory.manager_available === false ||
          !Array.isArray(kind === "models" ? receipt.inventory.resource_catalog : receipt.inventory.classification_items)) {
        throw new Error("未收到当前环境的完整扫描结果");
      }
      // A previously completed HTTP reply can outlive a process restart.
      const live = await request("/api/status");
      if (active !== attempt) return;
      if (!live.online || !matches(live) || live.instance_id !== attempt.owner.instance_id) {
        throw new Error("生成环境已变化，已忽略原扫描结果");
      }
      if (row.revision !== revision || row.sequence > receipt.inventory.read_sequence) {
        throw new Error("扫描期间资源或设置已更新，已忽略旧结果，请重新扫描");
      }
      observe(kind, receipt.inventory, true);
      await apply(kind, receipt.inventory);
    } catch (error) {
      if (active === attempt) row.error = error instanceof Error && error.message || "本地扫描失败";
    } finally {
      if (active === attempt) { row.running = false; notify(); }
    }
  }
  /** @param {string} profile */
  async function scan(profile) {
    if (active || !connection) return;
    const attempt = active = {owner: connection};
    try {
      await Promise.all(kinds.map(kind => run(kind, profile, attempt)));
    } finally {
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
