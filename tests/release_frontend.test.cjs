const { artworkLinks, work } = require('./artwork-record.cjs');
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
function functionSource(name) {
  let start = source.indexOf(`function ${name}(`);
  if (start < 0) return '';
  if (source.slice(start - 6, start) === 'async ') start -= 6;
  return source.slice(start, source.indexOf('\n}', start) + 2);
}
function load(ctx, ...names) { for (const name of names) vm.runInContext(functionSource(name), ctx); }
function deferred() { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return { promise, resolve, reject }; }
const plain = value => JSON.parse(JSON.stringify(value));

function normalizationContext() {
  const requests = [], changes = [];
  const ctx = vm.createContext({
    promptNormalizationEpoch: 0, promptNormalizationRequests: new Map(),
    draft: { fixed: {}, managedTriggers: [], loras: [] }, clone: plain, loraItem: () => null,
    ui: { extra_prompt: { value: 'old' }, dimensionList: { querySelector: () => null } },
    document: { getElementById: () => null },
    currentProfile: () => 'anima', singleWorkbenchState: { ready: true, mode: 'random' },
    request: (url, options) => { const gate = deferred(); gate.url = url; gate.body = JSON.parse(options.body); requests.push(gate); return gate.promise; },
    setNormalizationUndo: value => changes.push(value), schedulePersist() {},
  });
  load(ctx, 'normalizeTriggerWords', 'promptNormalizationContext', 'promptElementForField', 'invalidatePromptNormalization', 'applyPromptField', 'normalizePromptFields');
  return { ctx, requests, changes };
}
test('normalization cannot replace a newer edit or a different workbench draft', async () => {
  for (const change of ['edit', 'workbench', 'profile']) {
    const { ctx, requests } = normalizationContext();
    const pending = ctx.normalizePromptFields({ extra_prompt: 'old' });
    if (change === 'edit') ctx.ui.extra_prompt.value = 'new edit';
    if (change === 'workbench') ctx.singleWorkbenchState.mode = 'single';
    if (change === 'profile') ctx.currentProfile = () => 'krea2';
    requests[0].resolve({ fields: { extra_prompt: 'normalized old' }, changed: true });
    await pending;
    assert.equal(ctx.ui.extra_prompt.value, change === 'edit' ? 'new edit' : 'old', change);
  }
});
test('the latest normalization request wins and unchanged input still normalizes', async () => {
  const { ctx, requests } = normalizationContext();
  const old = ctx.normalizePromptFields({ extra_prompt: 'old' });
  const latest = ctx.normalizePromptFields({ extra_prompt: 'old' });
  requests[1].resolve({ fields: { extra_prompt: 'latest normalization' }, changed: true });
  await latest;
  requests[0].resolve({ fields: { extra_prompt: 'stale normalization' }, changed: true });
  await old;
  assert.equal(ctx.ui.extra_prompt.value, 'latest normalization');
});
test('input revisions reject an old normalization even when text changes back to the same value', async () => {
  const { ctx, requests } = normalizationContext();
  const pending = ctx.normalizePromptFields({ extra_prompt: 'old' });
  ctx.invalidatePromptNormalization();
  requests[0].resolve({ fields: { extra_prompt: 'obsolete result' }, changed: true });
  await pending;
  assert.equal(ctx.ui.extra_prompt.value, 'old');
});
test('single normalization writes its captured field and discards an obsolete workbench result', async () => {
  const { ctx, requests } = normalizationContext();
  const singleSource = fs.readFileSync(path.join(__dirname, '../static/single-workbench.js'), 'utf8');
  vm.runInContext(singleSource, ctx);
  const state = vm.runInContext('singleWorkbenchState', ctx);
  const target = { id: 'singleNegative', value: 'old single negative' };
  state.ready = true; state.mode = 'single'; state.promptTarget = target;
  ctx.toast = () => {};
  const valid = ctx.singleWorkbenchNormalizePrompt();
  requests[0].resolve({ fields: { negative_prompt: 'normalized single negative' }, changed: true });
  await valid;
  assert.equal(target.value, 'normalized single negative');
  const stale = ctx.singleWorkbenchNormalizePrompt();
  state.mode = 'random';
  requests[1].resolve({ fields: { negative_prompt: 'obsolete single negative' }, changed: true });
  await stale;
  assert.equal(target.value, 'normalized single negative');
});
test('unchanged single normalization preserves independent rewrite preview and creates no undo', async () => {
  const { ctx, requests, changes } = normalizationContext();
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/single-workbench.js'), 'utf8'), ctx);
  const state = vm.runInContext('singleWorkbenchState', ctx);
  const target = { id: 'single_positive_prompt', value: 'Already clean.' };
  state.ready = true; state.mode = 'single'; state.promptTarget = target;
  let invalidations = 0;
  ctx.singleWorkbenchInvalidatePrompt = () => invalidations++;
  ctx.toast = () => {};
  const pending = ctx.singleWorkbenchNormalizePrompt();
  requests[0].resolve({ fields: { single_positive_prompt: target.value }, changes: [], changed: false });
  await pending;
  assert.equal(invalidations, 0);
  assert.equal(changes.length, 0);
});

