const { test } = require("node:test");
const assert = require("node:assert/strict");

test("retry across a page reload is scoped to library, workbench input and endpoint", async () => {
  const records = new Map();
  globalThis.sessionStorage = {
    getItem(key) { return records.get(key) ?? null; },
    setItem(key, value) { records.set(key, value); },
    removeItem(key) { records.delete(key); },
  };
  try {
    const raw = JSON.stringify({ random_pose: true, extra_prompt: "private text",
      pools: { pose: { ids: ["selected", "excluded"], excluded_ids: ["excluded"] } } });
    const loaded = new Map([["selected", "1".repeat(64)], ["excluded", "2".repeat(64)]]);
    const initial = await import("../static/modules/batch-receipts.mjs");
    const first = await initial.prepareBatch("/api/batches", raw, "library-a", loaded);
    assert.deepEqual(JSON.parse(first.body).input_revision, { entries: { selected: "1".repeat(64) } });
    assert.ok(!JSON.stringify([...records]).includes("private text"));
    loaded.set("selected", "3".repeat(64));
    const reloaded = await import("../static/modules/batch-receipts.mjs?reloaded");
    const again = await reloaded.prepareBatch("/api/batches", raw, "library-a", loaded);
    assert.equal(again.body, first.body);
    for (const [path, body, library] of [
      ["/api/history/9/regenerate", raw, "library-a"],
      ["/api/batches", raw, "library-b"],
      ["/api/batches", JSON.stringify({workbench: "single"}), "library-a"],
    ]) {
      const other = await reloaded.prepareBatch(path, body, library, loaded);
      assert.notEqual(other.id, first.id);
      other.settle();
    }
    again.settle();
    assert.equal(records.size, 0);
    const next = await reloaded.prepareBatch("/api/batches", raw, "library-a", loaded);
    assert.notEqual(next.id, first.id);
    assert.equal(JSON.parse(next.body).input_revision.entries.selected, "3".repeat(64));
    next.settle();
  } finally {
    delete globalThis.sessionStorage;
  }
});

test("cards attach only the active character and clothing entry revisions", async () => {
  const {prepareBatch} = await import("../static/modules/batch-receipts.mjs");
  const observed = new Map([["character:a", "1".repeat(64)], ["clothing:b", "2".repeat(64)],
    ["pose:c", "3".repeat(64)], ["motif:d", "4".repeat(64)]]);
  const body = {
    random_pose: true, pools: {pose: {ids: ["pose:c"]}},
    krea_cast: {enabled: true, version: 2,
      character_mode: "pool", character_pool: {ids: ["character:a"]},
      clothing_mode: "pool", clothing_pool: {ids: ["clothing:b"]},
      motif_mode: "pool", motif_pool: {ids: ["motif:d"]}},
  };
  const ticket = await prepareBatch("/api/batches", JSON.stringify(body), "cards", observed);
  assert.deepEqual(JSON.parse(ticket.body).input_revision, {entries: {
    "character:a": "1".repeat(64), "clothing:b": "2".repeat(64)}});
  ticket.settle();
  body.krea_cast.character_mode = "off";
  const disabled = await prepareBatch("/api/batches", JSON.stringify(body), "cards", observed);
  assert.equal(JSON.parse(disabled.body).input_revision, undefined);
  disabled.settle();
});

test("motif revisions are scoped separately, frozen before hashing and survive retry", async () => {
  const {prepareBatch} = await import("../static/modules/batch-receipts.mjs");
  const observed = new Map([["same", "1".repeat(64)]]);
  const motifs = new Map([["same", "2".repeat(64)], ["excluded", "3".repeat(64)]]);
  const body = { krea_cast: {enabled: true, version: 2,
    character_mode: "pool", character_pool: {mode:"include", ids: ["same"]},
    motif_mode: "pool", motif_pool: {mode:"include", ids: ["same", "excluded"], excluded_ids:["excluded"]}}};
  const submit = () => prepareBatch("/api/batches", JSON.stringify(body), "motifs", observed, motifs);
  const started = submit();
  motifs.set("same", "4".repeat(64));
  observed.set("same", "5".repeat(64));
  const first = await started;
  assert.deepEqual(JSON.parse(first.body).input_revision,
    {entries: {same:"1".repeat(64)}, motifs: {same:"2".repeat(64)}});
  const again = await submit();
  assert.equal(again.body, first.body);
  again.settle();
  body.krea_cast.motif_mode = "off";
  const disabled = await submit();
  assert.deepEqual(JSON.parse(disabled.body).input_revision, {entries:{same:"5".repeat(64)}});
  disabled.settle();
});
