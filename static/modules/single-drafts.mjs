/**
 * The editor owns its displayed inputs. Only an explicit adoption moves the
 * displayed base past someone else's edits. A late reply cannot move it back.
 * @typedef {Record<string,unknown>} Fields
 * @typedef {Fields & {settings: Fields}} Entry
 * @typedef {{key:string, version:number, savedAt?:string, source?:string}} Origin
 * @typedef {{draft: Entry, groups:string[], source:string, reason:string,
 *   operation:string, base:number, revision:number, origin?:Origin}} Candidate
 * @typedef {{operation:string, outcome:string, revision:number, sequence:number}} Receipt
 * @typedef {{database_id:string, draft:Entry|null, operation:string, revision:number,
 *   receipt: Receipt|null, candidates:Candidate[]}} Head
 * @typedef {"edit"|"replace"|"import"|"restore"|"dismiss"|"clear"} Action
 * @typedef {{action:Action, database_id:string, window:string, sequence:number, operation:string, base:number,
 *   before?:Entry, draft?:Entry, candidate?:string, origin?:Origin, target?:string}} Command
 * @typedef {(url:string, options:RequestInit) => Promise<Head>} Request
 * @typedef {{profile:string, databaseId?:string|null, request:Request, change:()=>void, storage:()=>Storage}} Dependencies
 */

/** @param {unknown} error */
function reason(error) {
  return error instanceof Error ? error.message : String(error);
}

/** @param {unknown} error */
function status(error) {
  return error && typeof error === "object" && "status" in error ? error.status : undefined;
}

/** Omit browser-only positions and the random editor's nested copies.
 * @param {Entry} input @returns {Entry}
 */
export function singleDraftValue(input) {
  const {profileDrafts, favoriteSource, ...value} = input;
  const result = structuredClone(value);
  for (const key of ["poolText", "manualPromptPreviews"]) {
    const data = result[key];
    if (data && typeof data === "object" && !Object.keys(data).length) delete result[key];
  }
  return result;
}

/** Property order is incidental: SQLite returns canonical JSON.
 * @param {unknown} value
 */
function comparable(value) {
  return JSON.stringify(value, (_, part) => part && typeof part === "object" && !Array.isArray(part)
    ? Object.fromEntries(Object.entries(part).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0)) : part);
}

export {createDraftSession as createSingleDraft};

/** The same receipts, retries and pending-command journal protect both workbenches.
 * @param {Dependencies} dependencies
 */
