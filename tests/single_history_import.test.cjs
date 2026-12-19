const { artworkLinks, work } = require('./artwork-record.cjs');
const createFrontendContext = require('./helpers/frontend-context.cjs');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/single-workbench.js'), 'utf8');
const plain = value => JSON.parse(JSON.stringify(value));

function setup() {
  const elements = {
    singleSeedMode: { value: 'random' },
    singleSampleSeed: { value: '0', disabled: true },
    singleRollSeed: { addEventListener(_name, callback) { this.click = callback; } },
  };
  const imported = [], layouts = [], saved = [];
  const ctx = createFrontendContext({ artworkLinks,
    document: { getElementById: id => elements[id] },
    profileSettingsDefaults: profile => ({ model_profile: profile, loras: [], negative_prompt: '' }),
    randomWorkbenchDefaultSettings: profile => ({ model_profile: profile, count: 4 }),
    SECTIONS: ['character', 'clothing', 'pose', 'background', 'expression'],
    profileStateFrom: settings => ({ modes: {}, counts: {}, fixed: {}, pools: plain(settings.pools || {}) }),
    profileConfig: () => ({}), currentProfile: () => 'anima',
    readSettings: () => ({ workbench: 'single', model_profile: 'anima' }),
    // The server must retain secondary defaults for historical compatibility.
    config: { single_defaults: { latent: { pipeline: 'secondary' }, face_pipeline: 'secondary' } },
    ui: { detailDialog: { close() {} } }, closeImagePreview() {}, toast() {},
    crypto: { getRandomValues(array) { array[0] = 9090; return array; } },
    schedulePersist() {},
  });
  vm.runInContext(source, ctx);
  const state = vm.runInContext('singleWorkbenchState', ctx);
  state.ready = true;
  state.mode = 'single';
  ctx.singleWorkbenchCapture = () => ({ settings: { count: 1 }, profileDrafts: {} });
  ctx.singleWorkbenchSwitch = (mode, profile, options) => {
    state.mode = mode;
    state.single = plain(options.settings.single || {});
    // The initial draft is random-seeded; loading history then selects fixed.
    elements.singleSeedMode.value = 'random';
    elements.singleSampleSeed.disabled = true;
    imported.push({ mode, profile, settings: plain(options.settings) });
  };
  ctx.singleWorkbenchLayout = () => {
    layouts.push({ mode: elements.singleSeedMode.value, seed: elements.singleSampleSeed.value });
    elements.singleSampleSeed.disabled = elements.singleSeedMode.value !== 'fixed';
  };
  ctx.singleWorkbenchPersist = () => saved.push({ seed: elements.singleSampleSeed.value, disabled: elements.singleSampleSeed.disabled });
  ctx.singleWorkbenchShowSettings = () => {};
  return { ctx, state, elements, imported, layouts, saved };
}

function historyRecord(workbench) {
  return {
    ...work(12), sample_seed: 4444, prompt_seed: 77, positive_prompt: 'saved final prompt',
    negative_prompt: 'saved negative',
    single_runtime: { positive: 'saved authored prompt' },
    settings: {
      workbench, model_profile: 'anima',
      loras: [{ filename: 'primary.safetensors', enabled: true, strength: 0.7 }],
      single: {
        normal_pipeline: 'secondary',
        dual: { first_pipeline: 'secondary', second_pipeline: 'secondary' },
        latent: { pipeline: 'secondary' }, face_pipeline: 'secondary',
        loras_secondary: [{ filename: 'legacy.safetensors', enabled: true, strength: 0.4 }],
        secondary_managed_triggers: ['legacy trigger'],
        prefix: 'saved prefix', lora_prefix_managed_triggers: ['saved prefix'],
        vae_encode: { tile_size: 1536 }, weight_dtype: 'fp8_e4m3fn',
      },
    },
  };
}

test('failed normalization preserves the editor and never begins reference import', async () => {
  const h = setup(); const messages = []; let requests = 0;
  h.ctx.canonicalizeWorkflowSettings = async () => { throw new Error('invalid saved scale'); };
  h.ctx.request = async () => { requests++; return {}; };
  h.ctx.toast = message => messages.push(message);
  await h.ctx.singleWorkbenchFromHistory(historyRecord('random'), true);
  assert.equal(requests, 0); assert.equal(h.imported.length, 0); assert.equal(h.saved.length, 0);
  assert.match(messages[0], /invalid saved scale/); assert.equal(h.state.historyTransferBusy, false);
});