test('single manual normalization keeps the authored source until that field receives a new edit', async () => {
  const { ctx, requests, changes } = normalizationContext();
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/single-workbench.js'), 'utf8'), ctx);
  const state = vm.runInContext('singleWorkbenchState', ctx);
  const target = { id: 'singleNegative', value: 'acorn' };
  state.ready = true; state.mode = 'single'; state.promptTarget = target;
  ctx.document.getElementById = id => id === target.id ? target : null;
  async function normalize(expectedSource, display) {
    const operation = ctx.singleWorkbenchNormalizePrompt(), request = requests.at(-1);
    assert.equal(request.body.fields.negative_prompt, expectedSource);
    request.resolve({ fields: {negative_prompt: display}, changed: true });
    await operation;
    assert.equal(target.value, display);
  }
  await normalize('acorn', 'oak');
  await normalize('acorn', 'oak');
  assert.equal(changes.length, 1);
  const saved = plain({manualPromptPreviews: state.manualPromptPreviews, manualUndoField: state.manualUndoField});
  state.manualPromptPreviews = {}; state.manualUndoField = '';
  ctx.singleWorkbenchRestoreManualSources(saved);
  await normalize('acorn', 'oak');
  assert.deepEqual(plain(changes.at(-1)), [{field:'negative_prompt', before:'acorn', after:'oak'}]);
  ctx.singleWorkbenchForgetManualSource(target.id);
  await normalize('oak', 'forest');
  assert.deepEqual(plain(changes.at(-1)), [{field:'negative_prompt', before:'oak', after:'forest'}]);
});

test('single normalization protects owned prefix words and enabled metadata without using random or disabled triggers', async () => {
  const { ctx, requests } = normalizationContext();
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/single-workbench.js'), 'utf8'), ctx);
  const state = vm.runInContext('singleWorkbenchState', ctx);
  Object.assign(state, { ready: true, mode: 'single', single: { lora_prefix_managed_triggers: ['Prefix_Owned'] } });
  ctx.draft.loras = [{ filename: 'active', enabled: true }, { filename: 'disabled', enabled: false }];
  ctx.draft.managedTriggers = ['Random_Only'];
  ctx.loraItem = name => ({ trigger_words: name === 'active' ? ['prefix_owned', 'Enabled_Word'] : ['Disabled_Word'] });
  const pending = ctx.normalizePromptFields({ single_prefix: 'Prefix_Owned, Enabled_Word' }, { apply: false });
  assert.equal(requests[0].url, '/api/prompts/normalize');
  assert.deepEqual(requests[0].body, {
    fields: { single_prefix: 'Prefix_Owned, Enabled_Word' },
    managedTriggers: ['Prefix_Owned', 'Enabled_Word'], model_profile: 'anima', workbench: 'single',
  });
  requests[0].resolve({ fields: { single_prefix: 'Prefix_Owned, Enabled_Word' }, changed: false });
  await pending;
});

