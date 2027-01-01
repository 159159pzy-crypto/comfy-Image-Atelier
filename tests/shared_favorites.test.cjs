const createFrontendContext = require('./helpers/frontend-context.cjs');
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../static/shared-favorites.js"), "utf8");
const app = fs.readFileSync(path.join(__dirname, "../static/app.js"), "utf8");
const plain = value => JSON.parse(JSON.stringify(value));
function context(extra = {}) {
  let profile = "anima", persists = 0;
  const elements = {}, messages = [];
  const sandbox = createFrontendContext({
    console, URLSearchParams, setTimeout, clearTimeout, structuredClone,
    SECTIONS: ["character", "clothing", "pose", "background", "pool-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],
    SECTION_META: { character: { label: "角色" }, pose: { label: "姿势" } },
    currentProfile: () => profile, schedulePersist: () => persists++, toast: message => messages.push(message),
    Event: class { constructor(type, options) { this.type = type; Object.assign(this, options); } },
    document: { getElementById: id => elements[id] ||= { value: "", textContent: "", hidden: false }, querySelectorAll: () => [], contains: () => true },
    localStorage: { setItem() {} }, ...extra,
  });
  vm.runInContext(source, sandbox);
  vm.runInContext('for (const section of SECTIONS) sharedFavoritesState.reconciled.set(`anima:${section}`, true);', sandbox);
  return { ctx: sandbox, elements, messages, persists: () => persists, profile: value => profile = value, run: code => vm.runInContext(code, sandbox) };
}
function appFunction(name) {
  let start = app.indexOf(`function ${name}(`);
  if (app.slice(start - 6, start) === "async ") start -= 6;
  return app.slice(start, app.indexOf("\n}", start) + 2);
}
test("selected text wins over full field and whitespace-only content is rejected", () => {
  const { ctx } = context();
  assert.equal(ctx.sharedFavoriteSource({ value: "red, blue sky, green", selectionStart: 5, selectionEnd: 13 }), "blue sky");
  assert.equal(ctx.sharedFavoriteSource({ value: "  full prompt  ", selectionStart: 2, selectionEnd: 2 }), "full prompt");
  assert.equal(ctx.sharedFavoriteSource({ value: "  ", selectionStart: 0, selectionEnd: 0 }), "");
});
test("unvisited workbenches default to main single prompt or random extra prompt", () => {
  const { ctx, elements } = context();
  elements.single_positive_prompt = { value: "single" }; elements.extra_prompt = { value: "random" };
  assert.equal(ctx.sharedFavoriteTarget("single"), elements.single_positive_prompt);
  assert.equal(ctx.sharedFavoriteTarget("random"), elements.extra_prompt);
});
test("favorites URLs always carry the explicit model including group deletion queries", () => {
  const { ctx } = context();
  assert.equal(ctx.sharedFavoriteUrl("pose", "/text", "anima"), "/api/favorites/pose/text?model_profile=anima");
  assert.equal(ctx.sharedFavoriteUrl("pose", "/groups/id?deleteItems=false", "anima"), "/api/favorites/pose/groups/id?deleteItems=false&model_profile=anima");
});
test("saving a favorite sends title subtitle text and groups without selecting a random candidate", async () => {
  const calls = [];
  const { ctx, elements, run } = context({ request: async (url, options) => calls.push({ url, body: JSON.parse(options.body) }) });
  Object.assign(elements, {
    sharedFavoriteText: { value: "  blue sky  " }, sharedFavoriteName: { value: "Sky" }, sharedFavoriteSubtitle: { value: "  Clear weather  " },
    sharedFavoriteDialog: { close() {} },
  });
  ctx.document.querySelectorAll = () => [{ value: "default" }];
  run('sharedFavoritesState.editor={profile:"anima",section:"background",data:{groups:[]},busy:false}; sharedFavoriteValidate=()=>{}');
  await ctx.sharedFavoriteSave({ preventDefault() {} });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "/api/favorites/background/text?model_profile=anima");
  assert.deepEqual(calls[0].body, { title: "Sky", subtitle: "Clear weather", text: "blue sky", groupIds: ["default"] });
  assert.equal(run("sharedFavoritesState.editor"), null);
});
test("Krea and MOSS save selected text in the motif library even without a group", async () => {
  for (const model of ["krea2", "moss_image"]) {
    const calls = [], changes = [];
    const { ctx, elements, run, profile } = context({
      singleWorkbenchActive: () => true,
      request: async (path, options) => { calls.push([path, JSON.parse(options.body)]); return { id: "saved" }; },
    });
    profile(model);
    elements.mossFavoriteSource = { value: "motif" };
    elements.sharedFavoriteText = { value: " A new scene. " };
    elements.sharedFavoriteName = { value: "Scene" };
    ctx.sharedFavoritesChanged = change => changes.push(plain(change));
    run('sharedFavoritesState.editor={profile:"krea2",section:"motif",data:{groups:[]},busy:false}; sharedFavoriteValidate=()=>{}');
    await ctx.sharedFavoriteSave({ preventDefault() {} });
    assert.deepEqual(calls, [["/api/krea-motifs/favorite-text", { title: "Scene", text: " A new scene. ", folder_ids: [] }]]);
    assert.deepEqual(changes, [{ model_profile: "krea2", section: "motif", updatedItemIds: ["saved"] }]);
  }
});
test("AI metadata follows full source text but never a partial selection", () => {
  const calls = [];
  const target = { id: "rewriteResult", value: "Golden sunset", selectionStart: 0, selectionEnd: 0 };
  const { ctx, run } = context({ promptPoolMetadataForText: (...args) => { calls.push(args); return { title: "Sunset", subtitle: "Warm sky", prompt: target.value }; } });
  ctx.target = target; run('sharedFavoritesState.saveTargets.single = target');
  assert.equal(ctx.sharedFavoriteCapturedSource("single").metadata.title, "Sunset");
  target.selectionEnd = 6;
  assert.equal(ctx.sharedFavoriteCapturedSource("single").text, "Golden");
  assert.equal(ctx.sharedFavoriteCapturedSource("single").metadata, null);
  assert.equal(calls.length, 1);
  target.selectionEnd = target.value.length;
  assert.equal(ctx.sharedFavoriteCapturedSource("single").metadata.title, "Sunset");
  assert.equal(calls[1][2], target);
});

