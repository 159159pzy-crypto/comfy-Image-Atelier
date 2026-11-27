const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const source = fs.readFileSync(path.join(__dirname, "../static/krea-cast.js"), "utf8");
const raw = value => JSON.parse(JSON.stringify(value));

function setup() {
  const draft = {};
  const env = require("./helpers/frontend-context.cjs")({
    draft, currentProfile: () => "krea2", singleWorkbenchActive: () => false,
  });
  vm.runInContext(source, env);
  return {env, draft, view: vm.runInContext("kreaCastView", env)};
}
test("existing Krea settings stay classic; newly created casts have independent candidate selections", () => {
  const {env} = setup();
  assert.equal(env.kreaCastSettings().enabled, false);
  const ids = ["first", "blocked"];
  const cast = env.kreaCastSettings({enabled: true, people_count: 6, character_pool: {mode: "include", ids, excluded_ids: ["blocked"], draw: {mode: "uniform", avoid_recent: 2}}});
  ids.push("next");
  for (const key of ["character_pool", "clothing_pool", "motif_pool"]) assert.equal("draw" in cast[key], false);
  assert.equal(cast.people_count, 6);
  assert.deepEqual(raw(cast.character_pool.ids), ["first"]);
  cast.character_pool.excluded_ids.push("one");
  assert.deepEqual(raw(cast.clothing_pool.excluded_ids), []);
  assert.equal(cast.motif_pool.mode, "all");
});
test("candidate toggle works as an exclusion for whole-library and an inclusion for selected-only", () => {
  const {env} = setup();
  const pool = env.kreaCastSettings().motif_pool;
  env.setPoolItemsSelected(pool, ["m1"], false);
  env.setPoolItemsSelected(pool, ["m1"], false);
  assert.deepEqual(raw(pool.excluded_ids), ["m1"]);
  env.setPoolItemsSelected(pool, ["m1"], true);
  assert.deepEqual(raw(pool.excluded_ids), []);
  pool.mode = "include";
  env.setPoolItemsSelected(pool, ["m1"], true);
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
  draft.krea_cast.motif_pool.mode = "include";
  draft.krea_cast.motif_pool.ids = ["station"];
  draft.krea_cast.motif_pool.excluded_ids = ["station"];
  assert.equal(env.kreaCastCount("motif"), 0);
  assert.match(env.kreaCastIssue(), /母题/);
  draft.krea_cast.people_count = 0;
  assert.match(env.kreaCastIssue(), /整数/);
});
