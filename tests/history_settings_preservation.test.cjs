const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const createFrontendContext = require('./helpers/frontend-context.cjs');

const appSource = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
const workbenchSource = fs.readFileSync(path.join(__dirname, '../static/single-workbench.js'), 'utf8');
const plain = value => JSON.parse(JSON.stringify(value));
const sections = ['character', 'clothing', 'pose', 'background', 'pool-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'];
const emptyPools = () => Object.fromEntries(sections.map(section => [section, { mode: 'include', ids: [], excluded_ids: [] }]));
function defaults(profile = 'anima', workbench = 'random') {
  return { pipeline_version: 5, model_profile: profile, workbench, count: workbench === 'single' ? 1 : 4,
    model_name: `${profile}-default`, steps: 20, cfg: 8, base_mode: 'normal', character_detail: 'trigger_tags',
    loras: [], lora_managed_triggers: [], pools: emptyPools(), upscalers: {},
    extra_prompt: '', negative_prompt: '' };
}
function appFunction(name) {
  const start = appSource.indexOf(`function ${name}(`);
  assert.ok(start >= 0, name);
  return appSource.slice(start, appSource.indexOf('\n}', start) + 2);
}
function setup(storage = new Map()) {
  const elements = {
    singleSeedMode: { value: 'random' }, singleSampleSeed: { value: '0' },
  };
  const controls = ['count', 'female_count', 'male_count', 'character_detail', 'manual_artist', 'quality_prompt',
    'extra_prompt', 'negative_prompt', 'width', 'height', 'steps', 'cfg', 'sampler_name', 'scheduler',
    'model_profile', 'model_name', 'base_mode', 'base_denoise'];
  const ui = Object.fromEntries(controls.map(name => [name, { value: '', checked: false }]));
  ui.draftStatus = {};
  let invalidations = 0;
  const ctx = createFrontendContext({
    SECTIONS: sections, defaults: defaults(), draft: {}, profileDrafts: {}, activeProfileId: 'anima',
    pipelineContractState: { version: 5, source: {}, persistenceBlocked: false },
    initialized: false, loraInventoryLoaded: false,
    ui, document: { getElementById: id => elements[id] },
    clone: plain, normalizeProfileId: profile => profile === 'krea2' ? 'krea2' : 'anima',
    normalizeSettings: raw => ctx.copyPoolSettings({ ...defaults(raw.model_profile), ...plain(raw) }),
    profileSettingsDefaults: profile => defaults(profile), profileConfig: () => ({}),
    defaultPools: emptyPools, defaultUpscalers: () => ({}), normalizeUpscalers: value => value || {},
    canonicalArtists: value => value, ensureSelectValue: (element, value) => { element.value = value; },
    invalidatePromptNormalization() {}, clearNormalizationUndo() {},
    renderDimensions() {}, renderLoras() {}, renderRandomPoolControls() {}, updatePeopleTotal() {},
    updatePoolOverview() {}, updateRepairControls() {},
    localStorage: { setItem: (key, value) => storage.set(key, value), getItem: key => storage.get(key) || null },
    VIEW_KEY: 'test:views', activeSection: 'character', poolViews: {}, formatSavedTime: () => 'now',
    clearTimeout() {}, invalidatePoolContext: () => { invalidations++; },
  });
  ctx.currentProfile = () => ctx.activeProfileId;
  ctx.currentPipelineVersion = () => ctx.pipelineContractState.version;
  ctx.showPipelineUpgradeNotice = () => {};
  ctx.setUpscalerControls = value => { ctx.upscalers = plain(value); };
  ctx.readUpscalerControls = () => plain(ctx.upscalers || {});
  for (const name of ['profileStateFrom', 'profileDraftFromDraft', 'profileSamplingState', 'saveCurrentProfileDraft',
    'restoreProfileDraft', 'applySettings', 'readSettings']) vm.runInContext(appFunction(name), ctx);
  vm.runInContext(workbenchSource, ctx);
  const state = vm.runInContext('singleWorkbenchState', ctx);
  state.ready = true;
  ctx.singleWorkbenchDefaultSettings = profile => defaults(profile, 'single');
  ctx.randomWorkbenchDefaultSettings = profile => defaults(profile);
  ctx.singleWorkbenchApply = settings => { state.mode = settings.workbench || 'random'; };
  ctx.singleWorkbenchRead = settings => ({ ...settings, workbench: state.mode,
    ...(state.mode === 'single' ? { count: 1 } : {}) });
  ctx.singleWorkbenchCancelInput = () => {};
  ctx.singleWorkbenchRenderMode = () => { if (state.mode === 'single') ui.count.value = 1; };
  ctx.singleWorkbenchLoadFavorites = async () => {};
  ctx.singleWorkbenchLayout = () => {};
  ctx.singleWorkbenchShowSettings = () => {};
  function setCurrent(settings, composition = {}) {
    ctx.applySettings({ ...defaults(settings.model_profile, settings.workbench), ...plain(settings) });
    Object.assign(ctx.draft, plain(composition));
  }
  return { ctx, state, storage, elements, setCurrent, invalidations: () => invalidations };
}
function record(profile = 'anima', workbench = 'random') {
  return { id: 10, sample_seed: 0, prompt_seed: 12, settings: { ...defaults(profile, workbench), count: 99,
    steps: 31, cfg: 4.5, extra_prompt: 'historical prompt',
    loras: [{ filename: 'history.safetensors', enabled: true, strength: .7 }], lora_managed_triggers: ['history trigger'],
    random_character: true, fixed_pose: 'historical fixed', random_character_count: 1,
    pools: { ...emptyPools(), character: { mode: 'include', ids: ['history-only'], excluded_ids: [] } },
    krea_prompt_pool: { enabled: true, ids: ['history-krea'] } } };
}
function composition() {
  return { modes: { character: 'pool', clothing: 'fixed', pose: 'off', background: 'pool', 'pool-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa': 'off' },
    counts: { character: 3, clothing: 2, pose: 4, background: 2, 'pool-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa': 1 },
    fixed: { character: 'hidden identity', clothing: 'current clothing', pose: 'hidden pose', background: '', 'pool-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa': 'hidden smile' },
    pools: { ...emptyPools(), character: { mode: 'include', ids: ['current-character'], excluded_ids: [] },
      background: { mode: 'all', ids: [], excluded_ids: ['excluded-background'] } } };
}

