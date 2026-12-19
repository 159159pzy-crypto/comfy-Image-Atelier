const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const source = fs.readFileSync(path.join(__dirname, "../static/krea-cast.js"), "utf8");
const raw = value => JSON.parse(JSON.stringify(value));

let modelProfileDirectory;
test.before(async () => {
  const { createProfileDirectory } = await import("../static/modules/model-profiles.mjs");
  modelProfileDirectory = createProfileDirectory(require("./helpers/model-profile-config.cjs")());
});

function setup() {
  const draft = {};
  const env = require("./helpers/frontend-context.cjs")({
    draft, currentProfile: () => "krea2", singleWorkbenchActive: () => false,
    modelProfileDirectory, document: { getElementById: () => null },
  });
  vm.runInContext(source, env);
  return {env, draft, view: vm.runInContext("kreaCastView", env)};
}
test("single motif insertion removes slots, keeps sentence punctuation and preserves prose paragraphs", () => {
  const {env} = setup();
  assert.equal(env.singleKreaMotifText("A lake.\n\nThe sun rises."), "A lake.\n\nThe sun rises.");
  assert.equal(env.singleKreaMotifText("{{cast}}\n\nA lake at {{aspect}} dusk.\n\nThe sun rises."), "A lake at dusk.\n\nThe sun rises.");
  assert.equal(env.singleKreaMotifText("A lake {{name}}."), "A lake.");
  assert.equal(env.singleKreaMotifText("{{cast}}\n\n{{outfit:upper}}!"), "");
  assert.equal(env.singleKreaMotifText("{{character}}看见{{name}}。"), "看见。");
});
test("fixed motif drafts migrate once and keep explicitly cleared composition text", () => {
  const {env} = setup();
  const original = "Afternoon light.\n\n{{cast}}";
  const old = env.kreaCastSettings({motif_fixed: original});
  assert.equal(old.motif_fixed, original);
  assert.equal(old.motif_composition_fixed, original);
  assert.equal(old.motif_composition_version, 1);
  const cleared = env.kreaCastSettings({...old, motif_composition_fixed: "", motif_composition_version: 2});
  assert.equal(cleared.motif_composition_fixed, "");
  assert.equal(cleared.motif_fixed, original);
  assert.equal(env.kreaCastSettings({motif_fixed: "A quiet library."}).motif_composition_fixed, "");
});
test("Krea random drafts upgrade to three cards and keep independent candidate selections", () => {
  const {env} = setup();
  const defaults = env.kreaCastSettings({enabled: false});
  assert.equal(defaults.enabled, true);
  assert.equal(defaults.version, 2);
  for (const axis of ["character", "clothing", "motif"]) assert.equal(defaults[axis + "_mode"], "pool");
  assert.equal(defaults.strip_character_clothing, true);
  assert.equal(env.kreaCastSettings({enabled: true, outfit_mode: "original"}).clothing_mode, "off");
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
test("fresh cards use local replacement, historical defaults and explicit choices remain distinguishable", () => {
  const {env} = setup();
  assert.equal(env.kreaCastSettings().wardrobe_mode, "partial");
  for (const [legacy, expected] of [[{}, "replace"], [{strip_character_clothing:true}, "replace"], [{strip_character_clothing:false}, "overlay"]]) {
    assert.equal(env.kreaWardrobeMode(env.kreaCastSettings(legacy)), expected);
  }
  for (const value of [{version:99}, {outfit_mode:"future"}, {strip_character_clothing:"false"}, {wardrobe_mode:null},
    {wardrobe_mode:"overlay", strip_character_clothing:true}]) assert.throws(() => env.kreaCastSettings(value), /换装/);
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
test("motif folders keep their paths and count each descendant record once", () => {
  const {env} = setup();
  const library = {
    groups: [
      {id: "sun", name: "晨曦光"}, {id: "snow", name: "白垩光", parentId: null},
      {id: "sun-stage", name: "舞台", parentId: "sun"}, {id: "snow-stage", name: "舞台", parentId: "snow"},
      {id: "lights", name: "灯光", parentId: "sun-stage"},
    ],
    items: [
      {id: "one", group_ids: ["sun-stage", "lights"]}, {id: "two", group_ids: ["sun"]},
      {id: "three", group_ids: ["snow-stage"]}, {id: "free", group_ids: []},
    ],
  };
  const folders = env.kreaMotifFolders(library);
  assert.deepEqual(Array.from(folders.roots, n => n.count), [2, 1]);
  assert.deepEqual(Array.from(folders.itemFolders.get("one")), ["sun", "sun-stage", "lights"]);
  assert.deepEqual(Array.from(folders.itemFolders.get("free")), []);
  assert.equal(folders.byId.get("lights").label, "晨曦光 / 舞台 / 灯光");
  assert.equal(folders.byId.get("snow-stage").label, "白垩光 / 舞台");
  assert.equal(folders.byId.get("sun-stage").count, 1);
});
test("motif page and matching exclusions keep the remaining dynamic library and distinguish all three counts", () => {
  const {env} = setup();
  const items = Array.from({length: 35}, (_, i) => ({
    id: String(i), title: "Station " + i, text: "{{cast}}", favorite: i !== 34, group_ids: ["child"],
  }));
  items.push({id: "outside", title: "Harbor", text: "Sea", favorite: true, group_ids: []});
  const library = {items, groups: [{id: "parent", name: "Places"}, {id: "child", parentId: "parent", name: "Stations"}]};
  const folders = env.kreaMotifFolders(library);
  const selection = {mode: "all", ids: [], excluded_ids: ["0", "old"]};
  const filters = {query: "station", group: "parent", favoritesOnly: true, selectedOnly: false, page: 1};
  const results = () => env.kreaMotifResults(library, folders, selection, filters);
  const first = results();
  assert.deepEqual([first.matches.length, first.selectedMatches.length, first.selectedTotal], [34, 33, 35]);
  assert.equal(env.setPoolItemsSelected(selection, first.selectedPage, false), 31);
  assert.equal(env.setPoolItemsSelected(selection, first.selectedPage, false), 0);
  const remaining = results();
  assert.deepEqual(raw(remaining.selectedMatches), ["32", "33"]);
  assert.equal(env.setPoolItemsSelected(selection, remaining.selectedMatches, false), 2);
  assert.deepEqual([selection.mode, results().selectedTotal], ["all", 2]);
  assert.ok(selection.excluded_ids.includes("old"));
  assert.ok(results().included("outside") && results().included("34") && results().included("future"));
});
test("selected-only motif paging clamps after the last page is removed and ignores stale included IDs", () => {
  const {env} = setup();
  const items = Array.from({length: 35}, (_, i) => ({id: String(i), title: "Station", group_ids: []}));
  const library = {items, groups: []};
  const folders = env.kreaMotifFolders(library);
  const selection = {mode: "include", ids: [...items.map(item => item.id), "stale"], excluded_ids: ["0"]};
  const filters = {query: "", group: "", selectedOnly: true, favoritesOnly: false, page: 2};
  const results = () => env.kreaMotifResults(library, folders, selection, filters);
  const last = results();
  assert.deepEqual([last.pages, last.page, last.selectedTotal], [2, 2, 34]);
  assert.deepEqual(raw(last.selectedPage), ["33", "34"]);
  env.setPoolItemsSelected(selection, last.selectedPage, false);
  const previous = results();
  assert.deepEqual([previous.pages, previous.page, previous.matches.length, previous.selectedTotal], [1, 1, 32, 32]);
  env.setPoolItemsSelected(selection, previous.selectedMatches, false);
  const empty = results();
  assert.deepEqual([empty.pages, empty.page, empty.selectedMatches.length, empty.selectedTotal], [1, 1, 0, 0]);
  assert.deepEqual(raw(selection.ids), ["0", "stale"]);
});
test("generation readiness uses eligible distinct people and allows repeated outfits and motif reuse", () => {
  const {env, draft, view} = setup();
  draft.krea_cast = env.kreaCastSettings({enabled: true, people_count: 6});
  view.library = {items: [{id: "station", text: "An empty station.", composition_text: "{{cast}} at the station."}]};
  const count = (section, value) => view.totals.set(env.kreaCastPoolKey(section, draft.krea_cast[section + "_pool"]), {count: value});
  count("character", 5);
  count("clothing", 1);
  assert.match(env.kreaCastIssue(), /6.*5/);
  count("character", 6);
  assert.equal(env.kreaCastIssue(), "");
  count("clothing", 0);
  assert.match(env.kreaCastIssue(), /服装/);
  draft.krea_cast.clothing_mode = "off";
  assert.equal(env.kreaCastIssue(), "");
  draft.krea_cast.motif_pool.mode = "include";
  draft.krea_cast.motif_pool.ids = ["station"];
  draft.krea_cast.motif_pool.excluded_ids = ["station"];
  assert.equal(env.kreaCastCount("motif"), 0);
  assert.match(env.kreaCastIssue(), /母题/);
  draft.krea_cast.people_count = 0;
  assert.match(env.kreaCastIssue(), /整数/);
});
test("fixed rows bind in order and disabled axes never need live catalog data", () => {
  const {env, draft, view} = setup();
  view.loadError = "库不可读";
  draft.krea_cast = env.kreaCastSettings({character_mode: "fixed", clothing_mode: "fixed", motif_mode: "off",
    character_fixed: "林禾\n\n  \n刘晴\n顾青", clothing_fixed: "灰西装"});
  assert.equal(env.kreaCastPeople(draft.krea_cast), 3);
  assert.equal(env.kreaCastIssue(), "");
  draft.krea_cast.clothing_fixed = "灰西装\n蓝衬衫";
  assert.match(env.kreaCastIssue(), /3 行/);
  draft.krea_cast.clothing_fixed += "\n青夹克";
  assert.equal(env.kreaCastIssue(), "");
  draft.krea_cast.character_mode = "off";
  assert.match(env.kreaCastIssue(), /开启人物或母题/);
  draft.krea_cast.motif_mode = "fixed";
  draft.krea_cast.motif_fixed = "{{cast}} {{aspect}}";
  assert.match(env.kreaCastIssue(), /独立生成/);
  draft.krea_cast.motif_fixed = "林荫道。\n\n{{cast}} {{aspect}}";
  assert.equal(env.kreaCastIssue(), "");
  draft.krea_cast.motif_fixed = "灯塔。{{cast}} {{outfit}}";
  assert.match(env.kreaCastIssue(), /不能.*混用/);
  draft.krea_cast.motif_fixed = "灯塔。{{other}}";
  assert.match(env.kreaCastIssue(), /未知/);
  draft.krea_cast.motif_fixed = "灯塔。{{cast}} {{cast}}";
  assert.match(env.kreaCastIssue(), /一次/);
});

test("personal folders are independent from same-name source folders and never change candidate scope", () => {
  const {env} = setup();
  const library = {
    groups: [{id: "source", name: "Summer"}],
    folders: [{id: "mine", name: "Summer"}, {id: "child", parentId: "mine", name: "Lake"}],
    items: [
      {id: "both", title: "Lake", text: "Water", favorite: true, group_ids: ["source"], folder_ids: ["child"]},
      {id: "source-only", title: "Bay", text: "Blue", favorite: true, group_ids: ["source"], folder_ids: []},
      {id: "folder-only", title: "Sand", text: "Coast", favorite: true, group_ids: [], folder_ids: ["mine"]},
    ],
  };
  const source = env.kreaMotifFolders(library), personal = env.kreaMotifFolders(library, true);
  assert.equal(source.byId.has("mine"), false);
  assert.equal(personal.byId.has("source"), false);
  assert.equal(personal.byId.get("child").label, "Summer / Lake");
  for (const selection of [
    {mode: "all", ids: [], excluded_ids: ["source-only", "unknown"]},
    {mode: "include", ids: ["both", "folder-only", "unknown"], excluded_ids: []},
  ]) {
    const before = raw(selection);
    const ids = filters => {
      const result = env.kreaMotifResults(library, source, selection, {page: 1, ...filters});
      assert.equal(result.selectedTotal, 2);
      return raw(result.matches.map(item => item.id));
    };
    assert.deepEqual(ids({folder: "mine"}), ["both", "folder-only"]);
    assert.deepEqual(ids({folder: "mine", group: "source"}), ["both"]);
    assert.deepEqual(ids({group: "source"}), ["both", "source-only"]);
    assert.deepEqual(ids({selectedOnly: true}), ["both", "folder-only"]);
    assert.deepEqual(selection, before);
  }
});