test("creating a personal motif folder uses its own directory and blocks save until the folder is selected", async () => {
  const calls = [], renders = [];
  let finish;
  const { ctx, elements, profile, run } = context({ request: async (path, options) => {
    calls.push([path, options?.method || "GET"]);
    return options ? new Promise(resolve => finish = resolve) : { folders: [] };
  } });
  profile("krea2");
  elements.sharedFavoriteGroups = { replaceChildren() {} };
  elements.sharedFavoriteNewGroup = { value: "Scenes" };
  ctx.sharedFavoriteValidate = () => {};
  ctx.sharedFavoriteRenderChecks = (groups, selected) => renders.push([plain(groups), plain(selected)]);
  ctx.sharedFavoritesChanged = () => {};
  const editor = run('sharedFavoritesState.editor={profile:"krea2",section:"motif",request:0,busy:false}');
  await ctx.sharedFavoriteEditorGroups(editor);
  const creating = ctx.sharedFavoriteCreateGroup();
  await ctx.sharedFavoriteSave({ preventDefault() {} });
  await ctx.sharedFavoriteCreateGroup();
  const group = { id: "g", name: "Scenes", parentId: null };
  finish(group); await creating;
  assert.deepEqual(calls, [["/api/krea-motifs/folders", "GET"], ["/api/krea-motifs/folders", "POST"]]);
  assert.deepEqual(renders, [[[], []], [[group], ["g"]]]);
  assert.equal(editor.groupBusy, false);
});

