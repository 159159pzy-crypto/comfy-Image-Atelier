const test = require("node:test");
const assert = require("node:assert/strict");

let collectRandomLegacy, randomEntry, createRandomDraft;
test.before(async () => {
  ({collectRandomLegacy, randomEntry, createRandomDraft} = await import("../static/modules/random-drafts.mjs"));
});
const origin = {key: "anima-studio:workbenches:v1", version: 1, savedAt: "2025-02-03"};
const selection = ids => ({mode: "include", ids, excluded_ids: []});
function entry(id, ids, original, extra) {
  return {settings: {model_profile: id, workbench: "random", count: id === "anima" ? 7 : 3, extra_prompt: extra,
    ...(id === "moss_image" ? {prompt_source: "anima_tags"} : {}),
    ...(id !== "krea2" ? {pools: {character: selection(ids)}, random_character: false, fixed_character: ""} : {}),
    ...(id !== "anima" ? {krea_cast: {motif_fixed: original, strip_character_clothing: false}} : {})},
    profileDrafts: {[id]: {
      ...(id !== "krea2" ? {pools: {character: selection(ids)}, modes: {character: "off"},
        fixed: {character: "  untrimmed\n  "}, counts: {character: 2}} : {}),
      ...(id !== "anima" ? {krea_cast: {motif_fixed: original, strip_character_clothing: false}} : {})}},
    seed: "0", promptSeed: 0, samplingModes: {test: id}};
}

test("old slots choose explicit clears over a nonempty MOSS alternative without merging identities", () => {
  const slots = {moss_image: entry("moss_image", ["missing"], "From MOSS", "M"),
    krea2: entry("krea2", [], "", "K"), anima: entry("anima", [], "", "A")};
  const before = structuredClone(slots);
  const {primary, alternatives} = collectRandomLegacy(slots, origin);
  const saved = primary.settings;
  assert.deepEqual(saved.five.character.pool.ids, []);
  assert.equal(saved.five.character.mode, "off");
  assert.equal(saved.five.character.fixed, "  untrimmed\n  ");
  assert.equal(saved.cards.motif_fixed, "");
  assert.equal(saved.cards.strip_character_clothing, false);
  assert.equal(alternatives.length, 2);
  assert.deepEqual(alternatives.find(item => item.draft.settings.five).draft.settings.five.character.pool.ids, ["missing"]);
  assert.equal(alternatives.find(item => item.draft.settings.cards).draft.settings.cards.motif_fixed, "From MOSS");
  assert.equal(alternatives.every(item => item.origin.source.includes("moss_image")), true);
  for (const [id, value] of Object.entries(saved.profiles)) {
    assert.equal(Object.hasOwn(value, "profileDrafts"), false);
    assert.equal(Object.hasOwn(value.settings, "pools"), false);
    assert.equal(Object.hasOwn(value.settings, "krea_cast"), false);
    assert.equal(value.settings.extra_prompt, slots[id].settings.extra_prompt);
    assert.equal(value.samplingModes.test, id);
  }
  assert.deepEqual(slots, before);
});

test("nested inactive slots remain recoverable and a mode without an explicit source never clears another", () => {
  const moss = entry("moss_image", ["m"], "From MOSS", "M");
  moss.profileDrafts.anima = entry("anima", ["a"], "", "A").profileDrafts.anima;
  moss.profileDrafts.krea2 = entry("krea2", [], "From Krea", "K").profileDrafts.krea2;
  const result = collectRandomLegacy({moss_image: moss}, origin);
  assert.deepEqual(result.primary.settings.five.character.pool.ids, ["a"]);
  assert.equal(result.primary.settings.cards.motif_fixed, "From Krea");
  assert.equal(result.alternatives.length, 2);
  const only = collectRandomLegacy({krea2: entry("krea2", [], "  kept  ", "K")}, origin);
  assert.equal(Object.hasOwn(only.primary.settings, "five"), false);
  assert.equal(only.primary.settings.cards.motif_fixed, "  kept  ");
  assert.equal(collectRandomLegacy({}, origin).primary, undefined);
});

