// A lost response leaves a pending request. Nothing is sent on page load.
// Only an explicit retry of the same input may reuse its ID and entry revisions.
/** @typedef {{request_id:string, entries:Record<string, string>}} Pending */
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

/** @param {Record<string, any>} body @param {Map<string, string>} observed */
function revisions(body, observed) {
  /** @type {Record<string, string>} */
  const result = Object.create(null);
  if (body.workbench === "single") return result;
  /** @param {any} pool */
  function include(pool) {
    if (!pool || pool.mode === "all") return;
    const excluded = new Set(pool.excluded_ids ?? []);
    for (const id of pool.ids ?? []) {
      const expected = observed.get(id);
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
  } else {
    for (const [section, pool] of Object.entries(body.pools ?? {})) {
      if (body["random_" + section]) include(pool);
    }
  }
  return result;
}

/** @param {string} path @param {string} raw @param {string|undefined} library
 * @param {Map<string, string>} observed */
export async function prepareBatch(path, raw, library, observed) {
  const body = JSON.parse(raw);
  const hash = library && await fingerprint(JSON.stringify([library, path, raw]));
  // Without a stable library and Web Crypto, never persist the raw fallback key.
  const key = hash ? "atelier-batch-v1:" + hash : JSON.stringify([library, path, raw]);
  let ticket = pending.get(key);
  if (!ticket && hash) {
    try {
      const saved = JSON.parse(sessionStorage.getItem(key) || "null");
      if (typeof saved?.request_id === "string" && /^[a-f0-9]{32}$/.test(saved.request_id)
          && saved.entries && typeof saved.entries === "object"
          && Object.values(saved.entries).every(value => typeof value === "string" && /^[a-f0-9]{64}$/.test(value))) {
        ticket = saved;
      }
    } catch { /* Session storage can be unavailable. Keep this page's pending ID. */ }
  }
  ticket ??= { request_id: newId(), entries: revisions(body, observed) };
  pending.set(key, ticket);
  if (hash) {
    try { sessionStorage.setItem(key, JSON.stringify(ticket)); }
    catch { /* An in-memory receipt still protects retries in the current tab. */ }
  }
  body.request_id = ticket.request_id;
  if (Object.keys(ticket.entries).length) body.input_revision = { entries: ticket.entries };
  return {
    body: JSON.stringify(body),
    id: ticket.request_id,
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