test('incomplete image metadata is rejected before switching or changing any draft field', async () => {
  const h = setup();
  const messages = [];
  h.ctx.toast = message => messages.push(message);
  h.ctx.request = async () => ({ id: 'f'.repeat(64), width: 700, height: 0 });
  await h.ctx.singleWorkbenchFromHistory(historyRecord('random'), true);
  assert.deepEqual(h.imported, []);
  assert.deepEqual(h.saved, []);
  assert.equal(h.elements.singleSeedMode.value, 'random');
  assert.equal(h.elements.singleSampleSeed.value, '0');
  assert.match(messages.at(-1), /参考图/);
});

test('editing waits for the draft to open and for input composition to end', async () => {
  for (const blocked of [{ ready: false }, { initializing: true }, { composing: true }]) {
    const h = setup();
    Object.assign(h.state, blocked);
    const record = historyRecord('single');
    assert.equal(await h.ctx.singleWorkbenchRestoreHistory(record), false);
    await h.ctx.singleWorkbenchFromHistory(record);
    assert.deepEqual(h.imported, []);
    assert.deepEqual(h.saved, []);
  }
});

test('all three history edits respect a cancelled replacement of a pending target', async () => {
  for (const action of ['settings', 'single', 'reference']) {
    const h = setup();
    const prompts = [];
    h.ctx.confirm = text => { prompts.push(text); return false; };
    let requests = 0;
    h.ctx.request = () => { requests++; };
    h.state.sessions = { anima: { pending: true } };
    const record = historyRecord('single');
    if (action === 'settings') await h.ctx.singleWorkbenchRestoreHistory(record);
    else await h.ctx.singleWorkbenchFromHistory(record, action === 'reference');
    assert.equal(prompts.length, 1, action);
    assert.equal(requests, 0, action);
    assert.match(prompts[0], /单图/);
    assert.deepEqual(h.imported, [], action);
    assert.deepEqual(h.saved, [], action);
  }
});

test('unavailable seeds do not silently become a fixed zero, and missing fields are disclosed', async () => {
  for (const action of ['settings', 'single']) {
    const h = setup(), messages = [];
    h.state.promptSeed = 83;
    h.ctx.toast = message => messages.push(message);
    const record = historyRecord('single');
    delete record.sample_seed;
    record.prompt_seed = null;
    const before = plain(record);
    if (action === 'settings') await h.ctx.singleWorkbenchRestoreHistory(record);
    else await h.ctx.singleWorkbenchFromHistory(record);
    assert.equal(h.elements.singleSeedMode.value, 'random');
    assert.equal(h.state.promptSeed, 83);
    assert.equal(h.saved.length, 1);
    assert.match(messages.join(' '), /图像种子/);
    assert.match(messages.join(' '), /提示词种子/);
    assert.match(messages.join(' '), /主模型/);
    assert.match(messages.join(' '), /底图尺寸/);
    assert.match(messages.join(' '), /步数/);
    assert.deepEqual(record, before);
  }
});

test('an unseen target revision or a failed check blocks an edit without saving', async () => {
  for (const action of ['settings', 'single']) for (const change of ['revision', 'problem']) {
    const h = setup(), messages = [];
    const record = historyRecord('single');
    h.ctx.selectedRecord = record;
    h.ctx.toast = message => messages.push(message);
    const session = {
      head: { database_id: 'db', revision: 5 },
      async refresh() {
        if (change === 'revision') this.head.revision++;
        else this.problem = '读取失败';
      }
    };
    h.state.sessions = { anima: session };
    if (action === 'settings') await h.ctx.singleWorkbenchRestoreHistory(record);
    else await h.ctx.singleWorkbenchFromHistory(record);
    assert.deepEqual(h.imported, []);
    assert.deepEqual(h.saved, []);
    assert.match(messages.join(' '), /草稿/);
  }
});

