/**
 * The editor owns its displayed inputs. Only an explicit adoption moves the
 * displayed base past someone else's edits. A late reply cannot move it back.
 * @typedef {Record<string,unknown>} Fields
 * @typedef {Fields & {settings: Fields}} Entry
 * @typedef {{key:string, version:number, savedAt?:string, source?:string, retiredExpression?:boolean}} Origin
 * @typedef {{draft: Entry, groups:string[], source:string, reason:string,
 *   operation:string, base:number, revision:number, origin?:Origin}} Candidate
 * @typedef {{operation:string, outcome:string, revision:number, sequence:number}} Receipt
 * @typedef {{database_id:string, draft:Entry|null, operation:string, revision:number,
 *   pool_notice?:boolean, receipt: Receipt|null, candidates:Candidate[]}} Head
 * @typedef {"edit"|"replace"|"import"|"clear"} Action
 * @typedef {{editedAt?:number, defer?:boolean}} EditTime
 * @typedef {{action:Action, database_id:string, window:string, sequence:number, operation:string, base:number,
 *   before?:Entry, draft?:Entry, edited_at?:number, origin?:Origin, target?:string}} Command
 * @typedef {(url:string, options:RequestInit) => Promise<Head>} Request
 * @typedef {{profile:string, databaseId?:string|null, request:Request, change:()=>void, storage:()=>Storage,
 *   recoverPending?:(entry:Entry, profile:string)=>void}} Dependencies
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

// Folding consecutive keystrokes into one command is safe only if the new
// edit actually touches every earlier change. In particular, changing a seed
// must not redate a prompt that is still in the autosave queue.
/** @param {unknown} before @param {unknown} last @param {unknown} next @returns {boolean} */
function supersedes(before, last, next) {
  if (before === last) return true;
  if (!last || typeof last !== "object" || Array.isArray(last) || !Object.keys(last).length) {
    const initial = comparable(before), previous = comparable(last);
    if (initial === previous) return true;
    // Collapsing x → y → x into x → x would hide the last edit from the
    // server's per-field clock, even if other fields changed in between.
    const current = comparable(next);
    return previous !== current && initial !== current;
  }
  const a = /** @type {Fields} */ (before ?? {});
  const b = /** @type {Fields} */ (last);
  const c = /** @type {Fields} */ (next ?? {});
  for (const key of new Set([...Object.keys(a), ...Object.keys(b)])) {
    if (!supersedes(a[key], b[key], c[key])) return false;
  }
  return true;
}

export {createDraftSession as createSingleDraft};

/** The same receipts, retries and pending-command journal protect both workbenches.
 * @param {Dependencies} dependencies
 */