test("motif favorites and groups use motif storage protection, then release it for Anima", () => {
  let checks = 0;
  const { ctx, elements, run } = context({ protectStorageControls: () => checks++ });
  function guarded() {
    return { attrs: {}, toggleAttribute(name, enabled) { if (enabled) this.attrs[name] = ""; else delete this.attrs[name]; },
      setAttribute(name, value) { this.attrs[name] = value; }, removeAttribute(name) { delete this.attrs[name]; } };
  }
  elements.sharedFavoriteSave = guarded(); elements.sharedFavoriteCreateGroup = guarded();
  elements.sharedFavoriteText = { value: "Scene" };
  elements.sharedFavoriteName = { value: "Title" };
  run('sharedFavoritesState.editor={profile:"krea2",section:"motif",data:{groups:[]},busy:false}');
  ctx.sharedFavoriteValidate();
  assert.equal(elements.sharedFavoriteSave.attrs["data-storage-write"], "krea_motifs");
  assert.equal(elements.sharedFavoriteCreateGroup.attrs["data-storage-write"], "krea_motifs");
  assert.ok(!("data-favorite-extension-write" in elements.sharedFavoriteSave.attrs));
  run('sharedFavoritesState.editor.profile="anima"; sharedFavoritesState.editor.section="pose"');
  ctx.sharedFavoriteValidate();
  assert.ok(!("data-storage-write" in elements.sharedFavoriteSave.attrs));
  assert.ok("data-favorite-custom-write" in elements.sharedFavoriteSave.attrs);
  assert.equal(checks, 2);
});