function submitContext() {
  const gates = [], posts = []; let submit;
  const ctx = vm.createContext({
    ui: { settingsForm: { addEventListener: (_name, callback) => { submit = callback; } }, startButton: {} },
    initialized: true, submitInFlight: false, settings: { workbench: 'random', model_profile: 'anima', extra_prompt: 'original', loras: [{ filename: 'old' }] },
    clone: plain, singleWorkbenchActive: () => ctx.settings.workbench === 'single', singleWorkbenchInputBlocked: () => false,
    singleWorkbenchSeeds: () => ({ sample_seed: 777 }),
    currentPromptFields: () => ({}), readSettings: () => ctx.settings, persistNow() {},
    normalizePromptFields: () => { const gate = deferred(); gates.push(gate); return gate.promise; },
    normalizeSettingsPayload: settings => { const gate = deferred(); gates.push({ resolve: () => gate.resolve(settings) }); return gate.promise; },
    generationClassificationIssues: () => [], toast() {}, refreshConnection: async () => {}, renderBatchPayload() {}, updateGenerationAvailability() {},
    request: async (url, options) => { if (url === '/api/batches') { posts.push(JSON.parse(options.body)); return { status: 'running' }; } return {}; },
  });
  load(ctx, 'submitBatch');
  const start = source.indexOf('ui.settingsForm.addEventListener("submit"');
  vm.runInContext(source.slice(start, source.indexOf('ui.settingsForm.addEventListener("input"', start)), ctx);
  return { ctx, gates, posts, submit: () => submit({ preventDefault() {} }) };
}
async function drainSubmit(promise, gates) {
  let done = false; promise.finally(() => { done = true; });
  while (!done) { while (gates.length) gates.shift().resolve({ fields: {} }); await new Promise(setImmediate); }
  await promise;
}
test('a submit event during draft recovery cannot post partially initialized settings', async () => {
  const { ctx, submit, posts } = submitContext();
  ctx.initialized = false;
  await submit();
  assert.deepEqual(posts, []);
  assert.equal(ctx.submitInFlight, false);
});
test('submit locks once and posts one immutable snapshot without frontend generation normalization', async () => {
  const { ctx, gates, posts, submit } = submitContext();
  const first = submit();
  assert.equal(ctx.submitInFlight, true, 'the first asynchronous stage must already own the submit lock');
  const second = submit();
  ctx.settings.loras[0].filename = 'edited';
  ctx.settings = { workbench: 'single', model_profile: 'krea2', extra_prompt: 'different workbench' };
  await drainSubmit(first, gates); await drainSubmit(second, gates);
  assert.equal(posts.length, 1);
  assert.equal(gates.length, 0, 'backend performs generation normalization once');
  assert.deepEqual(posts[0], { workbench: 'random', model_profile: 'anima', extra_prompt: 'original', loras: [{ filename: 'old' }], seeds: { sample_seed: 777 } });
  assert.equal(ctx.submitInFlight, false);
});
test('fixed single seeds are captured with settings and a failed submit unlocks retry', async () => {
  const { ctx, gates, posts, submit } = submitContext();
  ctx.settings = { workbench: 'single', model_profile: 'anima' };
  await submit();
  assert.equal(posts[0].seeds.sample_seed, 777);
  ctx.settings = { workbench: 'random', model_profile: 'anima' };
  ctx.request = async () => { throw new Error('offline'); };
  await drainSubmit(submit(), gates);
  assert.equal(ctx.submitInFlight, false);
});
test('submission remains locked until its final status read settles', async () => {
  const { ctx, submit } = submitContext();
  const status = deferred(); let posts = 0;
  ctx.settings = { workbench: 'single', model_profile: 'anima' };
  ctx.request = async url => { if (url === '/api/batches') { posts++; return { status: 'running' }; } return status.promise; };
  const pending = submit();
  await new Promise(setImmediate);
  assert.equal(ctx.submitInFlight, true);
  await submit();
  assert.equal(posts, 1);
  status.reject(new Error('status temporarily unavailable'));
  await pending;
  assert.equal(ctx.submitInFlight, false);
});