test("the random view projects one model without converting dormant text to a generation field", () => {
  const slots = {moss_image: entry("moss_image", ["m"], "From MOSS", "M"),
    krea2: entry("krea2", [], "From Krea", "K"), anima: entry("anima", ["a"], "", "A")};
  const {primary} = collectRandomLegacy(slots, origin);
  const projected = randomEntry(primary, "moss_image", slots.moss_image, "krea_cards");
  assert.deepEqual(projected.settings.pools.character.ids, ["a"]);
  assert.equal(projected.profileDrafts.moss_image.fixed.character, "  untrimmed\n  ");
  assert.equal(projected.settings.fixed_character, "");
  assert.equal(projected.settings.random_character, false);
  assert.equal(projected.settings.random_character_count, 2);
  assert.equal(projected.settings.prompt_source, "krea_cards");
  assert.equal(projected.settings.krea_cast.motif_fixed, "From Krea");
  assert.equal(projected.settings.extra_prompt, "M");
  projected.settings.pools.character.ids.pop();
  assert.deepEqual(primary.settings.five.character.pool.ids, ["a"]);
  assert.equal(randomEntry(primary, "moss_image", slots.moss_image).settings.prompt_source, "anima_tags");
  assert.equal(randomEntry(primary, "anima", slots.anima).settings.krea_cast, undefined);
});

test("baseline, view switching and identical re-rendering are not database edits", async () => {
  const posts = [];
  const store = {database_id:"db", revision:0, candidates:[], draft:null};
  const session = createRandomDraft({change:()=>{}, storage:()=>({}),
    request: async (path, options) => {
      assert.equal(path.startsWith("/api/drafts/random"), true);
      if (!options.body) return structuredClone(store);
      const body = JSON.parse(options.body);
      posts.push(body); store.revision++; store.draft = body.draft;
      return {...store, receipt:{operation:body.operation, outcome:"saved"}};
    }});
  await session.open({}, origin);
  const alpha = entry("anima", ["old"], "", "A");
  session.baseline("anima", alpha);
  session.edit("anima", alpha);
  const moss = entry("moss_image", [], "Other", "M");
  session.baseline("moss_image", moss);
  session.edit("moss_image", moss);
  assert.equal(posts.length, 0);
  const next = entry("moss_image", ["selected"], "Other", "  typed  ");
  session.edit("moss_image", next);
  await session.transport.settled();
  assert.equal(posts.length, 1);
  assert.deepEqual(posts[0].draft.settings.five.character.pool.ids, ["selected"]);
  assert.equal(posts[0].draft.settings.profiles.moss_image.settings.extra_prompt, "  typed  ");
  assert.equal(Object.hasOwn(posts[0].draft.settings, "cards"), false);
  assert.equal(posts[0].draft.settings.profiles.anima, undefined);
});

test("an initial read failure retains edits across profile switches and retries only those edits", async () => {
  let offline = true;
  const writes = [], saved = {database_id:"database", revision:4, candidates:[], draft:null};
  const editor = createRandomDraft({change:()=>{}, storage:()=>({}), request: async (path, options) => {
    if (offline) throw new Error("offline");
    if (!options.body) return {...saved};
    const command = JSON.parse(options.body);
    writes.push(command);
    return {...saved, draft:command.draft, revision:5, receipt:{operation:command.operation, outcome:"saved"}};
  }});
  await assert.rejects(editor.open({}, origin), /offline/);
  const first = entry("anima", ["north"], "", "A");
  editor.baseline("anima", first);
  editor.edit("anima", entry("anima", ["north"], "", "New"));
  editor.baseline("moss_image", entry("moss_image", [], "", "M"));
  assert.equal(editor.entry("anima", first).settings.extra_prompt, "New");
  offline = false;
  await editor.transport.refresh();
  assert.match(editor.transport.problem, /offline/);
  await editor.retry();
  assert.equal(writes.length, 1);
  assert.equal(writes[0].base, 0);
  assert.equal(writes[0].draft.settings.profiles.anima.settings.extra_prompt, "New");
  assert.equal(writes[0].draft.settings.profiles.moss_image, undefined);
});

