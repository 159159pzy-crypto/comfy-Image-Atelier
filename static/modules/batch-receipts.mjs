// A lost response leaves a pending request. Nothing is sent on page load.
// Only an explicit retry of the same input may reuse its ID and entry revisions.
/** @typedef {Record<string, string>} Revisions */
/** @typedef {{request_id:string, entries:Revisions, motifs?:Revisions, workbench?:string}} Pending */
/** @type {Map<string, Pending>} */
const pending = new Map();

/** @param {string} text */
async function fingerprint(text) {
  if (!globalThis.crypto?.subtle) return null;
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(hash)].map(n => n.toString(16).padStart(2, "0")).join("");
}

function newId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return [...bytes].map(n => n.toString(16).padStart(2, "0")).join("");
}

/** @param {Record<string, any>} body @param {Map<string, string>} observed @param {Map<string,string>} library */
function revisions(body, observed, library) {
  /** @type {Revisions} */
  const entries = Object.create(null);
  /** @type {Revisions} */
  const motifs = Object.create(null);
  if (body.workbench === "single") return {entries, motifs};
  /** @param {any} pool */
  function include(pool, source = observed, result = entries) {
    if (!pool || pool.mode === "all") return;
    const excluded = new Set(pool.excluded_ids ?? []);
    for (const id of pool.ids ?? []) {
      const expected = source.get(id);
      if (expected && !excluded.has(id)) result[id] = expected;
    }
  }
  const cast = body.krea_cast;
  if (cast?.enabled) {
    // Motif IDs belong to their own library. Five-pool switches are dormant on cards.
    const character = cast.version === 2 ? cast.character_mode : "pool";
    const clothing = cast.version === 2 ? cast.clothing_mode : cast.outfit_mode;
    if (character === "pool") include(cast.character_pool);
    if (character !== "off" && clothing === "pool") include(cast.clothing_pool);
    if (cast.version !== 2 || cast.motif_mode === "pool") include(cast.motif_pool, library, motifs);
  } else {
    for (const [section, pool] of Object.entries(body.pools ?? {})) {
      if (body["random_" + section]) include(pool);
    }
  }
  return {entries, motifs};
}

/** @param {unknown} value */
function validRevisions(value) {
  return value && typeof value === "object" && !Array.isArray(value)
    && Object.values(value).every(revision => typeof revision === "string" && /^[a-f0-9]{64}$/.test(revision));
}

/** @param {string} path @param {Record<string, any>} body */
function intent(path, body) {
  const values = { ...body };
  // Only the server's temporary approval can change without changing a reroll.
  if (/^\/api\/history\/\d+\/regenerate$/.test(path)) delete values.resource_confirmation;
  return JSON.stringify(values, (_, value) => {
    if (!value || typeof value !== "object" || Array.isArray(value)) return value;
    return Object.fromEntries(Object.keys(value).sort().map(key => [key, value[key]]));
  });
}

/** @param {string} key @returns {Pending | undefined} */
function storedTicket(key) {
  try {
    const saved = JSON.parse(sessionStorage.getItem(key) || "null");
    if (typeof saved?.request_id === "string" && /^[a-f0-9]{32}$/.test(saved.request_id)
        && validRevisions(saved.entries) && (saved.motifs === undefined || validRevisions(saved.motifs))) {
      const workbench = typeof saved.workbench === "string" && /^[a-f0-9]{32}\.\d+$/.test(saved.workbench)
        ? saved.workbench : undefined;
      return { request_id: saved.request_id, entries: saved.entries, motifs: saved.motifs, workbench };
    }
  } catch { /* Session storage can be unavailable. Keep this page's pending ID. */ }
}

/** @param {string} path @param {string} raw @param {string|undefined} library
 * @param {Map<string, string>} observed @param {Map<string, string>} [motifs] @param {string} [workbench] */
export async function prepareBatch(path, raw, library, observed, motifs = new Map(), workbench) {
  const body = JSON.parse(raw);
  const expected = revisions(body, observed, motifs);
  const canonical = intent(path, body);
  const identity = JSON.stringify([library, path, canonical]);
  const hash = library && await fingerprint(identity);
  // Without a stable library and Web Crypto, never persist the raw fallback key.
  const key = hash ? "atelier-batch-v1:" + hash : identity;
  let ticket = pending.get(key) ?? (hash ? storedTicket(key) : undefined);
  let previousKey;
  if (!ticket && hash && canonical !== raw) {
    // Older pages keyed pending requests by the exact wire JSON.
    previousKey = "atelier-batch-v1:" + await fingerprint(JSON.stringify([library, path, raw]));
    ticket = pending.get(key) ?? storedTicket(previousKey);
  }
  const recallOnly = !!ticket && ticket.workbench !== workbench;
  ticket ??= { request_id: newId(), ...expected, workbench };
  pending.set(key, ticket);
  if (hash) {
    try {
      sessionStorage.setItem(key, JSON.stringify(ticket));
      if (previousKey) sessionStorage.removeItem(previousKey);
    }
    catch { /* An in-memory receipt still protects retries in the current tab. */ }
  }
  body.request_id = ticket.request_id;
  if (Object.keys(ticket.entries).length) body.input_revision = { entries: ticket.entries };
  if (ticket.motifs && Object.keys(ticket.motifs).length) {
    body.input_revision = {...body.input_revision, motifs:ticket.motifs};
  }
  return {
    body: JSON.stringify(body),
    id: ticket.request_id,
    workbench: ticket.workbench,
    recallOnly,
    settle() {
      if (pending.get(key) !== ticket) return;
      pending.delete(key);
      if (hash) {
        try { sessionStorage.removeItem(key); }
        catch { /* A later retry can only recall the same durable receipt. */ }
      }
    },
  };
}