export function createDraftSession({profile, databaseId, request, change, storage}) {
  const random = profile === "@random";
  const url = random ? "/api/drafts/random" : "/api/drafts/single/" + encodeURIComponent(profile);
  const source = Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, "0")).join("");
  /** @type {Head|null} */
  let head = null;
  /** @type {Entry|null} */
  let displayed = null;
  let base = 0, sequence = 0, problem = "", backupWarning = "";
  let opened = false;
  let refreshVersion = 0;
  /** @type {(() => Promise<Entry|null>)|undefined} */
  let reopen;
  let localConflict = false;
  let rejected = false;
  /** Edits before the first read have no verified database or operation id.
   * @type {{before: Entry, draft: Entry, replace: boolean, target?: string}[]} */
  const waiting = [];
  /** @type {Command[]} */
  const pending = [];
  /** @type {Promise<void>|null} */
  let saving = null;

  /** @param {string} [window] */
  async function read(window = source) {
    const result = await request(url + "?window=" + encodeURIComponent(window), {signal: AbortSignal.timeout(8000)});
    if (!result.database_id || !Number.isSafeInteger(result.revision) || !Array.isArray(result.candidates))
      throw new Error("草稿响应无效");
    // Never learn a replacement database from the first successful retry.
    // An unavailable store has an explicit null identity until the page reopens.
    const expected = head?.database_id ?? databaseId;
    if (expected === null) throw new Error("打开页面时未能确认创作库，请保留当前输入并重新打开。");
    if (expected !== undefined && expected !== result.database_id) throw new Error("创作库已更换，请保留当前输入并重新打开。");
    return result;
  }

  /** @param {Head} result */
  function remember(result) {
    if (head && head.database_id !== result.database_id) throw new Error("保存时创作库已更换。");
    if (!head || result.revision >= head.revision) {
      head = result;
      refreshVersion++;
    }
  }

  /** @param {Action} action @param {Partial<Command>} details @returns {Command} */
  function command(action, details) {
    if (!head) throw new Error("尚未读到草稿，未覆盖本机资料。");
    sequence++;
    return {database_id: head.database_id, window: source, sequence, operation: source + ":" + sequence,
      base, action, ...details};
  }

  /** After a lost response, check the committed cursor before retrying. Do
   * not turn network retries or page exits into new editing operations.
   * @param {Command} item
   */
  async function send(item) {
    const body = JSON.stringify(item);
    try {
      const result = await request(url, {method: "POST", body, signal: AbortSignal.timeout(8000),
        keepalive: new Blob([body]).size < 60000});
      if (result.receipt?.operation !== item.operation) throw new Error("保存回执不匹配。");
      return result;
    } catch (error) {
      if (status(error) === 409) throw error;
      const actual = await read(item.window).catch(() => null);
      if (actual?.receipt?.operation === item.operation) return actual;
      throw error;
    }
  }

  function prefix() {
    return (random ? "atelier:pending:random:v1:" : "atelier:pending:single:v1:") + head?.database_id + ":" + profile + ":";
  }

  function cache() {
    try {
      const db = storage(), key = prefix() + source;
      if (pending.length) db.setItem(key, JSON.stringify(pending));
      else db.removeItem(key);
      backupWarning = "";
    } catch {
      backupWarning = pending.length ? "浏览器未能暂存，保存完成前请勿关闭页面。" : "";
    }
  }

  async function resume() {
    let db, keys;
    try {
      db = storage();
      keys = Object.keys(db).filter(key => key.startsWith(prefix()));
    } catch { return; }
    for (const key of keys) {
      const raw = db.getItem(key);
      if (!raw) continue;
      /** @type {Command[]} */
      const queue = JSON.parse(raw);
      if (!Array.isArray(queue) || !queue.every(item => item?.database_id === head?.database_id
        && key === prefix() + item.window && ["edit", "replace"].includes(item.action)))
        throw new Error("未确认的草稿格式异常，已保留浏览器原内容。");
      const actual = await read(key.slice(prefix().length));
      remember(actual);
      for (const item of queue) {
        if ((actual.receipt?.sequence ?? 0) < item.sequence) remember(await send(item));
      }
      if (db.getItem(key) === raw) db.removeItem(key);
    }
  }

  /** A partially damaged browser envelope stays byte-for-byte intact. Give
   * the valid slot a stable import identity so its receipt can be checked on
   * the next visit, even if we cannot write a migration marker locally.
   * @param {Entry} legacy @param {Origin} origin
   */
  async function importLegacy(legacy, origin) {
    const draft = singleDraftValue(legacy);
    const item = command("import", {draft, origin});
    let previous;
    if (crypto.subtle) {
      const bytes = new TextEncoder().encode(comparable({draft, origin}));
      const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
      item.window = Array.from(digest, value => value.toString(16).padStart(2, "0")).join("");
      item.operation = item.window + ":1";
      item.sequence = 1;
      const result = await read(item.window);
      remember(result);
      if (result.receipt?.operation === item.operation) previous = result;
    }
    const result = previous ?? await send(item);
    remember(result);
    if (result.receipt?.outcome === "imported" && result.receipt.revision === result.revision
        && comparable(result.draft) === comparable(draft)) return result.revision;
  }

  /** @param {Entry|undefined} legacy @param {Origin} origin
   * @param {{draft:Entry, origin:Origin}[]} alternatives */
  async function open(legacy, origin, alternatives = []) {
    try {
      head = await read();
      await resume();
      const imported = legacy && await importLegacy(legacy, origin);
      for (const item of alternatives) await importLegacy(item.draft, item.origin);
      // A retry has not shown an unseen remote draft. It can acknowledge
      // only the unchanged import of the exact legacy copy already on screen.
      if (!displayed || imported === head.revision) base = head.revision;
      opened = true;
      reopen = undefined;
      problem = "";
      return head.draft;
    } catch (error) {
      opened = false;
      reopen = () => open(legacy, origin, alternatives);
      problem = reason(error);
      throw error;
    }
  }

  /** @param {Entry} input */
  function baseline(input) {
    displayed = singleDraftValue(input);
  }

  async function drain() {
    if (saving) return saving;
    problem = "";
    saving = (async () => {
      while (pending.length) {
        const item = pending[0];
        let result;
        try {
          result = await send(item);
        } catch (error) {
          // Only an explicit input rejection (checked against the receipt)
          // lets a correction replace the rejected item. Network uncertainty
          // keeps the original identity and ordering.
          rejected = status(error) === 400 || status(error) === 413;
          if (!rejected || pending.length === 1) throw error;
          pending.shift();
          pending[0].before = item.before;
          if (item.action === "replace") {
            pending[0].action = "replace";
            if (item.target) pending[0].target = item.target;
          }
          cache();
          continue;
        }
        rejected = false;
        remember(result);
        if (result.receipt?.outcome === "conflict") localConflict = true;
        if (result.revision === head?.revision && !localConflict && comparable(result.draft) === comparable(item.draft))
          base = result.revision;
        pending.shift();
        cache();
      }
    })().catch(error => { problem = reason(error); }).finally(() => {
      saving = null;
      change();
    });
    change();
    return saving;
  }

  /** @param {Entry} input @param {boolean} [replace] @param {string} [target] */
  function edit(input, replace = false, target) {
    const value = singleDraftValue(input);
    if (!displayed || (!replace && comparable(displayed) === comparable(value))) return;
    if (!opened) {
      const last = waiting.at(-1);
      if (last && !last.replace && !replace && comparable(last.draft) === comparable(displayed)) last.draft = value;
      else waiting.push({before: displayed, draft: value, replace, target});
      displayed = value;
      return;
    }
    // Coalesce keystrokes, but keep a newly opened model's rendered defaults
    // in its own baseline. Otherwise they would claim unrelated edit clocks.
    const last = pending.at(-1);
    const coalesce = !random || !replace && last?.action === "edit" && comparable(last.draft) === comparable(displayed);
    const next = pending.length > 1 && coalesce || (rejected && !saving) ? pending.pop() : null;
    rejected = false;
    pending.push(command(replace || next?.action === "replace" ? "replace" : "edit",
      {before: next?.before ?? displayed, draft: value, ...(target || next?.target ? {target: target || next?.target} : {})}));
    displayed = value;
    cache();
    void drain();
  }

  async function refresh() {
    // Both editors may still hold pre-connection edits and legacy imports.
    // A focus refresh cannot drain them or turn a failed open into a success.
    if (!opened) return false;
    const version = ++refreshVersion;
    try {
      const actual = await read();
      if (refreshVersion !== version) return false;
      remember(actual);
      if (!pending.length) problem = "";
    } catch (error) {
      if (refreshVersion !== version) return false;
      problem = reason(error);
    }
    change();
    return !problem;
  }

  async function retry() {
    if (!reopen) return pending.length ? drain() : refresh();
    await reopen();
    for (const item of waiting.splice(0)) {
      baseline(item.before);
      edit(item.draft, item.replace, item.target);
    }
    if (saving) await saving;
    change();
  }

  function adopt() {
    if (!head || problem || pending.length) throw new Error("请先核对草稿保存结果。");
    base = head.revision;
    displayed = null;
    localConflict = false;
    return head.draft;
  }

  /** @param {"restore"|"dismiss"|"clear"} action @param {string} [candidate] @param {number} [reviewed] */
  async function resolve(action, candidate, reviewed) {
    if (saving) await saving;
    if (!head || pending.length || problem) throw new Error("请先保存当前输入。");
    if (reviewed !== undefined && reviewed !== head.revision) throw new Error("草稿已更新，请重新核对。");
    const item = command(action, {candidate, base: action === "clear" ? base : head.revision});
    try {
      remember(await send(item));
      if (action === "dismiss" && candidate && candidate.startsWith(source + ":")) localConflict = false;
    } catch (error) {
      await refresh();
      throw error;
    }
    change();
  }

  return {open, baseline, edit, refresh, retry, resolve, adopt, settled: async () => { if (saving) await saving; },
    /** @param {Entry} entry */
    differs(entry) { return Boolean(displayed && comparable(displayed) !== comparable(singleDraftValue(entry))); },
    get head() { return head; },
    get problem() { return problem; },
    get warning() { return backupWarning; },
    get pending() { return pending.length > 0; },
    get changed() { return Boolean(head && head.revision > base); },
    get conflict() { return localConflict; },
  };
}
