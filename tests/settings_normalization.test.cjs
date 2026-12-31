const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const app = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
const single = fs.readFileSync(path.join(__dirname, '../static/single-workbench.js'), 'utf8');
const clone = value => JSON.parse(JSON.stringify(value));
let modules;
test.before(async () => { modules = await import('../static/modules/startup.mjs'); });
function install(ctx, name) {
  let start = app.indexOf(`function ${name}(`);
  if (app.slice(start - 6, start) === 'async ') start -= 6;
  vm.runInContext(app.slice(start, app.indexOf('\n}', start) + 2), ctx);
}
function startup(stored = null) {
  const storage = new Map(stored == null ? [] : [['anima-studio:workbenches:v1', JSON.stringify(stored)]]);
  const nodes = new Map(), writes = [], captures = [];
  const source = { pipeline_version: 5, model_profile: 'anima', workbench: 'random', count: 10, width: 832, height: 1216, steps: 30, dual: null };
  const node = id => { if (!nodes.has(id)) nodes.set(id, { value: '0', addEventListener() {}, focus() {} }); return nodes.get(id); };
  const ctx = vm.createContext({ AbortSignal, clone, pipelineContractState: { version: 5, source, persistenceBlocked: false }, profileDrafts: {},
    formatSavedTime: () => 'now',
    currentProfile: () => 'anima', normalizeProfileId: value => value, SECTIONS: [],
    document: { getElementById: node, querySelectorAll: () => [] }, ui: { settingsForm: node('form'), model_name: node('model'), draftStatus: {} },
    localStorage: { getItem: key => storage.get(key) ?? null, setItem(key, value) { writes.push(key); storage.set(key, value); }, removeItem: key => storage.delete(key) },
    window: { addEventListener() {} }, initializeSingleInput() {}, initializeSharedFavorites() {}, openPromptRuleDialog() {}, undoPromptNormalization() {},
    singleWorkbenchResetCompatibility() {},
    canonicalizeWorkflowSettings: async settings => clone(settings),
  });
  install(ctx, "discardLegacyPoolField"); install(ctx, "copyPoolSettings");
  vm.runInContext(single, ctx);
  const state = vm.runInContext('singleWorkbenchState', ctx);
  ctx.singleWorkbenchBuild = () => {};
  ctx.singleWorkbenchRenderMode = ctx.singleWorkbenchResources = () => {};
  ctx.singleWorkbenchCapture = () => { captures.push(true); return { settings: { count: 0, width: 0, height: 0, steps: 0 }, profileDrafts: {} }; };
  const key = 'anima-studio:workbenches:v1';
  const initialize = () => ctx.initializeSingleWorkbench({
    issues: [], restoreDrafts: modules.restoreDrafts, source: modules.openDraftSource({
      read: () => ctx.localStorage.getItem(key),
      write: value => ctx.localStorage.setItem(key, value),
      remove: () => ctx.localStorage.removeItem(key),
    }),
  });
  return { ctx, state, source, storage, writes, captures, initialize };
}

test('workflow normalization posts a pure settings envelope without mutating its source', async () => {
  const calls = [], source = { pipeline_version: 2, dual: null, manual_artist: 'by Wood, by Wood', upscalers: { latent: { scale_by: 3.2 } } };
  const ctx = vm.createContext({ request: async (url, options) => { calls.push([url, JSON.parse(options.body)]); return { settings: { ...source, manual_artist: '@wood', steps: 30 } }; } });
  const fields = app.indexOf('const PROMPT_FIELD_NAMES =');
  vm.runInContext(app.slice(fields, app.indexOf('];', fields) + 2), ctx);
  for (const name of ['discardLegacyPoolField', 'copyPoolSettings', 'withAuthoredPromptFields', 'canonicalizeWorkflowSettings']) install(ctx, name);
  const before = clone(source), result = await ctx.canonicalizeWorkflowSettings(source);
  assert.deepEqual(calls, [['/api/settings/normalize', { settings: source }]]);
  assert.equal(result.pipeline_version, 2); assert.equal(result.dual, null); assert.deepEqual(source, before);
  assert.equal(result.manual_artist, source.manual_artist);
});