test('change of prompt seed, target version or pending input invalidates late edits', async () => {
  for (const action of ['settings', 'single']) for (const change of ['seed', 'target', 'input', 'close', 'content']) {
    const h = setup();
    const record = historyRecord('single');
    h.ctx.selectedRecord = record;
    h.ctx.detailContext = {};
    h.state.sessions = { anima: { head: { revision: 4 } } };
    let resolve;
    h.ctx.canonicalizeWorkflowSettings = value => new Promise(done => { resolve = () => done(value); });
    const task = action === 'settings' ? h.ctx.singleWorkbenchRestoreHistory(record) : h.ctx.singleWorkbenchFromHistory(record);
    if (change === 'seed') h.state.promptSeed = 42;
    if (change === 'target') h.state.sessions.anima.head.revision++;
    if (change === 'input') h.state.inputRequest = (h.state.inputRequest || 0) + 1;
    if (change === 'close') h.state.historyTransferRequest = (h.state.historyTransferRequest || 0) + 1;
    if (change === 'content') record.artwork_ref = record.artwork_ref.replace(/c{64}$/, 'd'.repeat(64));
    resolve();
    await task;
    assert.deepEqual(h.imported, [], action + ' after ' + change);
    assert.deepEqual(h.saved, []);
  }
});

test('loading parameters is independent of unavailable words, sending cannot invent a prompt', async () => {
  const h = setup(), messages = [];
  h.ctx.toast = message => messages.push(message);
  const record = historyRecord('random');
  delete record.positive_prompt;
  await h.ctx.singleWorkbenchFromHistory(record);
  assert.deepEqual(h.imported, []);
  assert.match(messages.join(''), /提示词/);
  await h.ctx.singleWorkbenchRestoreHistory(record);
  assert.equal(h.imported.length, 1);
  assert.equal(h.imported[0].mode, 'random');
});

test('an absent legacy profile follows the offline normalizer instead of defaulting to the visible profile', async () => {
  for (const action of ['singleWorkbenchRestoreHistory', 'singleWorkbenchFromHistory']) {
    const h = setup(), record = historyRecord('single');
    delete record.settings.model_profile;
    record.settings.model_name = 'legacy-krea-name';
    h.ctx.canonicalizeWorkflowSettings = async input => ({ ...input, model_profile: 'krea2' });
    await h.ctx[action](record);
    assert.equal(h.imported[0].profile, 'krea2');
    assert.equal(h.imported[0].settings.model_profile, 'krea2');
    assert.equal(record.settings.model_profile, undefined);
  }
});

test('a rejected historical batch or pool value cannot block an unrelated settings edit', async () => {
  const h = setup(), record = historyRecord('random');
  record.settings.count = -4;
  record.settings.pools = 'retired format';
  record.settings.krea_cast = { old: true };
  record.settings.random_pose_count = -1;
  h.ctx.canonicalizeWorkflowSettings = async input => {
    for (const key of ['count', 'pools', 'krea_cast', 'random_pose_count']) {
      assert.equal(Object.hasOwn(input, key), false, key);
    }
    return input;
  };
  await h.ctx.singleWorkbenchRestoreHistory(record);
  assert.equal(h.imported[0].settings.count, 4);
  assert.equal(record.settings.count, -4);
});

test('conflicting frozen layout and source coordinates cannot become prose or import a reference', async () => {
  const h = setup(), record = historyRecord('single'), calls = [], messages = [];
  const saved = { items: [{ label: 'object', caption: 'lake', bbox: [0, 0, 1, 1] }] };
  Object.assign(record.settings, { model_profile: 'moss_image', width: 800, height: 640, moss_layout: saved });
  const final = { bbox_coord_space: 'abs_centralized', bbox_format: 'yxyx',
    items: [{ label: 'object', caption: 'lake', bbox: [-320, -400, 320, 400] }], summary: { caption: 'sky' } };
  record.positive_prompt = JSON.stringify(final);
  delete record.single_runtime;
  h.ctx.toast = text => messages.push(text);
  h.ctx.request = async url => {
    calls.push(url);
    return { layout: { ...final, items: [] } };
  };
  await h.ctx.singleWorkbenchFromHistory(record, true);
  assert.deepEqual(calls, ['/api/moss-layout/convert']);
  assert.match(messages.at(-1), /布局/);
  assert.deepEqual(h.imported, []);
});