test("request wrapper scopes legacy favorites writes and broadcasts original model/section", async () => {
  const calls = [], notices = [];
  const { ctx, run } = context({
    fetch: async (url, options) => { calls.push({ url, options }); return { ok: true, json: async () => ({ model_profile: "anima" }) }; },
    singleWorkbenchFavoritesChanged: message => notices.push(plain(message)),
  });
  const start = app.indexOf("async function request(path, options = {})");
  const end = app.indexOf("\n}", start) + 2;
  run(app.slice(start, end));
  await ctx.request("/api/favorites/pose/item", { method: "PUT", body: "{}" });
  assert.equal(calls[0].url, "/api/favorites/pose/item?model_profile=anima");
  assert.deepEqual(notices, [{ model_profile: "anima", section: "pose" }]);
});
test("editor group requests reject responses from its previous category", async () => {
  const pending = [], rendered = [];
  const { ctx, elements, run } = context({ request: url => new Promise(resolve => pending.push({ url, resolve })) });
  elements.sharedFavoriteGroups = { replaceChildren() {} };
  ctx.rendered = rendered;
  run('sharedFavoritesState.editor={profile:"anima",section:"pose",request:0}; sharedFavoriteRenderChecks=(groups)=>rendered.push(groups); sharedFavoriteValidate=()=>{}');
  const editor = run("sharedFavoritesState.editor");
  const pose = ctx.sharedFavoriteEditorGroups(editor); editor.section = "pool-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
  const custom = ctx.sharedFavoriteEditorGroups(editor);
  pending[1].resolve({ groups: [{ id: "current" }] }); await custom;
  pending[0].resolve({ groups: [{ id: "stale" }] }); await pose;
  assert.deepEqual(plain(rendered), [[{ id: "current" }]]);
});
test("partial save failures leave editor and text available for idempotent retry", async () => {
  const { ctx, elements, run } = context({ request: async () => { throw new Error("提示词已保存，收藏待重试"); } });
  elements.sharedFavoriteText = { value: "sunset" }; elements.sharedFavoriteName = { value: "Sunset" }; elements.sharedFavoriteSubtitle = { value: "Evening" };
  ctx.document.querySelectorAll = () => [{ value: "default" }];
  run('sharedFavoritesState.editor={profile:"anima",section:"pose",data:{groups:[]},busy:false}; sharedFavoriteValidate=()=>{}');
  await ctx.sharedFavoriteSave({ preventDefault() {} });
  assert.equal(elements.sharedFavoriteError.textContent, "提示词已保存，收藏待重试");
  assert.equal(elements.sharedFavoriteText.value, "sunset");
  assert.equal(run("sharedFavoritesState.editor.busy"), false);
});
test("completed mutation after switching profiles only broadcasts to the original model", async () => {
  let resolve; const notices = [];
  const { ctx, profile, run } = context({
    fetch: () => new Promise(done => resolve = done),
    singleWorkbenchFavoritesChanged: message => notices.push(plain(message)),
  });
  run(appFunction("request"));
  const pending = ctx.request("/api/favorites/pose/item", { method: "PUT", body: "{}" });
  profile("krea2"); resolve({ ok: true, json: async () => ({ items: ["anima"] }) });
  await assert.rejects(pending, /原模型完成/);
  assert.deepEqual(notices, [{ model_profile: "anima", section: "pose" }]);
});
test("artist favorites use the artist library without a duplicate fixed-artist panel", () => {
  const html = fs.readFileSync(path.join(__dirname, "../static/index.html"), "utf8");
  const library = fs.readFileSync(path.join(__dirname, "../static/artist-library.js"), "utf8");
  assert.match(html, /id="openArtistLibrary"/);
  assert.match(html, /id="artistFavoriteStaged"/);
  assert.doesNotMatch(html, /artist-favorites-section|artistDialog|artistFavoriteList/);
  assert.match(library, /artistFavoriteStaged/);
  assert.match(library, /artistUnfavoriteStaged/);
});
test("bulk favorite completion for an old category does not replace the active category data", async () => {
  let resolve;
  const { ctx, run } = context({
    ui: { favoriteSelectionGroups: { querySelectorAll: () => [{ value: "default" }] }, confirmFavoriteSelection: {} },
    activeSection: "pose", draft: { pools: { pose: { mode: "include", ids: ["p"] } } },
    favoritesData: { items: ["current"] }, request: () => new Promise(done => resolve = done),
  });
  run(appFunction("saveFavoriteSelection"));
  const pending = ctx.saveFavoriteSelection({ preventDefault() {} });
  ctx.activeSection = "pool-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"; resolve({ items: ["stale"] }); await pending;
  assert.deepEqual(ctx.favoritesData.items, ["current"]);
});