test('migrating a single draft preserves authored text and pool offsets before machine-wide storage', () => {
  const ctx = vm.createContext({ PROMPT_FIELD_NAMES: ['negative_prompt'] });
  install(ctx, 'withAuthoredPromptFields');
  const original = { prefix: '  prefix', positive_prompt: '  two  two\n', suffix: 'suffix  ' };
  const checked = { prefix: 'prefix', positive_prompt: 'two  two', suffix: 'suffix', denoise: 0.65 };
  const result = ctx.withAuthoredPromptFields({ single: checked }, { single: original });
  assert.deepEqual(clone(result.single), {...original, denoise: 0.65});
  assert.equal(checked.positive_prompt, 'two  two');
});

test('startup bootstraps its random draft from applied settings and cannot save or switch during validation', async () => {
  const h = startup(); let resolve; const checked = [];
  h.ctx.canonicalizeWorkflowSettings = settings => { checked.push(clone(settings)); return new Promise(yes => { resolve = () => yes(settings); }); };
  const initializing = h.initialize();
  assert.equal(h.state.initializing, true);
  assert.equal(h.ctx.singleWorkbenchPersist(), true);
  assert.equal(h.ctx.singleWorkbenchSwitch('single'), false);
  assert.equal(h.captures.length, 0); assert.equal(h.writes.length, 0);
  assert.deepEqual(checked, [h.source]);
  resolve(); await initializing;
  assert.equal(h.state.initializing, false);
  assert.equal(h.state.drafts.random.anima.settings.count, 10);
  assert.equal(h.state.drafts.random.anima.settings.width, 832);
  assert.equal(h.state.drafts.random.anima.settings.pipeline_version, 5);
});

test('invalid inactive workbench drafts stay intact and block pagehide autosave', async () => {
  const saved = { version: 1, mode: 'single', profile: 'anima', drafts: { random: { anima: { settings: { upscalers: [] } } }, single: { anima: { settings: { pipeline_version: 4, count: 1 } } } } };
  const h = startup(saved), before = h.storage.get('anima-studio:workbenches:v1');
  h.ctx.canonicalizeWorkflowSettings = async settings => { if (Array.isArray(settings.upscalers)) throw new Error('放大参数无效'); return settings; };
  const opened = [];
  h.ctx.singleWorkbenchSwitch = (mode, profile) => opened.push([mode, profile]);
  await h.initialize();
  assert.match(h.ctx.ui.draftStatus.textContent, /原内容已保留.*放大参数无效/);
  assert.deepEqual(opened, [['single', 'anima']]);
  assert.equal(h.state.drafts.random.anima, undefined);
  assert.equal(h.state.drafts.single.anima.settings.count, 1);
  assert.equal(h.ctx.pipelineContractState.persistenceBlocked, true);
  h.ctx.singleWorkbenchPersist({ type: 'pagehide' });
  assert.equal(h.storage.get('anima-studio:workbenches:v1'), before);
  assert.equal(h.writes.length, 0);
});

test('autosave cannot fall back to writing v4 or deleting v1-v3 when the editor declines a save', () => {
  const calls = [], writes = [];
  const ctx = vm.createContext({initialized: true, DRAFT_KEY: 'v4', LEGACY_DRAFT_KEYS: ['v3', 'v2', 'v1'],
    singleWorkbenchPersist() { calls.push('editor'); return false; },
    localStorage: { setItem: k => writes.push(k), removeItem: k => writes.push(k) },
    readSettings: () => ({}), clone, profileDrafts: {}, ui: {draftStatus: {}},
    pipelineContractState: {persistenceBlocked: false}});
  install(ctx, 'persistNow');
  ctx.persistNow();
  assert.deepEqual(calls, ['editor']);
  assert.deepEqual(writes, []);
  assert.equal(ctx.ui.draftStatus.textContent, undefined);
});

test('opening a legacy draft preserves its raw source and any earlier backup', async () => {
  const value = JSON.stringify({version: 2, settings: {extra_prompt: 'newer text'}});
  const storage = new Map([['old', value], ['backup:v2', 'earlier text']]);
  const ctx = vm.createContext({DRAFT_KEY: 'v4', LEGACY_DRAFT_KEYS: ['old'], DRAFT_BACKUP_KEY_PREFIX: 'backup:v',
    pipelineContractState: {}, profileDrafts: {}, clone, copyPoolSettings: clone,
    localStorage: { getItem: k => storage.get(k) ?? null, setItem: (k,v) => storage.set(k, v) },
    canonicalizeWorkflowSettings: async value => value, applySettings() {}, formatSavedTime() {}, ui: {draftStatus: {}}});
  install(ctx, 'loadStoredDraft');
  const origin = {};
  assert.equal(await ctx.loadStoredDraft(undefined, undefined, [], origin), true);
  assert.deepEqual(origin, {key: 'old', version: 2});
  assert.deepEqual([...storage], [['old', value], ['backup:v2', 'earlier text']]);
});

