const test = require("node:test");
const assert = require("node:assert/strict");
let createResourceScans;
test.before(async () => { ({createResourceScans} = await import("../static/modules/startup.mjs")); });

function setup() {
  const pending = [], applied = [];
  let status = { online: true, environment_id: "env", instance_id: "workbench" };
  const state = createResourceScans({
    request(url, options) {
      if (url === "/api/status") return Promise.resolve(status);
      return new Promise((resolve, reject) => pending.push({ url, method: options.method,
        body: JSON.parse(options.body), resolve, reject }));
    },
    apply: (kind, inventory) => applied.push({ kind, inventory }),
    notify() {},
  });
  state.connect(status);
  const receipt = (index, name, sequence = 1) => {
    const {kind} = pending[index].body;
    const row = {name, kind, manager_indexed:true};
    pending[index].resolve({ kind, environment_id: "env", instance_id: "workbench", status:"success",
      inventory:{model_profile:"anima",environment_id:"env",read_sequence:sequence,resource_catalog:[row],classification_items:[row]} });
  };
  return {state, pending, applied, receipt, switchStatus: next => { status = next; }};
}

test("dual scan is explicit, overlapping clicks coalesce, either side can win first", async () => {
  for (const first of [0, 1]) {
    const {state, pending, applied, receipt} = setup();
    state.observe("loras", {environment_id:"env", items:[{name:"before"}]});
    state.observe("models", {environment_id:"env", resource_catalog:[{kind:"models", name:"before"}]});
    assert.equal(pending.length, 0);
    const run = state.scan("anima");
    state.scan("anima");
    assert.deepEqual(pending.map(entry => [entry.method, entry.url, entry.body.kind, entry.body.environment_id]),
      [["POST","/api/resources/scan","models","env"], ["POST","/api/resources/scan","loras","env"]]);
    assert.ok(pending.every(entry => entry.body.instance_id === "workbench"));
    receipt(first, "after");
    await new Promise(setImmediate);
    assert.equal(applied.length, 1);
    assert.equal(state.busy, true);
    const failed = pending[1-first].body.kind;
    const when = state.result(failed).readAt;
    pending[1-first].reject(new Error("插件已取消扫描"));
    await run;
    assert.equal(state.busy, false);
    assert.equal(state.result(failed).items[0].name, "before");
    assert.equal(state.result(failed).readAt, when);
    assert.match(state.result(failed).error, /取消/);
    const succeeded = state.result(pending[first].body.kind);
    assert.equal(succeeded.items[0].name, "after");
    assert.ok(succeeded.scannedAt);
    assert.equal(succeeded.error, "");
  }
});

test("a new workbench, environment or write invalidates old success including its cached rows", async () => {
  for (const change of ["environment", "instance", "save", "late-status"]) {
    const {state, applied, receipt, switchStatus} = setup();
    const run = state.scan("anima");
    const status = {online:true, environment_id:"env", instance_id:"workbench"};
    if (change === "save") { state.changed("models"); state.changed("loras"); }
    else if (change === "late-status") switchStatus({...status, environment_id:"other"});
    else state.connect({...status, [change + "_id"]:"other"});
    receipt(1, "old");
    receipt(0, "old");
    await run;
    assert.deepEqual(applied, []);
    assert.equal(state.result("models").items, undefined);
    assert.equal(state.result("loras").items, undefined);
  }
});

test("an empty unsaved role is explicit and cannot cross a changed file or be erased by an older write", () => {
  const {state} = setup();
  const item = { kind:"models", name:"a", fingerprint:"A", environment_id:"env" };
  state.edit(item, "anima.model");
  const earlier = state.draft(item);
  state.edit(item, "");
  state.saved(item, earlier);
  assert.equal(state.draft(item).value, "");
  assert.equal(state.draft({...item, fingerprint:"B"}), undefined);
  assert.equal(state.draft({...item, environment_id:"other"}), undefined);
  state.saved(item, state.draft(item));
  assert.equal(state.draft(item), undefined);
});

test("a temporary disconnect preserves the last trusted list only for its original connection", async () => {
  const {state, pending, applied, receipt} = setup();
  state.observe("loras", {environment_id:"env", items:[{name:"trusted"}]});
  const when = state.result("loras").readAt;
  const old = state.scan("anima");
  state.connect({online:false});
  state.connect({online:true, environment_id:"env", instance_id:"workbench"});
  const next = state.scan("anima");
  receipt(0, "late");
  receipt(1, "late");
  await old;
  assert.equal(state.busy, true);
  pending[2].resolve({status:"success"});
  pending[3].reject(new Error("等待插件扫描超时"));
  await next;
  assert.deepEqual(applied, []);
  assert.equal(state.result("loras").readAt, when);
  assert.equal(state.result("loras").items[0].name, "trusted");
  assert.match(state.result("loras").error, /超时/);
  state.connect({online:true, environment_id:"other", instance_id:"workbench"});
  assert.equal(state.result("loras").items, undefined);
});

test("a response delayed after an observed replacement cannot restore a stale file or trigger", async () => {
  const {state, applied, receipt} = setup();
  const run = state.scan("anima");
  const newer = {name:"same", kind:"models", fingerprint:"replacement"};
  state.observe("models", {environment_id:"env", read_sequence:4, resource_catalog:[newer]});
  state.edit(newer, "");
  state.changed("loras", {keepList:true});
  receipt(0, "same", 2);
  receipt(1, "same", 3);
  await run;
  assert.deepEqual(applied, []);
  assert.equal(state.result("models").items[0].fingerprint, "replacement");
  assert.equal(state.draft(newer).value, "");
});

test("freeze and cancellation invalidate a late receipt even when the same peer stays online", async () => {
  for (const observed of [true, false]) {
    const {state, applied, receipt, switchStatus, pending} = setup();
    const current = {online:true, environment_id:"env", instance_id:"workbench"};
    state.observe("models", {environment_id:"env", resource_catalog:[{kind:"models", name:"before"}]});
    const run = state.scan("anima");
    if (observed) {
      state.connect({...current, switch_id:"new", switch_epoch:1});
      assert.equal(state.connected, false);
      assert.equal(state.busy, false);
      assert.equal(state.result("models").items, undefined);
    }
    switchStatus({...current, switch_epoch:2});
    receipt(0, "late");
    receipt(1, "late");
    await run;
    assert.deepEqual(applied, []);
    state.connect({...current, switch_epoch:2});
    assert.equal(state.connected, true);
    assert.equal(state.result("models").items, undefined);
    const fresh = state.scan("anima");
    assert.equal(pending[2].body.switch_epoch, 2);
    pending[2].reject(new Error("stop"));
    pending[3].reject(new Error("stop"));
    await fresh;
  }
});