export function createDraftSession({profile, databaseId, request, change, storage, recoverPending}) {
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
  let rejected = false;
  /** Edits before the first read have no verified database or operation id.
   * @type {{before: Entry, draft: Entry, replace: boolean, target?: string, editedAt:number}[]} */
  const waiting = [];
  /** @type {Command[]} */
  const pending = [];
  /** @type {Promise<void>|null} */
  let saving = null;
  let submitted = 0;
  let retryTimer = 0, retryDelay = 500;
  /** @type {Promise<void|boolean>|null} */
  let retrying = null;

  function resetRetry() {
    clearTimeout(retryTimer);
    retryTimer = 0;
    retryDelay = 500;
  }

  /** A temporary outage should not need a manual recovery UI. Invalid input
   * and conflicting library IDs must not start a write loop.
   * @param {unknown} error */
  function retryLater(error) {
    const code = status(error);
    if (retryTimer || (typeof code === "number" && code < 500 && code !== 408 && code !== 429)) return;
    /** @type {number & {unref?: () => void}} */
    const timer = setTimeout(() => {
      retryTimer = 0;
      void retry().catch(change);
    }, retryDelay);
    timer.unref?.();
    retryTimer = timer;
    retryDelay = Math.min(15000, retryDelay * 2);
  }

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
        if (!Number.isSafeInteger(item.sequence) || item.sequence < 1 || !Number.isSafeInteger(item.base)
            || item.base < 0 || item.base > (head?.revision ?? actual.revision) || item.operation !== item.window + ":" + item.sequence)
          throw new Error("未确认的草稿修订无效，已保留浏览器原内容。");
        if ((actual.receipt?.sequence ?? 0) >= item.sequence) continue;
        if (item.before) recoverPending?.(item.before, profile);
        if (item.draft) recoverPending?.(item.draft, profile);
        remember(await send(item));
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
      resetRetry();
      problem = "";
      return head.draft;
    } catch (error) {
      opened = false;
      reopen = () => open(legacy, origin, alternatives);
      problem = reason(error);
      retryLater(error);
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
        // A disconnected address may now point at a different library. A
        // retry reads the pinned store and checks its receipt before writing.
        const confirmed = item.sequence <= submitted ? await read(item.window) : null;
        submitted = item.sequence;
        let result;
        try {
          result = confirmed && (confirmed.receipt?.sequence ?? 0) >= item.sequence
            ? confirmed : await send(item);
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
        if (result.revision === head?.revision && comparable(result.draft) === comparable(item.draft))
          base = result.revision;
        pending.shift();
        cache();
      }
      resetRetry();
    })().catch(error => {
      problem = reason(error);
      retryLater(error);
    }).finally(() => {
      saving = null;
      change();
    });
    change();
    return saving;
  }

  /** @param {Entry} input @param {boolean} [replace] @param {string} [target] @param {EditTime} [time] */
  function edit(input, replace = false, target, time = {}) {
    const editedAt = time.editedAt ?? Math.floor((performance.timeOrigin + performance.now()) * 1000);
    const value = singleDraftValue(input);
    if (!displayed || (!replace && comparable(displayed) === comparable(value))) return;
    if (!opened) {
      const last = waiting.at(-1);
      if (last && !last.replace && !replace && comparable(last.draft) === comparable(displayed)
          && supersedes(last.before, last.draft, value)) {
        last.draft = value;
        last.editedAt = editedAt;
      } else waiting.push({before: displayed, draft: value, replace, target, editedAt});
      displayed = value;
      return;
    }
    // Commands already submitted can have an unknown outcome. Never mutate
    // them, even when another keystroke arrives before the first response.
    const last = pending.at(-1);
    const coalesce = last && last.sequence > submitted && !replace && last.action === "edit"
      && comparable(last.draft) === comparable(displayed) && supersedes(last.before, last.draft, value);
    const next = coalesce || (rejected && !saving) ? pending.pop() : null;
    rejected = false;
    pending.push(command(replace || next?.action === "replace" ? "replace" : "edit",
      {before: next?.before ?? displayed, draft: value, edited_at: editedAt,
        ...(target || next?.target ? {target: target || next?.target} : {})}));
    displayed = value;
    if (!time.defer) void flush();
  }

  async function flush() {
    if (pending.length) {
      cache();
      await drain();
    }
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

  function retry() {
    if (!retrying) {
      clearTimeout(retryTimer);
      retryTimer = 0;
      retrying = retryOnce().finally(() => { retrying = null; });
    }
    return retrying;
  }

  async function retryOnce() {
    if (!reopen) return pending.length ? drain() : refresh();
    await reopen();
    for (const item of waiting.splice(0)) {
      baseline(item.before);
      edit(item.draft, item.replace, item.target, {editedAt: item.editedAt});
    }
    if (saving) await saving;
    change();
  }

  function reconnect() {
    if (reopen || (pending.length && retryTimer)) void retry().catch(change);
    else if (!pending.length) void refresh();
  }

  function adopt() {
    if (!head || problem || pending.length) throw new Error("草稿尚未保存，请稍后再试。");
    base = head.revision;
    displayed = null;
    return head.draft;
  }

  async function clear() {
    await flush();
    if (!head || pending.length || problem) throw new Error("草稿尚未保存，请稍后再试。");
    try {
      remember(await send(command("clear", {})));
    } catch (error) {
      await refresh();
      throw error;
    }
    change();
  }

  return {open, baseline, edit, refresh, retry, reconnect, clear, adopt, flush, settled: async () => { if (saving) await saving; },
    /** @param {Entry} entry */
    differs(entry) { return Boolean(displayed && comparable(displayed) !== comparable(singleDraftValue(entry))); },
    get head() { return head; },
    get problem() { return problem; },
    get warning() { return backupWarning; },
    get pending() { return pending.length > 0; },
    get changed() { return Boolean(head && head.revision > base); },
  };
}