test('encoder-only layout evidence restores the caption and regions without flattening authored JSON', async () => {
  const h = setup(), record = historyRecord('single');
  Object.assign(record.settings, { model_profile: 'moss_image', width: 800, height: 640 });
  const final = { bbox_coord_space: 'abs_centralized', bbox_format: 'yxyx',
    items: [{ label: 'object', caption: 'lake', bbox: [-320, -400, 320, 400] }], summary: { caption: 'sky' } };
  const layout = { items: [{ label: 'object', caption: 'lake', bbox: [0, 0, 1, 1] }] };
  record.positive_prompt = JSON.stringify(final);
  record.single_runtime = { positive: 'sky' };
  record.prompt_assembly = { encoder_inputs: [{ pipeline: 'secondary', slot: 'positive', text: record.positive_prompt }] };
  h.ctx.request = async (url, { body }) => {
    assert.equal(url, '/api/moss-layout/convert');
    assert.equal(JSON.parse(body).operation, 'import');
    return { caption: 'sky', layout };
  };
  await h.ctx.singleWorkbenchFromHistory(record);
  assert.deepEqual(h.imported[0].settings.moss_layout, layout);
  assert.equal(h.imported[0].settings.single.positive_prompt, 'sky');
  record.single_runtime.positive = record.positive_prompt;
  record.settings.moss_layout = { items: [] };
  await h.ctx.singleWorkbenchFromHistory(record);
  assert.deepEqual(h.imported[1].settings.moss_layout, { items: [] });
  assert.equal(h.imported[1].settings.single.positive_prompt, record.positive_prompt);
});

test('settings recover a recorded image purpose and clear incompatible input associations only in the editing copy', async () => {
  const h = setup(), record = historyRecord('single');
  const id = 'a'.repeat(64);
  record.settings.generation_mode = 'img2img';
  record.single_runtime.input_image_id = id;
  const original = plain(record);
  await h.ctx.singleWorkbenchRestoreHistory(record);
  assert.equal(h.imported[0].settings.generation_mode, 'img2img');
  assert.equal(h.imported[0].settings.single.input_image_id, id);
  await h.ctx.singleWorkbenchFromHistory(record);
  assert.equal(h.imported[1].settings.generation_mode, 'txt2img');
  assert.equal(h.imported[1].settings.single.input_image_id, '');
  assert.deepEqual(record, original);
  record.settings.single.input_image_id = 'b'.repeat(64);
  await h.ctx.singleWorkbenchRestoreHistory(record);
  assert.equal(h.imported[2].settings.generation_mode, 'img2img');
  assert.equal(h.imported[2].settings.single.input_image_id, '');
});

test('actual encoder words, including empty negative text, override stale random display fields', async () => {
  const h = setup(), record = historyRecord('random');
  record.prompt_assembly = { encoder_inputs: [
    { pipeline: 'primary', slot: 'positive', text: 'ink\nclouds' },
    { pipeline: 'primary', slot: 'negative', text: '' },
  ] };
  await h.ctx.singleWorkbenchFromHistory(record);
  assert.equal(h.imported[0].settings.single.positive_prompt, 'ink\nclouds');
  assert.equal(h.imported[0].settings.negative_prompt, '');
  record.prompt_assembly.encoder_inputs[0].text = '';
  record.resolved_prompt = 'must not replace an explicit empty string';
  await h.ctx.singleWorkbenchFromHistory(record);
  assert.equal(h.imported[1].settings.single.positive_prompt, '');
});

test('a changed editor or detail rejects late normalization before history transfer', async () => {
  for (const change of ['profile', 'detail', 'settings']) {
    const h = setup(); let resolve; let profile = 'anima', draft = { cfg: 4 };
    h.ctx.currentProfile = () => profile; h.ctx.readSettings = () => draft;
    h.ctx.canonicalizeWorkflowSettings = () => new Promise(yes => { resolve = yes; });
    const record = historyRecord('random'); h.ctx.selectedRecord = record; h.ctx.detailContext = {};
    const task = h.ctx.singleWorkbenchFromHistory(record);
    if (change === 'profile') profile = 'krea2';
    if (change === 'detail') h.ctx.detailContext = {};
    if (change === 'settings') draft = { cfg: 7 };
    resolve(record.settings); await task;
    assert.equal(h.imported.length, 0, change);
  }
});