test('loading history retains live count and full pool editor state while importing image parameters', () => {
  const h = setup();
  const pool = composition();
  h.setCurrent({ model_profile: 'anima', workbench: 'random', count: 7, cfg: 2,
    loras: [{ filename: 'current.safetensors' }], lora_managed_triggers: ['current trigger'] }, pool);
  const history = record(), before = plain(history);
  const previousInvalidations = h.invalidations();
  h.ctx.singleWorkbenchRestoreHistory(history);
  const settings = h.ctx.readSettings();
  assert.equal(settings.count, 7);
  assert.deepEqual(Object.fromEntries(['modes', 'counts', 'fixed', 'pools'].map(key => [key, plain(h.ctx.draft[key])])), pool);
  assert.equal(settings.random_character, true);
  assert.equal(settings.random_pose, false);
  assert.equal(settings.fixed_pose, '');
  assert.equal(settings.fixed_clothing, 'current clothing');
  assert.equal(settings.random_character_count, 3);
  assert.equal(settings.cfg, 4.5); assert.equal(settings.steps, 31);
  assert.equal(settings.extra_prompt, 'historical prompt');
  assert.deepEqual(plain(settings.loras), history.settings.loras);
  assert.deepEqual(plain(settings.lora_managed_triggers), history.settings.lora_managed_triggers);
  assert.equal(h.elements.singleSeedMode.value, 'fixed'); assert.equal(h.elements.singleSampleSeed.value, 0);
  assert.equal(h.state.promptSeed, 12);
  assert.deepEqual(history, before);
  assert.ok(h.invalidations() > previousInvalidations);
});