test("a retry uses only the exact legacy revision imported from this open window as its edit base", async () => {
  for (const changed of ["none", "later revision", "other draft", "other origin"]) {
    const original = entry("anima", ["north"], "", "Before");
    const writes = [];
    let offline = true;
    const editor = createRandomDraft({change() {}, storage: () => ({}), request: async (path, options) => {
      if (offline) throw new Error("offline");
      const head = {database_id: "db", revision: 0, candidates: [], draft: null};
      if (!options.body) return head;
      const command = JSON.parse(options.body);
      writes.push(command);
      if (command.action === "import") {
        return {...head, revision:changed === "later revision" ? 2 : 1,
          draft:changed === "other draft" ? {settings:{}} : command.draft,
          receipt:{operation:command.operation, revision:1, outcome:changed === "other origin" ? "unchanged" : "imported"}};
      }
      return {...head, revision:3, draft:command.draft, receipt:{operation:command.operation, outcome:"saved"}};
    }});
    await assert.rejects(editor.open({anima: original}, origin), /offline/);
    editor.baseline("anima", original);
    editor.edit("anima", entry("anima", ["north"], "", "After"));
    offline = false;
    await editor.retry();
    assert.deepEqual(writes.map(item => item.action), ["import", "edit"]);
    assert.equal(writes[1].base, changed === "none" ? 1 : 0, changed);
  }
});

test("migration distinguishes a missing range from a saved empty range and isolates malformed nested snapshots", async () => {
  const {restoreDrafts} = await import("../static/modules/draft-recovery.mjs");
  const moss = entry("moss_image", ["m"], "From MOSS", "M");
  const input = {single:{}, random:{
    anima: {settings:{extra_prompt:"private only"}, profileDrafts:{krea2:{fixed:{character:7}}}},
    krea2: {settings:{extra_prompt:"other only"}}, moss_image:moss}};
  const result = await restoreDrafts(input, {profileId:key => key, migrate:structuredClone,
    normalize: async settings => ({pools:{character:selection([])}, krea_cast:{motif_fixed:""}, ...settings})});
  assert.deepEqual(result.drafts.random.anima.settings.pools.character.ids, []);
  assert.equal(result.issues.length, 1);
  assert.equal(result.drafts.random.anima.profileDrafts.krea2, undefined);
  const first = collectRandomLegacy(result.drafts.random, origin, result.randomSources);
  assert.deepEqual(first.primary.settings.five.character.pool.ids, ["m"]);
  assert.equal(first.primary.settings.cards.motif_fixed, "From MOSS");
  assert.equal(first.alternatives.length, 0);
  result.randomSources.anima.pools = {character:selection([])};
  const second = collectRandomLegacy(result.drafts.random, origin, result.randomSources);
  assert.deepEqual(second.primary.settings.five.character.pool.ids, []);
  assert.deepEqual(second.alternatives[0].draft.settings.five.character.pool.ids, ["m"]);
});

test("normalization is a local preview, never an edit or an alternate spelling of a dormant fixed choice", async () => {
  const writes = [];
  const session = createRandomDraft({change:()=>{}, storage:()=>({}), request:async (url, options) => {
    if (!options.body) return {database_id:"db", revision:0, candidates:[], draft:null};
    const cmd = JSON.parse(options.body);
    writes.push(cmd);
    return {database_id:"db", revision:writes.length, candidates:[], draft:cmd.draft, receipt:{operation:cmd.operation, outcome:"saved"}};
  }});
  await session.open({}, origin);
  const first = entry("anima", [], "", "Orange");
  first.profileDrafts.anima.fixed.character = "Raw";
  session.baseline("anima", first);
  const second = structuredClone(first);
  second.profileDrafts.anima.promptPreviews = {extra_prompt:{source:"Orange", display:"orange"},
    fixed_character:{source:"Raw", display:"raw"}};
  second.profileDrafts.anima.fixed.character = "raw";
  session.edit("anima", second);
  await session.transport.settled();
  assert.equal(writes.length, 0);
  const {primary} = collectRandomLegacy({anima:second}, origin);
  assert.equal(primary.settings.five.character.fixed, "Raw");
  assert.equal(primary.settings.profiles.anima.promptPreviews, undefined);
  assert.deepEqual(randomEntry(primary, "anima", second).profileDrafts.anima.promptPreviews, second.profileDrafts.anima.promptPreviews);
  primary.settings.profiles.anima.settings.extra_prompt = "orange";
  const changed = randomEntry(primary, "anima", second);
  assert.equal(changed.profileDrafts.anima.promptPreviews?.extra_prompt, undefined);
});