test('the latest history normalization wins and both requests retain source versions', async () => {
  const h = setup(); const pending = [];
  h.ctx.canonicalizeWorkflowSettings = settings => new Promise(resolve => pending.push(() => resolve(settings)));
  const a = historyRecord('random'), b = historyRecord('random'); a.settings.pipeline_version = 2; b.settings.pipeline_version = 3;
  const first = h.ctx.singleWorkbenchFromHistory(a), second = h.ctx.singleWorkbenchFromHistory(b);
  pending[1](); await second; pending[0](); await first;
  assert.equal(h.imported.length, 1); assert.equal(h.imported[0].settings.pipeline_version, 3);
});

test('restore normalization cannot overwrite a newly selected workbench', async () => {
  for (const action of ['singleWorkbenchRestoreHistory']) {
    const h = setup(); let resolve;
    h.ctx.canonicalizeWorkflowSettings = settings => new Promise(yes => { resolve = () => yes(settings); });
    const record = historyRecord('random');
    const task = h.ctx[action](record);
    h.state.mode = 'random'; resolve();
    assert.equal(await task, false); assert.equal(h.imported.length, 0);
  }
});

test('sending random history into single uses the unified defaults and keeps its image parameters', async () => {
  const { ctx, imported, layouts, elements, saved } = setup();
  const record = historyRecord('random');
  const before = plain(record);
  await ctx.singleWorkbenchFromHistory(record);
  const settings = imported[0].settings;
  const single = settings.single;
  assert.equal(settings.workbench, 'single');
  assert.deepEqual(settings.loras, record.settings.loras);
  assert.deepEqual([single.normal_pipeline, single.dual.first_pipeline, single.dual.second_pipeline,
    single.latent.pipeline, single.face_pipeline], Array(5).fill('primary'));
  assert.deepEqual(single.loras_secondary, []);
  assert.deepEqual(single.secondary_managed_triggers, []);
  assert.deepEqual(single.lora_prefix_managed_triggers, []);
  assert.equal(single.vae_encode.tile_size, 512);
  assert.equal(single.weight_dtype, 'default');
  assert.equal(single.positive_prompt, 'saved final prompt');
  assert.deepEqual(record, before);
  assert.deepEqual(layouts, [{ mode: 'fixed', seed: 4444 }]);
  assert.equal(elements.singleSampleSeed.disabled, false);
  assert.equal(saved.at(-1).disabled, false);
});

test('sending legacy single history preserves secondary routes and low frequency parameters', async () => {
  const { ctx, imported, state, elements } = setup();
  const record = historyRecord('single');
  await ctx.singleWorkbenchFromHistory(record);
  const single = imported[0].settings.single;
  assert.deepEqual([single.normal_pipeline, single.dual.first_pipeline, single.dual.second_pipeline,
    single.latent.pipeline, single.face_pipeline], Array(5).fill('secondary'));
  assert.deepEqual(single.loras_secondary, record.settings.single.loras_secondary);
  assert.deepEqual(single.secondary_managed_triggers, ['legacy trigger']);
  assert.equal(single.vae_encode.tile_size, 1536);
  assert.equal(single.weight_dtype, 'fp8_e4m3fn');
  assert.equal(single.positive_prompt, 'saved authored prompt');
  assert.equal(single.prefix, '');
  assert.deepEqual(single.lora_prefix_managed_triggers, []);
  assert.equal(state.promptSeed, 77);
  assert.equal(elements.singleSampleSeed.disabled, false);
});

test('history transfer preserves empty authored prompts and honors editable prefix ownership', async () => {
  const { ctx, imported } = setup();
  let record = historyRecord('single');
  record.settings.model_profile = 'moss_image';
  record.single_runtime = { positive: '', negative: '' };
  record.settings.moss_layout = {items: [{ label: 'text', text: 'NORTH', caption: 'ink', bbox: [0, .2, .6, .8] }]};
  await ctx.singleWorkbenchFromHistory(record);
  assert.equal(imported[0].settings.single.positive_prompt, '');
  assert.equal(imported[0].settings.negative_prompt, '');
  assert.deepEqual(imported[0].settings.moss_layout, record.settings.moss_layout);
  record = historyRecord('single');
  record.single_runtime.positive = 'saved prefix, glass bridge';
  await ctx.singleWorkbenchFromHistory(record);
  assert.equal(imported[1].settings.single.prefix, 'saved prefix');
  assert.equal(imported[1].settings.single.positive_prompt, 'glass bridge');
  assert.deepEqual(imported[1].settings.single.lora_prefix_managed_triggers, ['saved prefix']);
});

