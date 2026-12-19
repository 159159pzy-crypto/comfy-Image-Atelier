const { test } = require("node:test");
const assert = require("node:assert/strict");

test("history retries survive a rotated confirmation and keep the admitting workbench, never the credential", async () => {
  const records = new Map();
  globalThis.sessionStorage = {
    getItem(key) { return records.get(key) ?? null; },
    setItem(key, value) { records.set(key, value); },
    removeItem(key) { records.delete(key); },
  };
  try {
    const prior = "a".repeat(32) + ".0", current = "b".repeat(32) + ".2";
    const token = "5".repeat(64), replacement = "6".repeat(64);
    const path = "/api/history/9/regenerate";
    const initial = await import("../static/modules/batch-receipts.mjs?original");
    const later = await import("../static/modules/batch-receipts.mjs?changed");
    const raw = {mode: "settings_reroll", artwork: "current-version", count: 2, resource_confirmation: token};
    const first = await initial.prepareBatch(path, JSON.stringify(raw), "library", new Map(), new Map(), prior);
    assert.ok(!JSON.stringify([...records]).includes(token));
    const refreshed = {count: 2, artwork: raw.artwork, mode: raw.mode, resource_confirmation: replacement};
    const send = (item, owner = current) =>
      later.prepareBatch(path, JSON.stringify(item), "library", new Map(), new Map(), owner);
    const retry = await send(refreshed);
    assert.equal(retry.id, first.id);
    assert.equal(retry.recallOnly, true);
    assert.equal(retry.workbench, prior);
    assert.equal(JSON.parse(retry.body).resource_confirmation, replacement);
    assert.ok(!JSON.stringify([...records]).includes(replacement));
    const noChallenge = await send({...refreshed, resource_confirmation: undefined});
    assert.equal(noChallenge.id, first.id);
    assert.equal(noChallenge.recallOnly, true);
    for (const change of [{artwork: "other"}, {count: 1}, {mode: "prompt_variant"}, {input_revision: {}}]) {
      const distinct = await send({...refreshed, ...change});
      assert.notEqual(distinct.id, first.id);
      assert.equal(distinct.recallOnly, false);
      distinct.settle();
    }
    retry.settle();
    assert.equal(records.size, 0);
    const next = await send(refreshed);
    assert.notEqual(next.id, first.id);
    assert.equal(next.workbench, current);
    next.settle();
  } finally {
    delete globalThis.sessionStorage;
  }
});

test("an exact older pending key is for receipt lookup only and cannot claim other inputs", async () => {
  const {createHash} = require("node:crypto");
  const raw = JSON.stringify({mode: "settings_reroll", count: 1, artwork: "ref", resource_confirmation: "old"});
  const path = "/api/history/9/regenerate", owner = "3".repeat(32) + ".0";
  const old = "atelier-batch-v1:" + createHash("sha256").update(JSON.stringify(["library", path, raw])).digest("hex");
  const records = new Map([[old, JSON.stringify({request_id: "a".repeat(32), entries: {}})]]);
  globalThis.sessionStorage = {
    getItem(key) { return records.get(key) ?? null; },
    setItem(key, value) { records.set(key, value); },
    removeItem(key) { records.delete(key); },
  };
  try {
    const {prepareBatch} = await import("../static/modules/batch-receipts.mjs?legacy");
    const unrelated = await prepareBatch(path, raw, "different", new Map(), new Map(), owner);
    assert.equal(unrelated.recallOnly, false);
    unrelated.settle();
    assert.ok(records.has(old));
    const exact = await prepareBatch(path, raw, "library", new Map(), new Map(), owner);
    assert.equal(exact.id, "a".repeat(32));
    assert.equal(exact.recallOnly, true);
    assert.equal(records.size, 1);
    exact.settle();
    assert.equal(records.size, 0);
  } finally {
    delete globalThis.sessionStorage;
  }
});

test("key order is irrelevant but endpoint, arrays, revisions and non-history fields are not", async () => {
  const {prepareBatch} = await import("../static/modules/batch-receipts.mjs?order");
  const origin = "1".repeat(32) + ".0";
  const send = (path, value, owner = origin) =>
    prepareBatch(path, JSON.stringify(value), "scope", new Map(), new Map(), owner);
  const bodies = [
    {mode: "replay", artwork: "a"},
    {mode: "prompt_variant", artwork: "a", count: 2},
    {mode: "content_redraw", artwork: "a", count: 2, sections: ["pose", "artist"]},
    {mode: "settings_reroll", artwork: "a", count: 2},
    {single: {positive_prompt: "p", negative_prompt: "n"}, seeds: {sample_seed: 0, prompt_seed: 12}},
  ];
  const ids = new Set();
  for (const value of bodies) {
    const path = value.mode ? "/api/history/10/regenerate" : "/api/batches";
    const first = await send(path, value);
    ids.add(first.id);
    const copy = value.mode ? Object.fromEntries(Object.entries(value).reverse())
      : {seeds: {prompt_seed: 12, sample_seed: 0}, single: {negative_prompt: "n", positive_prompt: "p"}};
    const retry = await send(path, copy, "1".repeat(32) + ".2");
    assert.equal(retry.id, first.id);
    assert.equal(retry.recallOnly, true);
    assert.equal(retry.workbench, origin);
    if (!value.mode) assert.notEqual((await send(path, {...value, resource_confirmation: "t"})).id, first.id);
    if (value.sections) assert.notEqual((await send(path, {...value, sections: [...value.sections].reverse()})).id, first.id);
  }
  assert.equal(ids.size, bodies.length);
});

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