test("source deletion invalidates pending readers and prunes every saved draft only in its owning model", () => {
  const notices = [], timers = [];
  const pool = () => ({ mode: "all", ids: ["gone", "keep"], excluded_ids: ["gone", "other"] });
  const { ctx, run, persists } = context({
    ui: { poolGrid: {} }, activeSection: "pose", draft: { pools: { pose: pool() }, fixed: { pose: "unchanged" }, modes: { pose: "fixed" } },
    profileDrafts: { anima: { pools: { pose: pool() } }, krea2: { krea_cast: { motif_pool: pool() } } },
    singleWorkbenchState: { drafts: { random: { anima: { settings: { pools: { pose: pool() } }, profileDrafts: { anima: { pools: { pose: pool() } } } } }, single: {} } },
    poolRequest: 1, favoritesRequest: 1, customGroupsRequest: 1, poolSelectionOperation: {}, poolResultContext: "old",
    favoritesData: { items: ["old"] }, favoritesAvailable: true, poolSelectionStats: new Map([["pose", {}]]), poseItemCache: new Map([["gone", {}], ["keep", {}]]),
    setTimeout: fn => { timers.push(fn); return timers.length; }, clearTimeout() {},
    localStorage: { setItem: (key, value) => notices.push(JSON.parse(value)) },
  });
  run('sharedFavoritesView().section="pose"; sharedFavoritesState.ready=true');
  ctx.poolSourceChanged({ model_profile: "anima", section: "pose", deletedItemIds: ["gone"], updatedItemIds: ["keep"] });
  assert.deepEqual(plain(ctx.draft.pools.pose), { mode: "all", ids: ["keep"], excluded_ids: ["other"] });
  assert.deepEqual(plain(ctx.profileDrafts.anima.pools.pose.ids), ["keep"]);
  assert.deepEqual(plain(ctx.singleWorkbenchState.drafts.random.anima.settings.pools.pose.ids), ["keep"]);
  assert.deepEqual(plain(ctx.singleWorkbenchState.drafts.random.anima.profileDrafts.anima.pools.pose.ids), ["keep"]);
  assert.deepEqual(plain(ctx.profileDrafts.krea2.krea_cast.motif_pool), pool());
  assert.equal(ctx.draft.fixed.pose, "unchanged"); assert.equal(ctx.draft.modes.pose, "fixed");
  assert.equal(ctx.poolRequest, 2); assert.equal(ctx.favoritesRequest, 2); assert.equal(ctx.customGroupsRequest, 2);
  assert.equal(ctx.poolSelectionOperation, null); assert.equal(ctx.poolResultContext, ""); assert.equal(ctx.ui.poolGrid.inert, true);
  assert.equal(ctx.poseItemCache.size, 0); assert.equal(ctx.poolSelectionStats.size, 0);
  assert.equal(notices.length, 1); assert.deepEqual(notices[0].deletedItemIds, ["gone"]); assert.equal(timers.length, 1); assert.equal(persists(), 1);
});

test("cross-tab notifications refresh the active source without rebroadcasting or changing prompt text", () => {
  const writes = [], timers = [];
  const { ctx, run } = context({
    localStorage: { setItem: (...args) => writes.push(args) }, setTimeout: fn => timers.push(fn),
    ui: { poolGrid: {} }, poolRequest: 8,
  });
  ctx.target = { value: "my own text" };
  run('sharedFavoritesState.ready=true; sharedFavoritesState.targets.single=target');
  ctx.sharedFavoritesChanged({ model_profile: "anima", section: "pose" }, false);
  assert.equal(ctx.target.value, "my own text");
  assert.equal(ctx.poolRequest, 9);
  assert.equal(timers.length, 1);
  assert.equal(writes.length, 0);
});

test("first-open reconciliation runs once per model and section and never emits a broadcast loop", async () => {
  const calls = [], notices = [];
  const { ctx, run } = context({ request: async (url, options) => { calls.push({ url, options }); return { model_profile: "anima", section: "pose", updatedItemIds: ["p"], deletedItemIds: [], favoritesSync: { state: "complete", updatedCount: 1, deletedCount: 0 } }; }, localStorage: { setItem: (...args) => notices.push(args) } });
  run("sharedFavoritesState.reconciled.clear()");
  await Promise.all([ctx.ensurePoolReconciled("anima", "pose"), ctx.ensurePoolReconciled("anima", "pose")]);
  await ctx.ensurePoolReconciled("anima", "pose");
  assert.equal(calls.length, 1); assert.equal(calls[0].url, "/api/favorites/pose/reconcile?model_profile=anima"); assert.equal(calls[0].options.method, "POST");
  assert.equal(notices.length, 0);
});

test("read refresh failures expose a read-only retry without replaying a mutation", async () => {
  let reads = 0, writes = 0;
  const { ctx, elements, run, profile } = context({ request: async () => { writes++; }, loadKreaMotifs: async () => { if (++reads === 1) throw new Error("offline"); } });
  profile("krea2");
  run('sharedFavoritesState.ready=true; sharedFavoritesState.profile="krea2"');
  await ctx.refreshPoolLifecycle();
  assert.equal(run("sharedFavoritesState.refreshFailed"), true); assert.equal(elements.poolRefreshNotice.hidden, false);
  await ctx.refreshPoolLifecycle();
  assert.equal(elements.poolRefreshNotice.hidden, true); assert.equal(reads, 2); assert.equal(writes, 0);
});

