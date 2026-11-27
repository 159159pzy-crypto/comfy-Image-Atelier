const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const source = fs.readFileSync(path.join(__dirname, "../static/krea-cast.js"), "utf8");
const raw = value => JSON.parse(JSON.stringify(value));

function setup() {
  const draft = {};
  const env = vm.createContext({
    draft, currentProfile: () => "krea2", singleWorkbenchActive: () => false,
    normalizeDrawPolicy: draw => ({mode: draw?.mode || "bag", avoid_recent: draw?.avoid_recent ?? 0}),
  });
  vm.runInContext(source, env);
  return {env, draft, view: vm.runInContext("kreaCastView", env)};
}
test("existing Krea settings stay classic; newly created casts have independent pool policies", () => {
  const {env} = setup();
  assert.equal(env.kreaCastSettings().enabled, false);
  const ids = ["first"];
  const cast = env.kreaCastSettings({enabled: true, people_count: 6, character_pool: {mode: "include", ids}});
  ids.push("next");
  assert.equal(cast.people_count, 6);
  assert.deepEqual(raw(cast.character_pool.ids), ["first"]);
  cast.character_pool.excluded_ids.push("one");
  assert.deepEqual(raw(cast.clothing_pool.excluded_ids), []);
  assert.equal(cast.motif_pool.mode, "all");
});
test("candidate toggle works as an exclusion for whole-library and an inclusion for selected-only", () => {
  const {env} = setup();
  const pool = env.kreaCastSettings().motif_pool;
  env.kreaCastSetIncluded(pool, "m1", false);
  env.kreaCastSetIncluded(pool, "m1", false);
  assert.deepEqual(raw(pool.excluded_ids), ["m1"]);
  env.kreaCastSetIncluded(pool, "m1", true);
  assert.deepEqual(raw(pool.excluded_ids), []);
  pool.mode = "include";
  env.kreaCastSetIncluded(pool, "m1", true);
  assert.deepEqual(raw(pool.ids), ["m1"]);
});
test("generation readiness uses eligible distinct people and allows repeated outfits and motif reuse", () => {
  const {env, draft, view} = setup();
  draft.krea_cast = env.kreaCastSettings({enabled: true, people_count: 6});
  view.library = {items: [{id: "station"}]};
  const count = (section, value) => view.totals.set(env.kreaCastPoolKey(section, draft.krea_cast[section + "_pool"]), {count: value});
  count("character", 5);
  count("clothing", 1);
  assert.match(env.kreaCastIssue(), /6.*5/);
  count("character", 6);
  assert.equal(env.kreaCastIssue(), "");
  count("clothing", 0);
  assert.match(env.kreaCastIssue(), /服装/);
  draft.krea_cast.outfit_mode = "original";
  assert.equal(env.kreaCastIssue(), "");
  draft.krea_cast.motif_pool.excluded_ids = ["station"];
  assert.match(env.kreaCastIssue(), /母题/);
  draft.krea_cast.people_count = 0;
  assert.match(env.kreaCastIssue(), /整数/);
});
