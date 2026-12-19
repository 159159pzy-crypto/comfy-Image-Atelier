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