test('cross-workbench and cross-model history retains the target draft and leaves the source draft intact', () => {
  const h = setup();
  h.setCurrent({ model_profile: 'krea2', workbench: 'random', count: 11,
    krea_prompt_pool: { enabled: false, ids: ['target-krea'], excluded_ids: ['skip-me'], draw: { mode: 'uniform', avoid_recent: 4 } } }, composition());
  h.ctx.singleWorkbenchPersist();
  const targetPools = plain(h.ctx.draft.pools);
  h.ctx.singleWorkbenchSwitch('single', 'anima');
  h.setCurrent({ model_profile: 'anima', workbench: 'single', cfg: 2, extra_prompt: 'source work in progress' });
  const source = plain(h.ctx.singleWorkbenchCapture());
  h.ctx.singleWorkbenchRestoreHistory(record('krea2'));
  const settings = h.ctx.readSettings();
  assert.equal(h.state.mode, 'random'); assert.equal(h.ctx.currentProfile(), 'krea2');
  assert.equal(settings.count, 11);
  assert.equal(settings.krea_prompt_pool, undefined);
  assert.deepEqual(plain(settings.pools), targetPools);
  assert.equal(settings.cfg, 4.5);
  assert.deepEqual(plain(h.state.drafts.single.anima), source);
  h.ctx.singleWorkbenchSwitch('single', 'anima');
  assert.equal(h.ctx.readSettings().cfg, 2);
  assert.equal(h.ctx.readSettings().extra_prompt, 'source work in progress');
});

test('history for a new target uses that target defaults instead of source or historical selections', () => {
  const h = setup();
  h.setCurrent({ model_profile: 'anima', workbench: 'random', count: 17 }, composition());
  h.ctx.singleWorkbenchRestoreHistory(record('krea2'));
  assert.equal(h.ctx.readSettings().count, 4);
  assert.deepEqual(plain(h.ctx.readSettings().pools), emptyPools());
  assert.equal(h.ctx.readSettings().krea_prompt_pool, undefined);
  assert.equal(h.state.drafts.random.anima.settings.count, 17);
  h.ctx.singleWorkbenchRestoreHistory(record('anima', 'single'));
  assert.equal(h.ctx.readSettings().count, 1);
  assert.equal(h.state.mode, 'single');
});

test('enabled Krea pool survives history loading and round-trip persistence without restoring historical LoRAs', () => {
  const h = setup();
  h.setCurrent({ model_profile: 'krea2', workbench: 'random', count: 8,
    krea_prompt_pool: { enabled: true, ids: ['kept-krea'], excluded_ids: ['skip-other'], draw: { mode: 'bag', avoid_recent: 3 } } }, composition());
  h.ctx.singleWorkbenchRestoreHistory(record('krea2'));
  const saved = JSON.parse(h.storage.get('anima-studio:workbenches:v1'));
  const loaded = setup(h.storage);
  loaded.state.drafts = saved.drafts;
  loaded.ctx.singleWorkbenchSwitch(saved.mode, saved.profile, { save: false });
  assert.equal(loaded.ctx.readSettings().count, 8);
  assert.equal(loaded.ctx.readSettings().krea_prompt_pool, undefined);
  assert.deepEqual(plain(loaded.ctx.draft.fixed), composition().fixed);
  assert.deepEqual(plain(loaded.ctx.draft.pools), composition().pools);
  assert.deepEqual(plain(loaded.ctx.readSettings().loras), record('krea2').settings.loras);
  assert.equal(loaded.ctx.readSettings().cfg, 4.5);
  assert.equal(Number(loaded.elements.singleSampleSeed.value), 0);
});

test('single-workbench history and refresh discard retired Krea selection and retain live fixed composition', () => {
  const h = setup();
  h.setCurrent({ model_profile: 'krea2', workbench: 'single',
    krea_prompt_pool: { enabled: true, ids: ['hidden-krea'], excluded_ids: ['skip-hidden'], draw: { mode: 'uniform', avoid_recent: 2 } } }, composition());
  h.ctx.singleWorkbenchRestoreHistory(record('krea2', 'single'));
  assert.equal(h.ctx.readSettings().count, 1);
  assert.equal(h.ctx.readSettings().krea_prompt_pool, undefined);
  const saved = JSON.parse(h.storage.get('anima-studio:workbenches:v1'));
  const loaded = setup(h.storage);
  loaded.state.drafts = saved.drafts;
  loaded.ctx.singleWorkbenchSwitch(saved.mode, saved.profile, { save: false });
  assert.doesNotMatch(JSON.stringify(saved.drafts), /kreaPromptPool|krea_prompt_pool/);
  assert.deepEqual(plain(loaded.ctx.draft.fixed), composition().fixed);
  assert.equal(loaded.ctx.readSettings().krea_prompt_pool, undefined);
});