test("motif refresh has no favorite reconciliation writes", async () => {
  const calls = [];
  const { ctx, run, profile } = context({
    request: async (url, options) => { calls.push({ url, method: options?.method || "GET" }); return { items: [], groups: [] }; },
    loadKreaMotifs: async () => calls.push({ method: "GET" }),
  });
  profile("krea2");
  run('sharedFavoritesState.ready=true; sharedFavoritesState.profile="krea2"; sharedFavoritesState.reconciled.clear()');
  await ctx.refreshPoolLifecycle(); await ctx.refreshPoolLifecycle();
  assert.deepEqual(calls.map(call => call.method), ["GET", "GET"]);
  await ctx.ensurePoolReconciled("krea2", "motif");
  assert.deepEqual(calls.map(call => call.method), ["GET", "GET"]);
});

test("partly committed saves preserve editor text and report recovery without automatically repeating writes", async () => {
  let writes = 0;
  const error = Object.assign(new Error("收藏存储不可写"), { payload: { source_committed: true, recovery_required: true, updatedItemIds: ["source"] } });
  const { ctx, elements, run } = context({ request: async () => { writes++; throw error; } });
  elements.sharedFavoriteText = { value: "sunset" }; elements.sharedFavoriteName = { value: "Sunset" }; elements.sharedFavoriteSubtitle = { value: "Evening" };
  ctx.document.querySelectorAll = () => [{ value: "default" }];
  run('sharedFavoritesState.editor={profile:"anima",section:"pose",data:{groups:[]},busy:false}; sharedFavoriteValidate=()=>{}');
  await ctx.sharedFavoriteSave({ preventDefault() {} });
  assert.match(elements.sharedFavoriteError.textContent, /源词条已提交/); assert.match(elements.sharedFavoriteError.textContent, /不要重复提交/); assert.match(elements.sharedFavoriteError.textContent, /恢复存储/);
  assert.equal(elements.sharedFavoriteText.value, "sunset"); assert.ok(run("sharedFavoritesState.editor")); assert.equal(writes, 1);
});

