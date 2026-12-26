const test = require("node:test");
const assert = require("node:assert/strict");
let createResourceScans, createMetadataFetch;
test.before(async () => {
  ({createResourceScans} = await import("../static/modules/resource-scans.mjs"));
  ({createMetadataFetch} = await import("../static/modules/metadata-fetch.mjs"));
});

const owner = {environment_id:"env", instance_id:"studio", switch_epoch:2};
const success = {status:"completed", total:2, updated:1, skipped_count:1, failure_count:0, unprocessed:0};

function setup({scan, fetch, refresh, progress, page} = {}) {
  const calls = [], applied = [], views = [];
  let cancel;
  function inventory(kind, read_sequence) {
    const item = {kind, environment_id:"env", name:"a.safetensors", fingerprint:"one"};
    return {...owner, model_profile:"anima", read_sequence,
      [kind === "models" ? "resource_catalog" : "classification_items"]:[item]};
  }
  async function request(url, options) {
    if (url === "/api/status") return {...owner, online:true};
    if (url.includes("?")) {
      const kind = url.startsWith("/api/loras?") ? "loras" : "models";
      assert.ok(url.endsWith("?model_profile=anima&refresh=1"));
      calls.push("refresh " + kind);
      return await refresh?.(kind, options.signal) ?? inventory(kind, 2);
    }
    const body = JSON.parse(options.body);
    const action = url.split("/").pop(), {kind} = body;
    calls.push(action + " " + kind);
    assert.equal(options.method, "POST");
    if (action === "scan") {
      await scan?.(kind);
      return {...body, status:"success", inventory:inventory(kind, 1)};
    }
    assert.deepEqual(body, {...owner, kind, request_id:body.request_id});
    assert.match(body.request_id, /^[a-f0-9]{32}$/);
    if (action === "progress") return {...body, result:await progress?.()};
    assert.equal(action, "fetch");
    return {...body, result:await fetch?.(kind, options.signal) ?? {...success}};
  }
  const scans = createResourceScans({request, page, notify() {},
    apply(kind, data) { applied.push([kind, data.read_sequence]); }});
  scans.connect({...owner, online:true});
  const start = createMetadataFetch({scans, request, dialogFactory({onCancel}) {
    cancel = onCancel;
    return {open() { views.push({stage:"scan"}); },
      render(view) { views.push(structuredClone(view)); },
      finish(view) { views.push({...structuredClone(view), stage:"done"}); }};
  }});
  return {scans, calls, applied, views, start:() => start("anima"), cancel, final:() => views.at(-1)};
}

test("fetch is explicit, serialized, coalesces duplicate scans and keeps matching drafts", async () => {
  const allSkipped = {...success, updated:0, skipped_count:2};
  const client = setup({fetch:() => ({...allSkipped})});
  const {scans, calls, views, start} = client;
  const item = {kind:"loras", environment_id:"env", name:"a.safetensors", fingerprint:"one"};
  scans.edit(item, "anima");
  assert.deepEqual(calls, []);
  await Promise.all([start(), start(), scans.scan("anima")]);
  assert.deepEqual(calls, ["scan models", "scan loras", "fetch loras", "fetch models", "refresh loras", "refresh models"]);
  assert.deepEqual(views.map(v => v.stage), ["scan", "loras", "models", "refresh", "done"]);
  assert.deepEqual(client.final().results, {loras:allSkipped, models:allSkipped});
  assert.equal(scans.draft(scans.result("loras").items[0]).value, "anima");
  assert.equal(scans.draft({...item, fingerprint:"new"}), undefined);
  assert.equal(scans.busy, false);
});

test("a failed scan skips only that kind and keeps its trusted rows", async () => {
  const client = setup({scan(kind) { if (kind === "loras") throw new Error("插件不支持扫描"); }});
  client.scans.observe("loras", {...owner, items:[{name:"old"}]});
  await client.start();
  assert.deepEqual(client.calls, ["scan models", "scan loras", "fetch models", "refresh models"]);
  assert.deepEqual(client.final().results.loras, {status:"skipped", message:"插件不支持扫描"});
  assert.equal(client.scans.result("loras").items[0].name, "old");
  assert.deepEqual(client.final().results.models, success);
});