function resourceContext() {
  const field = (value = '') => ({ value, disabled: false, replaceChildren(...options) { this.value = options[0]?.value || ''; } });
  const ui = Object.fromEntries(['model_profile', 'base_mode', 'sampler_name', 'scheduler', 'seedvr2_model_name', 'seedvr2_vae_name', 'model_name', 'latent_second_sampler_name', 'latent_second_scheduler', 'seedvr2_sampler_name', 'seedvr2_scheduler', 'face_sampler', 'face_scheduler', 'face_upscaler_model'].map(key => [key, field()]));
  const saved = { sampler_name: 'user_sampler', scheduler: 'user_scheduler', seedvr2_model_name: 'user_model', seedvr2_vae_name: 'user_vae' };
  for (const [key, value] of Object.entries(saved)) ui[key].value = value;
  const gates = [];
  const ctx = vm.createContext({
    ui, resourceRequest: 0, currentProfile: () => 'anima', defaults: {}, clone: value => JSON.parse(JSON.stringify(value)),
    profileConfig: () => ({ seedvr2_model: 'default_model', seedvr2_vae: 'default_vae' }),
    profileDefaults: () => ({ sampler_name: 'default_sampler', scheduler: 'default_scheduler' }),
    refreshCurrentModelSelection() {}, updateGenerationAvailability() {}, Option: function(_label, value) { this.value = value; },
    request: () => { const gate = deferred(); gates.push(gate); return gate.promise; },
    profileOptionsFromResources: () => [{ id: 'anima' }], ensureSelectValue: (element, value) => element.value = value,
    populateResourceSelect: (element, _choices, selected) => element.value = selected,
    resolveInventoryPath: value => value, controlValue: id => ui[id].value,
    applyNodeResourceControls() {}, updateProfileResources() {}, updateRepairControls() {},
  });
  load(ctx, 'loadResources');
  return { ctx, ui, gates, saved };
}
test('overlapping resource refreshes preserve saved selections throughout loading', async () => {
  const { ctx, ui, gates, saved } = resourceContext();
  const first = ctx.loadResources(), second = ctx.loadResources();
  assert.equal(gates.length, 1, 'overlapping inventory reads share a request');
  const duringLoad = Object.fromEntries(Object.keys(saved).map(key => [key, ui[key].value]));
  const payload = { models: ['model'], samplers: ['user_sampler'], schedulers: ['user_scheduler'], seedvr2_models: ['user_model'], seedvr2_vaes: ['user_vae'] };
  gates.forEach(gate => gate.resolve(payload)); await Promise.all([first, second]);
  assert.deepEqual(duringLoad, saved, 'autosave during loading must retain settings');
  assert.deepEqual(Object.fromEntries(Object.keys(saved).map(key => [key, ui[key].value])), saved);
});
test('an in-flight resource refresh preserves settings loaded into another workbench on the same profile', async () => {
  const { ctx, ui, gates } = resourceContext();
  const pending = ctx.loadResources();
  ui.sampler_name.value = 'new_workbench_sampler';
  ui.scheduler.value = 'new_workbench_scheduler';
  gates[0].resolve({ models: ['model'], samplers: ['new_workbench_sampler'], schedulers: ['new_workbench_scheduler'] });
  await pending;
  assert.equal(ui.sampler_name.value, 'new_workbench_sampler');
  assert.equal(ui.scheduler.value, 'new_workbench_scheduler');
});
test('resource loading keeps the img2img base-mode lock owned by its workbench', async () => {
  const { ctx, ui, gates } = resourceContext();
  ui.base_mode.disabled = true;
  const pending = ctx.loadResources();
  const duringLoad = ui.base_mode.disabled;
  gates[0].resolve({ models: ['model'], samplers: ['user_sampler'], schedulers: ['user_scheduler'] });
  await pending;
  assert.equal(duringLoad, true);
  assert.equal(ui.base_mode.disabled, true);
});