test("Anima source cards cancel all linked favorites by source ID while adding remains item-ID based", async () => {
  for (const section of ["character", "clothing", "pose", "background", "pool-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]) {
    const calls = [];
    const { ctx, run } = context({
      activeSection: section, favoritesData: {}, favoritesAvailable: true,
      requestFavorites: async (url, options) => { calls.push({ url, body: JSON.parse(options.body) }); return { items: [], groups: [] }; },
      reconcileFavoriteCollection: () => false, currentView: () => ({ filters: { collection: "" } }),
      renderPoolItems() {}, renderPoolSidebar() {}, loadPool: async () => {},
    });
    run(appFunction("toggleFavorite"));
    await ctx.toggleFavorite({ id: "source", favorite_ids: ["alias-one", "alias-two"] }, false);
    await ctx.toggleFavorite({ id: "source" }, true);
    assert.equal(calls.length, 2); assert.equal(calls[0].url, `/api/favorites/${section}/item`);
    assert.deepEqual(calls[0].body, { source_item_id: "source", favorite: false });
    assert.deepEqual(calls[1].body, { id: "source", favorite: true });
  }
});

test("the favorite editor opened from an Anima source card removes all source associations in one request", async () => {
  const calls = [];
  const { ctx, run } = context({
    activeSection: "pose", editingFavoriteItem: { id: "source", favorite_ids: ["alias-one", "alias-two"] }, favoritesData: {},
    ui: { favoriteDialog: {} }, requestFavorites: async (url, options) => { calls.push({ url, body: JSON.parse(options.body) }); return { items: [], groups: [] }; },
    reconcileFavoriteCollection: () => false, loadPool: async () => {},
  });
  ctx.motionDialog = () => {}; run(appFunction("removeFavorite")); await ctx.removeFavorite();
  assert.equal(calls.length, 1); assert.deepEqual(calls[0].body, { source_item_id: "source", favorite: false });
});

test("Anima item deletion sends one write, preserves a newer editor, and refreshes through the lifecycle only", async () => {
  let resolve; const calls = [], notices = [], dialogs = [];
  const { ctx, run } = context({
    activeSection: "pose", editingCustom: { id: "source" }, customEditorSession: 1, customWriteBusy: false,
    confirm: () => true, request: (url, options) => { calls.push({ url, options }); return new Promise(done => resolve = done); },
    ui: { customDialog: {} }, poolSourceChanged: value => notices.push(plain(value)),
  });
  ctx.poolSourceChanged = value => notices.push(plain(value));
  ctx.motionDialog = (...args) => dialogs.push(args); run(appFunction("deleteCustomItem"));
  const pending = ctx.deleteCustomItem(); await ctx.deleteCustomItem();
  assert.equal(calls.length, 1); assert.match(calls[0].url, /source\?model_profile=anima/);
  ctx.editingCustom = { id: "new-editor" }; ctx.customEditorSession++;
  resolve({ deleted: true, deletedItemIds: ["source"], favoritesSync: { state: "complete", deletedCount: 1 } }); await pending;
  assert.equal(notices.length, 1); assert.deepEqual(notices[0].deletedItemIds, ["source"]);
  assert.equal(dialogs.length, 0); assert.equal(ctx.customWriteBusy, false); assert.equal(ctx.editingCustom.id, "new-editor");
});

test("Anima failed item deletion keeps the editor and does not prune or broadcast success", async () => {
  const notices = [], dialogs = [];
  const { ctx, elements, run } = context({
    activeSection: "pose", editingCustom: { id: "source" }, customEditorSession: 1, customWriteBusy: false,
    confirm: () => true, request: async () => { throw Object.assign(new Error("收藏不可写"), { payload: { source_committed: false, recovery_required: true } }); },
    ui: { customDialog: {} }, poolSourceChanged: value => notices.push(value),
  });
  ctx.poolSourceChanged = value => notices.push(plain(value));
  ctx.motionDialog = (...args) => dialogs.push(args); run(appFunction("deleteCustomItem")); await ctx.deleteCustomItem();
  assert.equal(notices.length, 0); assert.equal(dialogs.length, 0); assert.equal(ctx.customWriteBusy, false);
  assert.match(elements.customMutationError.textContent, /更改未提交/); assert.match(elements.customMutationError.textContent, /恢复存储/);
});

test("Anima import overwrite broadcasts its source result without replaying writes for a list refresh", async () => {
  const calls = [], notices = [];
  const preview = { rows: [{ action: "overwrite", item: { id: "source" } }], context: { model_profile: "anima", section: "pose" } };
  const { ctx, run } = context({
    activeSection: "pose", importPreview: preview, ui: { commitImport: {}, importBundleName: { value: "Bundle" }, importDialog: {} },
    customImportCurrent: () => true, invalidateCustomImport() { ctx.importPreview = null; }, renderImportPreview() {}, clone: plain,
    selectedImportGroupIds: () => ["group"], request: async (url, options) => { calls.push({ url, body: JSON.parse(options.body) }); return { updatedItemIds: ["source"], deletedItemIds: [], bundleName: "Bundle", imported: 0, updated: 1, skipped: 0 }; },
    poolSourceChanged: value => notices.push(plain(value)),
  });
  ctx.poolSourceChanged = value => notices.push(plain(value));
  ctx.motionDialog = () => {}; run(appFunction("commitCustomImport")); await ctx.commitCustomImport();
  assert.equal(calls.length, 1); assert.equal(calls[0].url, "/api/custom-prompts/import"); assert.equal(calls[0].body.section, "pose");
  assert.deepEqual(notices[0].updatedItemIds, ["source"]); assert.equal(notices[0].model_profile, "anima");
});