test('legacy trigger suffixes stay in their own stacks when historical metadata is missing', async () => {
  const { ctx, imported } = setup();
  const record = historyRecord('single');
  record.settings.base_mode = 'dual_sampler';
  record.settings.single.dual.first_pipeline = 'primary';
  delete record.settings.single.secondary_managed_triggers;
  record.single_runtime = {
    positive: 'glass bridge\n\nThe sky clears.',
    effective_positive: {
      primary: 'glass bridge, archived ink\n\nThe sky clears.',
      secondary: 'glass bridge, archived chalk\n\nThe sky clears.',
    },
  };
  await ctx.singleWorkbenchFromHistory(record);
  const restored = imported[0].settings;
  assert.equal(restored.single.positive_prompt, record.single_runtime.positive);
  assert.deepEqual(restored.single.restored_lora_triggers, {
    primary: { files: ['primary.safetensors'], words: ['archived ink'] },
    secondary: { files: ['legacy.safetensors'], words: ['archived chalk'] },
  });
  ctx.singleWorkbenchCheckRestoredTriggers(restored.single, []);
  assert.deepEqual(Object.keys(restored.single.restored_lora_triggers), ['secondary']);
});

test('a failed reference import leaves the current workbench and detail intact', async () => {
  const { ctx, imported, saved } = setup(); const messages = [];
  ctx.request = async () => { throw new Error('原图不可用'); };
  ctx.toast = message => messages.push(message);
  let closed = 0; ctx.motionDialog = () => closed++;
  await ctx.singleWorkbenchFromHistory(historyRecord('random'), true);
  assert.equal(imported.length, 0); assert.equal(saved.length, 0); assert.equal(closed, 0);
  assert.match(messages[0], /原图不可用/);
});

test('closing or changing the detail during reference import prevents a late workbench switch', async () => {
  const { ctx, imported, state } = setup(); let resolve;
  ctx.request = () => new Promise(yes => { resolve = yes; });
  const record = historyRecord('random'); ctx.selectedRecord = record; ctx.detailContext = { origin: 'random' };
  const importing = ctx.singleWorkbenchFromHistory(record, true);
  ctx.detailContext = { origin: 'single' }; state.historyTransferRequest++;
  resolve({ id: 'new-managed-reference' }); await importing;
  assert.equal(imported.length, 0); assert.equal(state.historyTransferBusy, false);
});

test('a cancelled text edit supersedes a slow reference without leaving the reference action disabled', async () => {
  const h = setup();
  const trigger = h.elements.useAsInputImage = {
    disabled: false, setAttribute() { this.busy = true; }, removeAttribute() { this.busy = false; },
  };
  let release;
  h.ctx.request = () => new Promise(done => { release = done; });
  const record = historyRecord('random');
  h.ctx.selectedRecord = record;
  const slow = h.ctx.singleWorkbenchFromHistory(record, true);
  assert.equal(trigger.disabled, true);
  h.state.sessions = { anima: { pending: true } };
  h.ctx.confirm = () => false;
  await h.ctx.singleWorkbenchFromHistory(record);
  release({ id: 'b'.repeat(64), width: 1, height: 1 });
  await slow;
  assert.equal(trigger.disabled, false);
  assert.equal(trigger.busy, false);
  assert.deepEqual(h.imported, []);
  assert.deepEqual(h.saved, []);
});

test('reference import finishes before committing the destination workbench', async () => {
  const { ctx, imported } = setup(); let resolve; const events = [];
  ctx.request = () => new Promise(yes => { resolve = yes; });
  ctx.singleWorkbenchSetInput = image => events.push(`input:${image.id}`);
  ctx.revealHistoryWorkbench = () => events.push('reveal');
  const importing = ctx.singleWorkbenchFromHistory(historyRecord('random'), true);
  assert.equal(imported.length, 0);
  const id = 'a'.repeat(64);
  resolve({ id, width: 192, height: 128 }); await importing;
  assert.equal(imported.length, 1); assert.deepEqual(events, ['input:' + id, 'reveal']);
});