function previewContext() {
  const images = [], pending = [];
  const ctx = vm.createContext({
    artworkLinks, imagePreview: { phase: 'open', context: {}, preloaded: new Map(), pointers: new Set(), token: 0, navigationRequest: 0 },
    currentRecord: { id: 1 }, records: Array.from({ length: 12 }, (_, index) => work(index + 1)),
    currentPreviewRecord: () => ctx.currentRecord,
    selectedHistoryLocation: () => ({ items: ctx.records, index: ctx.records.findIndex(record => record.id === ctx.currentRecord.id) }),
    Image: function() { this.decode = () => { const gate = deferred(); pending.push(gate); return gate.promise; }; images.push(this); },
    cancelImagePreviewAnimation() {},
    document: { documentElement: { classList: { remove() {} } } },
    ui: { imagePreviewVeil: { getAnimations: () => [] }, imagePreviewImage: { classList: { remove() {} }, removeAttribute() {} }, imagePreviewStatus: {}, imagePreviewAnnouncement: {}, imagePreviewDialog: { classList: { remove() {} }, dataset: {} } },
  });
  load(ctx, 'clearPreviewCache', 'trimPreviewCache', 'preloadRecord', 'preloadPreviewNeighbors', 'setImagePreviewSourceHidden', 'finishImagePreviewClose');
  return { ctx, images, pending };
}
test('decoded preview cache retains only the current image and its two neighbors', async () => {
  const { ctx, pending, images } = previewContext();
  ctx.currentRecord = { id: 6 };
  for (const id of [5, 6, 7]) { const value = ctx.preloadRecord(work(id)); pending.shift().resolve(); await value; }
  assert.equal(ctx.imagePreview.preloaded.size, 3);
  ctx.currentRecord = { id: 7 };
  ctx.preloadPreviewNeighbors();
  pending.shift().resolve(); await ctx.imagePreview.preloaded.get('8');
  assert.deepEqual([...ctx.imagePreview.preloaded.keys()].sort(), ['6', '7', '8']);
  assert.equal(images[0].src, '', 'leaving the neighbor window releases its decoded image');
  ctx.finishImagePreviewClose();
  assert.equal(ctx.imagePreview.preloaded.size, 0);
  assert.ok(images.every(image => image.src === ''));
});
test('cache eviction protects a navigation target until its decode becomes current', async () => {
  const { ctx, pending, images } = previewContext();
  ctx.currentRecord = { id: 2 };
  for (const id of [1, 2, 3]) { const value = ctx.preloadRecord(work(id)); pending.shift().resolve(); await value; }
  const target = ctx.preloadRecord(work(10)), decode = pending.shift();
  assert.equal(ctx.imagePreview.preloaded.size, 3);
  assert.ok(ctx.imagePreview.preloaded.has('2'));
  assert.ok(ctx.imagePreview.preloaded.has('10'));
  assert.equal(images.at(-1).src, artworkLinks.image(work(10)));
  ctx.imagePreview.phase = 'switching';
  ctx.preloadPreviewNeighbors();
  assert.ok(ctx.imagePreview.preloaded.has('10'), 'background prefetch must not evict the uncommitted navigation target');
  decode.resolve(); assert.ok(await target);
  ctx.currentRecord = { id: 10 };
  ctx.imagePreview.phase = 'open';
  ctx.preloadPreviewNeighbors();
  for (const item of pending.splice(0)) item.resolve();
  await Promise.all(ctx.imagePreview.preloaded.values());
  assert.deepEqual([...ctx.imagePreview.preloaded.keys()].sort(), ['10', '11', '9']);
  assert.equal(images[1].src, '', 'the former current image is released after navigation commits');
});
test('closing a viewer invalidates a pending decode without deleting a newer same-id cache entry', async () => {
  const { ctx, pending } = previewContext();
  const old = ctx.preloadRecord(work(5)), oldDecode = pending.shift();
  ctx.finishImagePreviewClose();
  ctx.imagePreview.context = {}; ctx.imagePreview.phase = 'open';
  const latest = ctx.preloadRecord(work(5)), latestDecode = pending.shift();
  assert.ok(latestDecode, 'a new viewer must get its own decode');
  oldDecode.reject(new Error('old decode cancelled')); assert.equal(await old, null);
  assert.equal(ctx.imagePreview.preloaded.get('5'), latest);
  latestDecode.resolve(); assert.ok(await latest);
});
test('a restored numeric id with another library version gets an independent decode in the same viewer', async () => {
  const { ctx, pending, images } = previewContext();
  const old = work(1), restored = work(1, { artwork_ref: 'd'.repeat(32) + old.artwork_ref.slice(32) });
  const first = ctx.preloadRecord(old), second = ctx.preloadRecord(restored);
  assert.notEqual(second, first);
  assert.equal(images.length, 2);
  assert.equal(images[0].src, '');
  assert.equal(images[1].src, artworkLinks.image(restored));
  for (const decode of pending) decode.resolve();
  assert.equal(await first, null);
  assert.equal(await second, images[1]);
});
test('a successfully decoded image from a closed viewer cannot commit into the new context', async () => {
  const { ctx, pending } = previewContext();
  const stale = ctx.preloadRecord(work(7)), decode = pending.shift();
  ctx.finishImagePreviewClose(); ctx.imagePreview.context = {};
  decode.resolve();
  assert.equal(await stale, null);
  assert.equal(ctx.imagePreview.preloaded.size, 0);
});