for (const mode of ['trigger_tags', 'trigger', 'trigger_tags_no_clothing']) {
  test(`character mode ${mode} survives submission, refresh, model switching, and history import`, () => {
    const h = setup();
    h.setCurrent({ model_profile: 'anima', workbench: 'random' }, composition());
    assert.equal(h.ctx.ui.character_detail.value, 'trigger_tags', 'new drafts retain the existing default');
    h.ctx.ui.character_detail.value = mode;
    assert.equal(h.ctx.readSettings().character_detail, mode, 'generation settings use the selected mode');
    h.ctx.singleWorkbenchPersist();

    const saved = JSON.parse(h.storage.get('anima-studio:workbenches:v1'));
    assert.equal(saved.drafts.random.anima.settings.character_detail, mode);
    const loaded = setup(h.storage);
    loaded.state.drafts = saved.drafts;
    loaded.ctx.singleWorkbenchSwitch(saved.mode, saved.profile, { save: false });
    assert.equal(loaded.ctx.ui.character_detail.value, mode);
    assert.equal(loaded.ctx.readSettings().character_detail, mode);
    loaded.ctx.singleWorkbenchSwitch('random', 'krea2');
    assert.equal(loaded.ctx.readSettings().character_detail, 'trigger_tags', 'a new model draft uses its default');
    loaded.ctx.singleWorkbenchSwitch('random', 'anima');
    assert.equal(loaded.ctx.ui.character_detail.value, mode, 'returning to Anima restores its saved choice');

    const history = record();
    history.settings.character_detail = mode;
    loaded.ctx.ui.character_detail.value = mode === 'trigger' ? 'trigger_tags' : 'trigger';
    const previousPools = plain(loaded.ctx.draft.pools);
    loaded.ctx.singleWorkbenchRestoreHistory(history);
    assert.equal(loaded.ctx.ui.character_detail.value, mode, 'history restores the recorded character mode');
    assert.equal(loaded.ctx.readSettings().character_detail, mode);
    assert.deepEqual(plain(loaded.ctx.draft.pools), previousPools, 'history still preserves the current pool selection');
    assert.equal(JSON.parse(loaded.storage.get('anima-studio:workbenches:v1')).drafts.random.anima.settings.character_detail, mode);
  });
}

test("immediate cross-model history import sees pending shared choices before projecting the target", async () => {
  const {createRandomDraft} = await import("../static/modules/random-drafts.mjs");
  const h = setup();
  h.ctx.normalizeProfileId = id => id;
  h.ctx.singleDraftStatus = () => {};
  const sent = [], head = {database_id:"db", revision:0, draft:null, candidates:[]};
  const editor = h.state.randomDraft = createRandomDraft({change:()=>{}, storage:()=>({}),
    request: async (url, options) => {
      if (!options.body) return {...head};
      const cmd = JSON.parse(options.body);
      sent.push(cmd);
      return {...head, revision:sent.length, draft:cmd.draft, receipt:{outcome:"saved", operation:cmd.operation}};
    }});
  await editor.open({}, {key:"anima-studio:workbenches:v1", version:1});
  h.setCurrent({model_profile:"anima", workbench:"random", count:17});
  editor.baseline("anima", h.ctx.singleWorkbenchCapture());
  Object.assign(h.ctx.draft, composition());
  const original = record("moss_image");
  original.settings.prompt_source = "anima_tags";
  await h.ctx.singleWorkbenchRestoreHistory(original);
  await editor.transport.settled();
  assert.deepEqual(plain(h.ctx.draft.pools.character), composition().pools.character);
  assert.equal(h.ctx.draft.fixed.pose, "hidden pose");
  assert.equal(sent.at(-1).action, "replace");
  const settings = sent.at(-1).draft.settings;
  assert.equal(settings.profiles.moss_image.settings.count, 4);
  assert.equal(settings.profiles.moss_image.settings.extra_prompt, "historical prompt");
  assert.equal(settings.profiles.moss_image.promptSeed, 12);
  assert.equal(Number(settings.profiles.moss_image.seed), 0);
  assert.deepEqual(settings.five.background.pool.excluded_ids, ["excluded-background"]);
});