test('restoring single history makes the fixed seed editable before persisting', () => {
  const { ctx, state, elements, layouts, saved } = setup();
  ctx.singleWorkbenchRestoreHistory(historyRecord('single'));
  assert.equal(elements.singleSeedMode.value, 'fixed');
  assert.equal(elements.singleSampleSeed.value, 4444);
  assert.equal(elements.singleSampleSeed.disabled, false);
  assert.equal(state.promptSeed, 77);
  assert.deepEqual(layouts, [{ mode: 'fixed', seed: 4444 }]);
  assert.deepEqual(saved, [{ seed: 4444, disabled: false }]);
  assert.equal(state.single.prefix, 'saved prefix');
  assert.deepEqual(state.single.lora_prefix_managed_triggers, ['saved prefix']);
});

test('rolling a new seed changes random mode to an editable fixed seed', () => {
  const { ctx, elements, layouts } = setup();
  const registration = source.split('\n').find(line => line.includes('getElementById("singleRollSeed").addEventListener'));
  assert.ok(registration, 'roll-seed click handler registration');
  vm.runInContext(registration, ctx);
  elements.singleRollSeed.click();
  assert.equal(elements.singleSeedMode.value, 'fixed');
  assert.equal(elements.singleSampleSeed.value, 9090);
  assert.equal(elements.singleSampleSeed.disabled, false);
  assert.deepEqual(layouts, [{ mode: 'fixed', seed: 9090 }]);
});

test('changing the main model cancels an in-flight upload but preserves reference restoration and random mode', () => {
  const { ctx, state } = setup();
  let change, cancellations = 0;
  ctx.ui.model_name = { addEventListener(name, callback) { assert.equal(name, 'change'); change = callback; } };
  ctx.singleWorkbenchCancelInput = () => { cancellations++; state.inputBusy = ''; };
  const registration = source.split('\n').find(line => line.includes('ui.model_name.addEventListener("change"'));
  assert.ok(registration, 'main-model change handler registration');
  vm.runInContext('const state = singleWorkbenchState;', ctx);
  vm.runInContext(registration, ctx);
  state.single.input_image_id = 'existing-reference';
  state.inputBusy = 'upload';
  change();
  assert.equal(cancellations, 1);
  assert.equal(state.inputBusy, '');
  assert.equal(state.single.input_image_id, 'existing-reference');
  state.inputBusy = 'restore';
  change();
  assert.equal(cancellations, 1);
  assert.equal(state.inputBusy, 'restore');
  state.inputBusy = '';
  change();
  assert.equal(cancellations, 1);
  state.mode = 'random';
  state.inputBusy = 'upload';
  change();
  assert.equal(cancellations, 1);
});


test('restoring random history loads its image seed without freezing future random prompts', () => {
  const { ctx, state, elements } = setup();
  ctx.singleWorkbenchRestoreHistory({ ...historyRecord('random'), sample_seed: 0 });
  assert.equal(elements.singleSeedMode.value, 'fixed'); assert.equal(elements.singleSampleSeed.value, 0);
  assert.equal(state.mode, 'random');
  assert.deepEqual(plain(ctx.singleWorkbenchSeeds()), { sample_seed: 0 });
});

test('history transfer maps random zero-negative into the new primary route and preserves single asymmetry', async () => {
  for (const workbench of ['random', 'single']) for (const zero of [false, true]) {
    const { ctx, imported } = setup();
    const record = historyRecord(workbench);
    record.settings.zero_negative = zero;
    record.settings.single.zero_negative = !zero;
    record.settings.single.secondary_zero_negative = zero;
    const before = plain(record);
    await ctx.singleWorkbenchFromHistory(record);
    assert.equal(imported[0].settings.single.zero_negative, workbench === 'random' ? zero : !zero);
    assert.equal(imported[0].settings.single.secondary_zero_negative, workbench === 'random' ? false : zero);
    assert.deepEqual(record, before);
  }
});