test("ordinary failure still fetches the other kind and tries both readbacks", async () => {
  const client = setup({
    fetch(kind) { if (kind === "loras") throw new Error("无法连接插件"); },
    refresh(kind) { if (kind === "models") throw new Error("无法读取索引"); },
  });
  await client.start();
  const {models, loras} = client.final().results;
  assert.equal(loras.status, "failed");
  assert.equal(models.updated, 1);
  assert.equal(models.refreshFailed, true);
  assert.match(models.message, /无法读取索引/);
  assert.equal(client.scans.result("models").sequence, 1);
  assert.equal(client.scans.result("loras").sequence, 2);
});

test("leaving the page while a metadata request is in flight never starts another category", async () => {
  for (const event of ["beforeunload", "pagehide"]) {
    const page = new EventTarget();
    const client = setup({page, fetch(kind) {
      if (kind !== "loras") return;
      page.dispatchEvent(new Event(event));
      if (event === "beforeunload") throw new TypeError("Failed to fetch");
      return success;
    }});
    await client.start();
    assert.deepEqual(client.calls.slice(2), ["fetch loras"]);
    assert.equal(client.final().results.models.status, "skipped");
  }
});

test("rate limiting and plugin cancellation stop subsequent fetches but refresh partial results", async () => {
  for (const status of ["rate_limited", "cancelled", "http429"]) {
    const client = setup({fetch() {
      if (status === "http429") throw Object.assign(new Error("限流"), {code:"fetch_rate_limited"});
      return {...success, status, total:3, unprocessed:1};
    }});
    await client.start();
    assert.deepEqual(client.calls.slice(2), ["fetch loras", "refresh loras"]);
    assert.equal(client.final().results.loras.status, status === "http429" ? "rate_limited" : status);
    assert.equal(client.views.find(v => v.stage === "refresh").results.models.status, "skipped");
  }
});

test("cancelling during scan never sends a plugin cancel or starts fetching", async () => {
  const client = setup();
  const running = client.start();
  client.cancel();
  await running;
  assert.deepEqual(client.calls, ["scan models", "scan loras"]);
  assert.equal(client.final().results.loras.status, "skipped");
  assert.match(client.final().note, /停止/);
});

test("stale session conflicts and observed switches stop before the next request", async () => {
  for (const step of ["scan", "fetch", "disconnect", "switch", "readback"]) {
    const conflict = Object.assign(new Error("已切换"), {status:409});
    const client = setup({
      scan(kind) { if (step === "scan" && kind === "models") throw conflict; },
      fetch(kind, signal) {
        if (step === "fetch") throw conflict;
        if (step === "disconnect" || step === "switch") {
          client.scans.connect({...owner, online:step === "switch", switch_epoch:step === "switch" ? 3 : 2});
          assert.equal(signal.aborted, true);
        }
      },
      refresh() { return {...owner, environment_id:"other"}; },
    });
    await client.start();
    assert.match(client.final().note, /环境已变化/);
    assert.ok(!client.applied.some(([, sequence]) => sequence === 2));
    if (step === "scan") assert.equal(client.calls.length, 2);
    else if (step !== "readback") {
      assert.deepEqual(client.calls.slice(2), ["fetch loras"]);
      assert.equal(client.final().results.loras.status, "failed");
      assert.equal(client.final().results.models.status, "skipped");
    }
  }
});

test("loss of live progress clears borrowed counters and never supplies final numbers", async () => {
  let release, polls = 0;
  const hold = new Promise(resolve => { release = resolve; });
  const client = setup({
    fetch(kind) { if (kind === "loras") return hold; },
    progress() {
      if (++polls === 1) return {status:"processing", total:90, handled:35, updated:35};
      setImmediate(release);
      return {status:"unavailable"};
    },
  });
  await client.start();
  const views = client.views.filter(v => v.stage === "loras");
  assert.equal(views.at(-2).progress.handled, 35);
  assert.equal(views.at(-1).progress, null);
  assert.deepEqual(client.final().results.loras, success);
});

test("a session change on the progress channel invalidates a pending fetch", {timeout:3000}, async () => {
  const client = setup({
    fetch(kind, signal) {
      return new Promise((_, reject) => signal.addEventListener("abort", () => reject(signal.reason)));
    },
    progress() { throw Object.assign(new Error("已切换"), {code:"scan_environment_changed"}); },
  });
  await client.start();
  assert.deepEqual(client.calls.slice(2), ["fetch loras", "progress loras"]);
  assert.match(client.final().note, /环境已变化/);
  assert.equal(client.final().results.models.status, "skipped");
});