test("only an actual source deletion prunes both shared ranges, including when their editors are inactive", async () => {
  const writes = [], moss = entry("moss_image", ["deleted", "temporarily offline"], "M", "M");
  moss.profileDrafts.moss_image.krea_cast.character_pool = {mode:"all", ids:[], excluded_ids:["deleted", "retained"]};
  moss.profileDrafts.moss_image.krea_cast.motif_pool = selection(["deleted"]);
  const {primary} = collectRandomLegacy({moss_image:moss}, origin);
  const head = {database_id:"db", revision:1, candidates:[], draft:primary};
  const session = createRandomDraft({change:()=>{}, storage:()=>({}), request:async (url, options) => {
    if (!options.body) return structuredClone(head);
    const cmd = JSON.parse(options.body);
    writes.push(cmd);
    return {...head, revision:2, draft:cmd.draft, receipt:{operation:cmd.operation, outcome:"saved"}};
  }});
  await session.open({}, origin);
  session.baseline("moss_image", moss);
  session.removeCandidates("character", ["deleted"], true);
  await session.transport.settled();
  assert.equal(writes.length, 1);
  assert.deepEqual(writes[0].before, primary);
  const saved = writes[0].draft.settings;
  assert.deepEqual(saved.five.character.pool.ids, ["temporarily offline"]);
  assert.deepEqual(saved.cards.character_pool.excluded_ids, ["retained"]);
  assert.deepEqual(saved.cards.motif_pool.ids, ["deleted"]);
  session.removeCandidates("motif", ["deleted"], false);
  session.edit("moss_image", session.entry("moss_image", moss));
  await session.transport.settled();
  assert.equal(writes.length, 1);
  assert.deepEqual(session.document.settings.cards.motif_pool.ids, []);
});

test("one damaged editor does not disable the other independently stored profiles", async () => {
  const {restoreDrafts} = await import("../static/modules/draft-recovery.mjs");
  const current = entry("anima", ["saved"], "", "A");
  const broken = entry("moss_image", ["old"], "Old", "M");
  broken.seedMode = "future";
  const krea = entry("krea2", [], "saved", "K");
  krea.profileDrafts.krea2.krea_cast.motif_mode = "future";
  const raw = {random:{anima:current, moss_image:broken, krea2:krea}, single:{}};
  const before = structuredClone(raw);
  const result = await restoreDrafts(raw, {profileId:key => key, migrate:structuredClone, normalize:async settings => settings});
  assert.deepEqual(raw, before);
  assert.equal(result.issues.length, 2);
  assert.deepEqual(Object.keys(result.drafts.random), ["anima"]);
  const {primary, alternatives} = collectRandomLegacy(result.drafts.random, origin, result.randomSources);
  assert.deepEqual(primary.settings.five.character.pool.ids, ["saved"]);
  assert.equal(alternatives.length, 0);
});

test("legacy implicit all keeps the effective range and nested source-only editors remain recoverable", () => {
  const all = {mode:"all", ids:[], excluded_ids:[]};
  const normalized = {settings:{model_profile:"anima", workbench:"random", random_character:true, pools:{character:all}},
    profileDrafts:{krea2:{sourceSettings:{krea_cast:{motif_fixed:"kept text", strip_character_clothing:false}}}}};
  const result = collectRandomLegacy({anima:normalized}, origin, {anima:{random_character:true}});
  assert.deepEqual(result.primary.settings.five.character.pool, all);
  assert.equal(result.primary.settings.cards.motif_fixed, "kept text");
  assert.equal(result.primary.settings.cards.strip_character_clothing, false);
});