test('a rejected legacy draft is neither deleted nor replaced', async () => {
  for (const value of ['{invalid-json', JSON.stringify({ version: 4, settings: { pipeline_version: 2, upscalers: [] } })]) {
    const storage = new Map([['draft', value]]), writes = [];
    const ctx = vm.createContext({ DRAFT_KEY: 'draft', LEGACY_DRAFT_KEYS: ['old'], clone,
      pipelineContractState: { persistenceBlocked: false }, localStorage: { getItem: key => storage.get(key), removeItem: key => { writes.push(key); storage.delete(key); } },
      canonicalizeWorkflowSettings: async () => { throw new Error('invalid upscalers'); },
    });
    install(ctx, 'loadStoredDraft');
    await assert.rejects(ctx.loadStoredDraft(), /原内容已保留/);
    assert.equal(storage.get('draft'), value); assert.equal(writes.length, 0);
    assert.equal(ctx.pipelineContractState.persistenceBlocked, true);
  }
});

test('explicit clear after failed startup reloads without pagehide recreating an empty draft', () => {
  const h = startup({ version: 1, drafts: { random: {}, single: {} } });
  h.ctx.pipelineContractState.persistenceBlocked = true; h.state.ready = true;
  let handler, reloaded = false;
  Object.assign(h.ctx, { confirm: () => true, DRAFT_KEY: 'old-draft', LEGACY_DRAFT_KEYS: [], VIEW_KEY: 'view' });
  h.ctx.ui.clearDraft = { addEventListener: (_event, callback) => { handler = callback; } };
  h.ctx.window.location = { reload() { reloaded = true; h.ctx.singleWorkbenchPersist(); } };
  const start = app.indexOf('ui.clearDraft.addEventListener(');
  vm.runInContext(app.slice(start, app.indexOf('\n});', start) + 4), h.ctx);
  handler();
  assert.equal(reloaded, true); assert.equal(h.state.ready, false);
  assert.equal(h.storage.has('anima-studio:workbenches:v1'), false); assert.equal(h.writes.length, 0);
});

test('inactive workbench profiles discard obsolete pool policies in nested source snapshots and preserve selections', async () => {
  const selection = { mode: 'all', ids: [], excluded_ids: ['skip'], draw: { mode: 'uniform', avoid_recent: 1 } };
  const draft = { settings: { pools: { pose: selection }, krea_cast: { outfit_mode: 'original', motif_pool: selection },
    krea_prompt_pool: { enabled: true, ids: ['krea'], excluded_ids: [], draw: 'obsolete' } },
    profileDrafts: { krea2: { kreaPromptPoolMode: 'bag', kreaPromptPoolAvoid: 3, kreaPromptPoolSelection: ['krea'],
      sourceSettings: { pools: { pose: selection } } } } };
  const moss = { favoriteSource: 'krea2', settings: { single: { positive_prompt: 'Old prose.' } },
    poolText: { single_positive_prompt: [{ start: 0, source: 'krea2', section: 'prompt', id: 'old', text: 'Old prose.' }] } };
  const saved = { version: 1, mode: 'random', profile: 'anima', drafts: { random: { krea2: draft }, single: { moss_image: moss } } };
  const h = startup(saved);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/single-pool-text.js'), 'utf8'), h.ctx);
  h.ctx.SECTIONS = ['pose'];
  h.ctx.singleWorkbenchSwitch = () => {};
  await h.initialize();
  const migrated = h.state.drafts.random.krea2;
  assert.doesNotMatch(JSON.stringify(migrated), /"draw"|kreaPromptPoolMode|kreaPromptPoolAvoid/);
  assert.deepEqual(clone(migrated.settings.pools.pose.excluded_ids), ['skip']);
  assert.doesNotMatch(JSON.stringify(migrated), /kreaPromptPool|krea_prompt_pool/);
  assert.equal(migrated.settings.krea_cast.outfit_mode, 'original');
  const restored = h.state.drafts.single.moss_image;
  assert.equal(restored.favoriteSource, 'motif');
  assert.equal(restored.settings.single.positive_prompt, 'Old prose.');
  assert.deepEqual(clone(restored.poolText), {});
});
