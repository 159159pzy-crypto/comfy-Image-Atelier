const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const crypto = require('node:crypto').webcrypto;
const read = file => fs.readFileSync(path.join(__dirname, '../static', file), 'utf8');
const plain = value => JSON.parse(JSON.stringify(value));
const tick = () => new Promise(setImmediate);
const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return { promise, resolve, reject }; };
const metadata = (overrides = {}) => ({ source: 'metadata', format: 'A1111', text: 'a quiet forest', negative: 'blur', parameters: { Seed: '123' }, candidates: [], warnings: [], ...overrides });
const asset = (id = 'image-a', details = metadata()) => ({ id, filename: `${id}.png`, width: 640, height: 480, size: 100, image_url: `/api/prompt-images/${id}/image`, metadata: details });
const referenceAsset = id => ({ id, filename: `${id}.png`, width: 640, height: 480, image_url: `/api/input-images/${id}/image` });
const file = name => ({ name: name || 'test.png', type: 'image/png', size: 100 });
const response = (value, ok = true) => ({ ok, json: async () => value });
function target(id = '') {
  const handlers = {}, attributes = {}, classes = new Set();
  return { id, value: '', hidden: false, disabled: false, files: [], textContent: '', listeners: handlers,
    classList: { toggle(name, on) { if (on) classes.add(name); else classes.delete(name); }, contains: name => classes.has(name) },
    setAttribute(name, value) { attributes[name] = String(value); }, getAttribute(name) { return name === 'src' ? this.src : attributes[name]; },
    removeAttribute(name) { delete attributes[name]; if (name === 'src') delete this.src; },
    replaceChildren(...options) { this.options = options; }, focus() { this.focused = true; },
    append(...children) { this.children = [...(this.children || []), ...children]; },
    addEventListener(name, fn) { (handlers[name] ||= []).push(fn); },
    emit(name, data = {}) { const event = { type: name, target: this, preventDefault() { this.prevented = true; }, stopPropagation() { this.stopped = true; }, ...data }; for (const fn of handlers[name] || []) fn(event); return event; },
    dispatchEvent(event) { this.emit(event.type); },
  };
}
function setup({ saved = null, request, fetch, leaseRequest } = {}) {
  const elements = {}, element = id => elements[id] ||= target(id), calls = [], uploads = [], storage = new Map(), timers = [], leaseTimers = [], leases = [];
  if (saved) storage.set(`anima-studio:prompt-reverse:v${saved.version || 1}`, JSON.stringify(saved));
  element('single_positive_prompt').value = 'current body'; element('singleNegative').value = 'current negative';
  const options = { available: true, services: [{ id: 'service', name: 'Service', models: [{ name: 'vision' }] }], templates: ['anima', 'krea2'].map(profile => ({ id: `builtin:reverse:${profile}`, name: profile })), defaults: { anima: 'builtin:reverse:anima', krea2: 'builtin:reverse:krea2' }, methods: { metadata: { available: true }, vision: { available: true }, tagger: { available: true, models: [{ name: 'pixai-tagger-v0.9-timm', state: 'ready' }] } } };
  const document = Object.assign(target(), { getElementById: element, createElement: tag => ({ ...target(), tagName: tag.toUpperCase() }), hidden: false, querySelector: () => null });
  const ctx = vm.createContext({ console, document, window: target(), crypto, AbortController, AbortSignal, Event: function(type) { this.type = type; },
    profile: 'anima', currentProfile: () => ctx.profile, singleWorkbenchActive: () => true, imagePreview: { phase: 'closed' },
    singleWorkbenchState: { mode: 'single', single: { input_image_id: 'reference-untouched' }, generationMode: 'img2img' },
    localStorage: { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key) },
    setTimeout: (fn, delay) => { const timer = { fn, delay, cancelled: false }; if (delay === 60_000) leaseTimers.push(timer); else timers.push(fn); return timer; }, clearTimeout(timer) { if (timer) timer.cancelled = true; }, schedulePersist() {},
    Option: function(name, id) { this.text = name; this.value = id; }, FormData: class { append(name, value) { this.name = name; this.file = value; } },
    navigator: { clipboard: { writeText: async text => { ctx.copied = text; } } },
    request: async (url, init) => {
      calls.push({ url, init });
      if (request) return request(url, init);
      if (url === '/api/prompt-tagger/options') return plain(options.methods.tagger);
      if (url === '/api/prompt-assistant/options?kind=reverse&include_tagger=0') {
        const vision = plain(options); delete vision.methods.tagger; return vision;
      }
      if (url.startsWith('/api/prompt-images/')) return asset(url.split('/').at(-1));
      return { id: 'job', status: 'completed', result: metadata() };
    },
    fetch: async (url, init) => { uploads.push({ url, init }); return fetch ? fetch(url, init) : response(asset()); },
  });
  let businessRequest = ctx.request;
  Object.defineProperty(ctx, 'request', {
    get: () => async (url, init) => {
      if (url.startsWith('/api/prompt-images/leases/') && init?.method === 'PUT') {
        const call = { url, init, payload: JSON.parse(init.body) }; calls.push(call); leases.push(call);
        return leaseRequest ? leaseRequest(call) : { revision: call.payload.revision, expires_at: 600, missing_image_ids: [] };
      }
      return businessRequest(url, init);
    },
    set: value => { businessRequest = value; },
  });
  for (const name of ['single-input.js', 'prompt-reverse.js', 'prompt-assistant.js']) vm.runInContext(read(name), ctx);
  ctx.initializePromptReverse();
  const state = vm.runInContext('promptReverseState', ctx);
  ctx.promptReverseSetMode('reverse');
  const configure = (image = asset(), profile = ctx.profile) => { const draft = ctx.promptReverseDraft(profile); Object.assign(draft, { imageId: image.id, image, method: image.metadata?.source === 'none' ? 'vision' : 'metadata', service: 'service', model: 'vision', template: `builtin:reverse:${profile}` }); return draft; };
  return { ctx, elements, element, state, configure, calls, uploads, storage, timers, leaseTimers, leases, options, document };
}
function referenceControls(ctx) {
  ctx.singleWorkbenchActive = () => ctx.singleWorkbenchState.mode === 'single';
  ctx.singleWorkbenchRenderMode = () => ctx.promptReverseRender();
  ctx.updateRepairControls = () => {};
  ctx.ui = { base_mode: { value: 'dual_sampler' }, model_name: { value: 'selected model' }, width: { value: 832 }, height: { value: 1152 } };
  const state = ctx.singleWorkbenchState;
  state.inputImage = referenceAsset(state.single.input_image_id);
  state.single.denoise = .43;
  state.single.resize_mode = 'pad';
  return state;
}

test('metadata upload extracts automatically without AI configuration and keeps generation untouched', async () => {
  const { ctx, calls, uploads, elements } = setup({ request: async (url) => url.includes('/options') ? { available: false, services: [], templates: [], reason: 'not configured' } : { id: 'metadata-job', status: 'completed', result: metadata() } });
  await tick(); assert.equal(await ctx.promptReverseAcceptInput([file()]), true);
  const draft = ctx.promptReverseDraft();
  assert.equal(draft.result, 'a quiet forest'); assert.equal(draft.negative, 'blur'); assert.equal(draft.source, 'metadata');
  assert.equal(uploads[0].url, '/api/prompt-images');
  const posts = calls.filter(item => item.init?.method === 'POST'); assert.equal(posts.length, 1);
  assert.deepEqual(JSON.parse(posts[0].init.body), { kind: 'reverse', method: 'metadata', model_profile: 'anima', image_id: 'image-a' });
  assert.equal(elements.single_positive_prompt.value, 'current body'); assert.equal(elements.singleNegative.value, 'current negative');
  assert.equal(ctx.singleWorkbenchState.single.input_image_id, 'reference-untouched'); assert.equal(ctx.singleWorkbenchState.generationMode, 'img2img');
});

test('reverse image becomes the image-to-image reference only after an explicit successful transfer', async () => {
  const { ctx, configure, elements, element } = setup(); await tick();
  const state = referenceControls(ctx), gate = deferred(), imports = [];
  state.generationMode = 'txt2img'; state.single.input_image_id = ''; state.inputImage = null;
  ctx.request = async (url, init) => { imports.push({ url, init }); return gate.promise; };
  ctx.promptReverseRender();
  assert.equal(element('reverseUseInput').hidden, true);
  const draft = configure(asset('source-photo'));
  draft.result = 'independent reverse result';
  ctx.promptReverseRender();
  assert.equal(elements.reverseUseInput.hidden, false);
  assert.equal(elements.reverseUseInput.textContent, '用作图生图参考');
  elements.reverseUseInput.emit('click');
  assert.equal(await ctx.promptReverseUseInput(), false, 'a pending transfer has one owner');
  assert.equal(imports.length, 1);
  assert.equal(imports[0].url, '/api/input-images/from-prompt');
  assert.equal(imports[0].init.method, 'POST');
  assert.deepEqual(JSON.parse(imports[0].init.body), { image_id: 'source-photo' });
  assert.equal(elements.reverseUseInput.disabled, true);
  assert.match(elements.reverseImageStatus.textContent, /正在保存/);
  assert.equal(state.generationMode, 'txt2img');
  assert.equal(state.single.input_image_id, '');

  gate.resolve(referenceAsset('durable-photo')); await tick();
  assert.equal(state.generationMode, 'img2img');
  assert.equal(state.inputImage.id, 'durable-photo');
  assert.equal(state.single.input_image_id, 'durable-photo');
  assert.equal(ctx.ui.base_mode.value, 'normal');
  assert.equal(state.single.denoise, .43); assert.equal(state.single.resize_mode, 'pad');
  assert.equal(ctx.ui.model_name.value, 'selected model');
  assert.equal(ctx.ui.width.value, 832); assert.equal(ctx.ui.height.value, 1152);
  assert.equal(elements.single_positive_prompt.value, 'current body');
  assert.equal(elements.singleNegative.value, 'current negative');
  assert.equal(draft.imageId, 'source-photo'); assert.equal(draft.result, 'independent reverse result');
  assert.equal(elements.reverseUseInput.disabled, false);
  assert.equal(elements.reverseUseInput.textContent, '替换图生图参考');
  assert.match(elements.reverseImageStatus.textContent, /已用作图生图参考/);
});

test('failed or malformed reference import keeps the existing image and allows an explicit replacement', async () => {
  const { ctx, configure, elements } = setup(); await tick();
  const state = referenceControls(ctx);
  configure(asset('reverse-photo')); ctx.promptReverseRender();
  assert.equal(elements.reverseUseInput.textContent, '替换图生图参考');
  ctx.request = async () => { throw new Error('反推图片已过期'); };
  assert.equal(await ctx.promptReverseUseInput(), false);
  assert.match(elements.reverseImageStatus.textContent, /反推图片已过期/);
  ctx.request = async () => null;
  assert.equal(await ctx.promptReverseUseInput(), false);
  assert.match(elements.reverseImageStatus.textContent, /参考图信息无效/);
  assert.equal(state.single.input_image_id, 'reference-untouched');
  assert.equal(state.generationMode, 'img2img');
  assert.equal(state.single.denoise, .43);
  ctx.request = async () => referenceAsset('replacement');
  assert.equal(await ctx.promptReverseUseInput(), true);
  assert.equal(state.single.input_image_id, 'replacement');
});

test('late reverse image transfer cannot overwrite another context or a newer reference selection', async t => {
  const cases = [
    ['profile', ({ ctx }) => { ctx.profile = 'krea2'; }],
    ['workbench', ({ ctx }) => { ctx.singleWorkbenchState.mode = 'random'; }],
    ['reverse image', ({ ctx, configure }) => { ctx.promptReverseRemove(); configure(asset('new-image')); }],
    ['desk tab', ({ ctx }) => { ctx.promptReverseSetMode('rewrite'); ctx.promptReverseSetMode('reverse'); }],
    ['reference selection', ({ ctx }) => { ctx.singleWorkbenchSetInput(referenceAsset('newer-reference')); }],
    ['asynchronous history transfer', ({ ctx }) => { ctx.singleWorkbenchState.settingsImportRequest = 1; }],
  ];
  for (const [name, change] of cases) await t.test(name, async () => {
    const ui = setup(); await tick();
    const { ctx, configure } = ui, state = referenceControls(ctx), gate = deferred();
    configure(asset('old-image'));
    let signal;
    ctx.request = async (_url, init) => { signal = init.signal; return gate.promise; };
    const pending = ctx.promptReverseUseInput();
    change(ui);
    gate.resolve(referenceAsset('late-reference'));
    assert.equal(await pending, false);
    assert.equal(state.single.input_image_id, name === 'reference selection' ? 'newer-reference' : 'reference-untouched');
    if (name === 'reverse image' || name === 'desk tab') assert.equal(signal.aborted, true);
  });
});

test('a direct reference upload takes precedence as soon as it starts', async () => {
  const { ctx, configure } = setup(); await tick();
  const state = referenceControls(ctx), copied = deferred(), uploaded = deferred();
  configure(asset('reverse-photo'));
  ctx.request = () => copied.promise;
  ctx.fetch = () => uploaded.promise;
  const transfer = ctx.promptReverseUseInput();
  const newer = ctx.singleWorkbenchAcceptInput([file('newer.png')]);
  copied.resolve(referenceAsset('obsolete-reference'));
  assert.equal(await transfer, false);
  assert.equal(state.single.input_image_id, 'reference-untouched');
  uploaded.resolve(response(referenceAsset('newer-reference')));
  assert.equal(await newer, true);
  assert.equal(state.single.input_image_id, 'newer-reference');
});

test('metadata images run the selected models and preserve all three results across profiles and reloads', async () => {
  const ui = setup(); await tick();
  const { ctx, calls, elements } = ui;
  const results = {
    metadata: metadata(),
    vision: metadata({ source: 'ai', text: 'visual description', negative: '', parameters: {} }),
    tagger: metadata({ source: 'tagger', text: 'forest, tree', negative: '', parameters: {} }),
  };
  ctx.request = async (url, init) => {
    calls.push({ url, init });
    const payload = JSON.parse(init.body);
    return { id: `${payload.model_profile}-${payload.method}`, status: 'completed', result: results[payload.method] };
  };
  for (const profile of ['anima', 'krea2']) {
    ctx.profile = profile;
    await ctx.promptReverseAcceptInput([file()]);
    const draft = ctx.promptReverseDraft();
    assert.equal(draft.method, 'metadata'); assert.equal(draft.result, results.metadata.text);
    for (const method of ['vision', 'tagger']) {
      const before = calls.filter(item => item.url === '/api/prompt-jobs').length;
      ctx.promptReverseSetMethod(method);
      assert.equal(calls.filter(item => item.url === '/api/prompt-jobs').length, before);
      assert.equal(elements.reverseStart.disabled, false);
      await ctx.promptReverseStart();
      assert.equal(draft.method, method); assert.equal(draft.jobMethod, method);
      assert.equal(draft.source, results[method].source); assert.equal(draft.result, results[method].text);
      assert.equal(draft.negative, ''); assert.deepEqual(plain(draft.parameters), {});
    }
    ctx.promptReverseSetMethod('metadata');
    assert.equal(draft.result, results.metadata.text); assert.equal(draft.negative, 'blur');
    assert.deepEqual(plain(draft.parameters), { Seed: '123' });
  }
  const posts = calls.filter(item => item.url === '/api/prompt-jobs').map(item => JSON.parse(item.init.body));
  assert.deepEqual(posts.map(item => item.method), ['metadata', 'vision', 'tagger', 'metadata', 'vision', 'tagger']);
  assert.deepEqual(posts.map(item => item.model_profile), ['anima', 'anima', 'anima', 'krea2', 'krea2', 'krea2']);
  assert.equal(posts[1].service_id, 'service'); assert.equal(posts[1].model_name, 'vision'); assert.equal(posts[1].seed, 'random');
  assert.equal(posts[2].tagger.model, 'pixai-tagger-v0.9-timm');
  assert.equal(elements.single_positive_prompt.value, 'current body'); assert.equal(elements.singleNegative.value, 'current negative');
  assert.equal(ctx.singleWorkbenchState.single.input_image_id, 'reference-untouched');
  const restored = setup({ saved: JSON.parse(ui.storage.get('anima-studio:prompt-reverse:v2')) });
  await tick(); await tick();
  for (const profile of ['anima', 'krea2']) {
    restored.ctx.profile = profile;
    for (const method of ['metadata', 'vision', 'tagger']) {
      restored.ctx.promptReverseSetMethod(method);
      assert.equal(restored.ctx.promptReverseDraft().result, results[method].text);
      assert.equal(restored.ctx.promptReverseDraft().source, results[method].source);
      assert.equal(restored.elements.reverseReplace.disabled, false);
    }
  }
  assert.equal(restored.calls.filter(item => item.init?.method === 'POST').length, 0);
});

test('unselected metadata candidates do not block either model or lose the metadata choices', async () => {
  for (const method of ['vision', 'tagger']) {
    const { ctx, configure, elements } = setup(); await tick();
    const details = metadata({ text: '', candidates: [
      { id: 'first', label: 'First', text: 'first prompt' },
      { id: 'second', label: 'Second', text: 'second prompt' },
    ] });
    const draft = configure(asset('multiple', details));
    ctx.promptReverseApplyResult(draft, details); ctx.promptReverseRender();
    assert.equal(elements.reverseReplace.disabled, true);
    let submitted;
    ctx.request = async (_url, init) => {
      submitted = JSON.parse(init.body);
      return { id: 'model-job', status: 'completed', result: { source: method === 'vision' ? 'ai' : 'tagger', text: 'new recognition' } };
    };
    ctx.promptReverseSetMethod(method); await ctx.promptReverseStart();
    assert.equal(submitted.method, method); assert.equal(draft.method, method);
    assert.equal(draft.result, 'new recognition'); assert.equal(elements.reverseReplace.disabled, false);
    ctx.promptReverseSetMethod('metadata');
    assert.equal(draft.result, ''); assert.equal(draft.candidate, '');
    assert.deepEqual(plain(draft.candidates), details.candidates); assert.equal(elements.reverseReplace.disabled, true);
  }
});

test('image without metadata waits for explicit method and start, then polls exactly one model job', async () => {
  const { ctx, calls, timers } = setup({ fetch: async () => response(asset('plain', { source: 'none' })) });
  await tick(); let reads = 0;
  ctx.request = async (url, init) => { calls.push({ url, init }); if (init && JSON.parse(init.body).method === 'metadata') return { id: 'metadata-job', status: 'completed', result: { source: 'none', outcome: 'no_metadata' } }; return init ? { id: 'ai-job', status: 'queued' } : ++reads === 1 ? { status: 'running' } : { status: 'completed', result: metadata({ source: 'ai', format: 'AI', text: 'visual description' }) }; };
  await ctx.promptReverseAcceptInput([file()]);
  assert.equal(ctx.promptReverseDraft().busy, false); assert.equal(timers.length, 0);
  assert.equal(ctx.promptReverseDraft().method, 'metadata'); assert.match(ctx.promptReverseDraft().status, /开始识别/);
  ctx.promptReverseSetMethod('vision'); assert.equal(calls.filter(item => item.init?.method === 'POST').length, 1);
  await ctx.promptReverseStart();
  assert.equal(ctx.promptReverseDraft().busy, true); assert.equal(timers.length, 1);
  await timers[0]();
  assert.equal(ctx.promptReverseDraft().result, 'visual description'); assert.equal(ctx.promptReverseDraft().source, 'ai');
  const posts = calls.filter(item => item.init?.method === 'POST').map(item => JSON.parse(item.init.body));
  assert.deepEqual(posts.map(item => item.method), ['metadata', 'vision']);
  assert.equal(posts[1].seed, 'random');
});

test('unconfigured AI retains the image and gives an actionable message without a job', async () => {
  const { ctx, calls } = setup({ fetch: async () => response(asset('plain', { source: 'none' })), request: async url => url.includes('/options') ? { services: [], templates: [], reason: '请配置视觉服务' } : { id: 'metadata-job', status: 'completed', result: { source: 'none', outcome: 'no_metadata' } } });
  await tick(); await ctx.promptReverseAcceptInput([file()]);
  ctx.promptReverseSetMethod('vision'); await ctx.promptReverseStart();
  assert.equal(ctx.promptReverseDraft().imageId, 'plain'); assert.match(ctx.promptReverseDraft().status, /配置视觉服务/);
  assert.equal(calls.filter(item => item.url === '/api/prompt-jobs' && item.init?.method === 'POST').length, 1);
});

test('unavailable vision service blocks AI with its reason while metadata remains readable', async () => {
  const { ctx, configure, state, options, elements, calls } = setup(); await tick();
  const draft = configure(asset('plain', { source: 'none' }));
  state.options = { ...options, methods: { ...options.methods, vision: { available: false, reason: '请配置视觉模型' } } };
  ctx.promptReverseRender(); assert.equal(elements.reverseStart.disabled, true);
  assert.equal(ctx.promptReverseIssue(draft), '请配置视觉模型');
  await ctx.promptReverseStart(); assert.equal(calls.filter(item => item.init).length, 0);
  draft.image = asset(); draft.imageId = draft.image.id;
  ctx.promptReverseRender(); assert.equal(elements.reverseStart.disabled, true);
  await ctx.promptReverseStart(); assert.equal(calls.filter(item => item.init).length, 0);
  assert.equal(draft.method, 'vision');
  ctx.promptReverseSetMethod('metadata');
  ctx.promptReverseRender(); assert.equal(elements.reverseStart.disabled, false);
  await ctx.promptReverseStart(); assert.equal(draft.result, 'a quiet forest');
});

test('vision and MOSS choices never wait on ComfyUI, even when stale tagger responses arrive last', async () => {
  const stalled = deferred(), latest = deferred();
  const { ctx, state, configure, calls, elements, options } = setup({
    request: async url => url === '/api/prompt-tagger/options' ? stalled.promise : {
      available: true, templates: [{ id: 'builtin:reverse:anima' }], methods: { vision: { available: true } },
      services: [{ id: 'service', models: [{ name: 'first' }, { name: 'vision', is_default: true }] }],
    },
  });
  await tick();
  assert.ok(calls.some(item => item.url === '/api/prompt-assistant/options?kind=reverse&include_tagger=0'));
  assert.equal(ctx.promptReverseDraft().model, 'vision');
  assert.equal(ctx.promptVisionServiceIssue(ctx.promptReverseDraft('moss_image')), '');
  const draft = configure(asset('plain', { source: 'none' }));
  ctx.promptReverseRender();
  assert.equal(elements.reverseStart.disabled, false);
  assert.match(ctx.promptReverseIssue(draft, 'tagger'), /正在读取/);
  ctx.request = async url => url === '/api/prompt-tagger/options' ? latest.promise : options;
  await ctx.promptReverseLoadOptions();
  latest.reject(new Error('本地标签不可用')); await tick();
  stalled.resolve({ available: true }); await tick();
  assert.equal(state.options.methods.tagger.reason, '本地标签不可用');
  assert.equal(elements.reverseStart.disabled, false);
  assert.equal(ctx.promptVisionServiceIssue(ctx.promptReverseDraft('moss_image')), '');
  ctx.promptReverseEdit('model', 'removed');
  await ctx.promptReverseLoadOptions();
  assert.equal(elements.reverseModel.value, 'removed');
  assert.equal(elements.reverseModel.options.at(-1).disabled, true);
  assert.match(ctx.promptReverseIssue(draft), /视觉模型已不可用/);
  assert.equal(elements.reverseStart.disabled, true);
});

test('tagger is independently ready when vision configuration fails', async () => {
  const vision = deferred();
  const { ctx, configure, elements } = setup({ request: async url => url === '/api/prompt-tagger/options'
    ? { available: true, models: [{ name: 'pixai-tagger-v0.9-timm', state: 'ready' }] } : vision.promise });
  await tick();
  const draft = configure(asset('plain', { source: 'none' }));
  ctx.promptReverseSetMethod('tagger');
  assert.equal(elements.reverseStart.disabled, false);
  vision.reject(new Error('无法读取视觉配置')); await tick();
  assert.equal(elements.reverseStart.disabled, false);
  assert.equal(ctx.promptReverseIssue(draft, 'vision'), '无法读取视觉配置');
});

test('metadata upload does not wait for pending model choices and never submits a model job', async () => {
  const choices = deferred(), requests = [];
  const { ctx, options } = setup({ fetch: async () => response(asset('plain', { source: 'none' })), request: (url, init) => { requests.push({ url, init }); return url.includes('/options') ? choices.promise : Promise.resolve({ id: 'metadata-job', status: 'completed', result: { source: 'none', outcome: 'no_metadata' } }); } });
  await ctx.promptReverseAcceptInput([file()]);
  assert.equal(ctx.promptReverseRuntime().uploading, false); assert.equal(ctx.promptReverseDraft().busy, false);
  assert.equal(requests.filter(item => item.init).length, 1); assert.equal(ctx.promptReverseDraft().imageId, 'plain');
  assert.match(ctx.promptReverseDraft().status, /选择/); choices.resolve(options); await tick();
  assert.equal(requests.filter(item => item.init).length, 1);
});

test('multiple metadata candidates require explicit choice; positive and negative import undo independently', async () => {
  const { ctx, configure, elements } = setup(); await tick(); const draft = configure();
  ctx.promptReverseApplyResult(draft, metadata({ text: '', candidates: [{ id: 'a', label: 'A', text: 'first', negative: 'bad first', parameters: { Seed: 1 } }, { id: 'b', label: 'B', text: 'second', negative: 'bad second', parameters: { Seed: 2 } }] }));
  ctx.promptReverseRender(); assert.equal(elements.reverseReplace.disabled, true); assert.equal(draft.result, '');
  ctx.promptReverseAdopt('replace'); assert.equal(elements.single_positive_prompt.value, 'current body');
  ctx.promptReverseSelectCandidate('b'); assert.equal(draft.result, 'second');
  ctx.promptReverseAdopt('append'); ctx.promptReverseAdopt('replace', true);
  assert.equal(elements.single_positive_prompt.value, 'current body\n\nsecond'); assert.equal(elements.singleNegative.value, 'bad second');
  ctx.promptReverseUndo(true); assert.equal(elements.singleNegative.value, 'current negative');
  ctx.promptReverseUndo(); assert.equal(elements.single_positive_prompt.value, 'current body');
  ctx.promptReverseAdopt('replace'); elements.single_positive_prompt.value = 'new work'; ctx.promptReverseUndo(); assert.equal(elements.single_positive_prompt.value, 'new work');
  await ctx.promptReverseCopy(true); assert.equal(ctx.copied, 'bad second');
});

test('native encoder text replaces fields exactly, including blank negative, and supports undo', async () => {
  const { ctx, configure, elements } = setup(); await tick(); const draft = configure();
  const text = '  North gate.  \nSecond line.  ';
  ctx.promptReverseApplyResult(draft, metadata({ candidates: [
    { id: 'anima:primary', label: 'MOSS', encoder_input: true, text, negative: '', parameters: {} },
  ] }));
  ctx.promptReverseRender();
  assert.equal(elements.reverseNegativeReplace.disabled, false);
  ctx.promptReverseAdopt('replace'); ctx.promptReverseAdopt('replace', true);
  assert.equal(elements.single_positive_prompt.value, text);
  assert.equal(elements.singleNegative.value, '');
  ctx.promptReverseUndo(true);
  assert.equal(elements.singleNegative.value, 'current negative');
  ctx.promptReverseEdit('result', '');
  ctx.promptReverseAdopt('replace');
  assert.equal(elements.single_positive_prompt.value, '');
});

test('parameter table uses Chinese labels, deduplicates equal aliases and keeps unsafe text and large seeds literal', async () => {
  const { ctx, elements } = setup(); await tick();
  const seed = '18446744073709551615', injection = '<img src=x onerror=alert(1)>', long = 'detail '.repeat(80);
  ctx.promptReverseRenderParameters({ Seed: seed, sample_seed: seed, seed: '2', Steps: 24, model_name: injection, custom: { message: injection }, long, unknown: 'kept' });
  const rows = elements.reverseParameters.options;
  assert.equal(rows.length, 7);
  assert.equal(rows[0].children[0].textContent, '图像种子'); assert.equal(rows[0].children[1].textContent, seed);
  assert.equal(rows[1].children[0].textContent, '图像种子（seed）'); assert.equal(rows[1].children[1].textContent, '2');
  assert.equal(rows[2].children[0].textContent, '采样步数');
  assert.equal(rows[3].children[0].textContent, '模型'); assert.equal(rows[3].children[1].textContent, injection);
  assert.equal(rows[3].children[1].innerHTML, undefined);
  const details = rows[4].children[1].children[0];
  assert.equal(details.tagName, 'DETAILS'); assert.equal(details.open, undefined);
  assert.equal(details.children[1].textContent, JSON.stringify({ message: injection }, null, 2));
  assert.equal(rows[5].children[1].children[0].children[1].textContent, long);
  assert.equal(rows[6].children[0].textContent, 'unknown'); assert.equal(rows[6].children[1].textContent, 'kept');
});

test('LoRA metadata rows show flags and separate strengths with literal filenames', async () => {
  const { ctx, elements } = setup(); await tick();
  const name = '<img src=x onerror=alert(1)>';
  ctx.promptReverseRenderParameters({ loras: { __value__: [] }, lora_entries: [
    { name, enabled: true, applied: true, strength_model: 0, strength_clip: -1, source_node: '12', source_type: 'Loader' },
    { name: 'off', enabled: false, applied: false, strength_model: .5, strength_clip: .5 },
    { name: 'zero', enabled: true, applied: false, strength_model: 0, strength_clip: 0 },
  ] });
  const rows = elements.reverseParameters.options;
  assert.equal(rows.length, 1);
  const items = rows[0].children[1].children[0].children;
  assert.deepEqual(items.map(x => x.textContent), [name + ' · 已应用 · Model 0 · CLIP -1',
    'off · 已禁用 · Model 0.5 · CLIP 0.5', 'zero · 已启用，此分支未生效 · Model 0 · CLIP 0']);
  assert.equal(items[0].title, 'Loader · 节点 12');
});

test('oversized positive, negative and appended results cannot corrupt generation fields', async () => {
  const { ctx, configure, elements } = setup(); await tick(); const draft = configure();
  ctx.promptReverseApplyResult(draft, metadata({ text: 'x'.repeat(20001), negative: 'y'.repeat(20001) }));
  ctx.promptReverseAdopt('replace'); ctx.promptReverseAdopt('replace', true);
  assert.equal(elements.single_positive_prompt.value, 'current body'); assert.equal(elements.singleNegative.value, 'current negative');
  assert.match(draft.status, /20,000/); assert.equal(draft.undo, null); assert.equal(draft.negativeUndo, null);
  ctx.promptReverseEdit('result', 'z'); elements.single_positive_prompt.value = 'a'.repeat(20000); ctx.promptReverseAdopt('append');
  assert.equal(elements.single_positive_prompt.value.length, 20000);
  ctx.promptReverseEdit('result', '😀'.repeat(20000)); ctx.promptReverseAdopt('replace');
  assert.equal(Array.from(elements.single_positive_prompt.value).length, 20000);
});

test('late upload cannot replace the newest image and removing during upload invalidates response', async () => {
  const first = deferred(), second = deferred(); let index = 0;
  const { ctx, uploads } = setup({ fetch: () => ++index === 1 ? first.promise : second.promise }); await tick();
  const old = ctx.promptReverseAcceptInput([file('old.png')]), fresh = ctx.promptReverseAcceptInput([file('new.png')]);
  second.resolve(response(asset('new'))); await fresh;
  first.resolve(response(asset('old'))); await old;
  assert.equal(ctx.promptReverseDraft().imageId, 'new'); assert.equal(uploads[0].init.signal.aborted, true);
  const pending = deferred(); ctx.fetch = () => pending.promise;
  const removing = ctx.promptReverseAcceptInput([file()]); ctx.promptReverseRemove(); pending.resolve(response(asset('late'))); await removing;
  assert.equal(ctx.promptReverseDraft().imageId, '');
});

test('late completion remains with its profile and editing the preview prevents overwrite', async () => {
  const { ctx, configure, elements } = setup(); await tick(); const draft = configure(asset('plain', { source: 'none' })), gate = deferred();
  ctx.request = async (_url, init) => init ? { id: 'ai-job', status: 'queued' } : gate.promise;
  const pending = ctx.promptReverseStart(); await tick(); ctx.profile = 'krea2'; const other = configure(asset('other'), 'krea2'); other.result = 'Krea preview'; ctx.promptReverseRender();
  gate.resolve({ status: 'completed', result: metadata({ source: 'ai' }) }); await pending;
  assert.equal(draft.result, 'a quiet forest'); assert.equal(elements.reverseResult.value, 'Krea preview');
  ctx.profile = 'anima'; const gate2 = deferred(); ctx.request = async (_url, init) => init ? { id: 'ai-job-2', status: 'queued' } : gate2.promise;
  const second = ctx.promptReverseStart(); await tick(); ctx.promptReverseEdit('result', 'manually edited'); gate2.resolve({ status: 'completed', result: metadata({ source: 'ai', text: 'obsolete' }) }); await second;
  assert.equal(draft.result, 'manually edited'); assert.equal(draft.busy, false);
});

test('cancel during job creation cancels returned id and discards completed output', async () => {
  const { ctx, configure, calls } = setup(); await tick(); const draft = configure(), gate = deferred();
  ctx.request = (url, init) => { calls.push({ url, init }); return url === '/api/prompt-jobs' ? gate.promise : Promise.resolve({}); };
  const pending = ctx.promptReverseStart(); await ctx.promptReverseCancel();
  gate.resolve({ id: 'late-job', status: 'completed', result: metadata() }); await pending;
  assert.ok(calls.some(item => item.url === '/api/prompt-jobs/late-job/cancel')); assert.equal(draft.result, ''); assert.equal(draft.busy, false);
});

test('cancelled recognition shows unconfirmed remote execution without adopting a result', async () => {
  const { ctx, configure } = setup(); await tick();
  const draft = configure(asset('image-a', { source: 'none' }));
  draft.result = 'previous preview';
  ctx.request = async (_url, init) => init ? { id: 'cancelled-job', status: 'queued' } : {
    status: 'cancelled', error: '提示词处理已取消', cancel_state: 'unconfirmed',
    cancel_warning: '远端任务可能继续执行，请在 ComfyUI 中检查', result: metadata({ text: 'must not adopt' }),
  };
  await ctx.promptReverseStart();
  assert.equal(draft.busy, false);
  assert.equal(draft.result, 'previous preview');
  assert.match(draft.status, /本地已停止，ComfyUI 尚未确认/);
  assert.match(draft.status, /远端任务可能继续/);
});

test('replacement during pending job create prevents that old task from taking ownership', async () => {
  const { ctx, configure } = setup(); await tick(); const draft = configure(), gate = deferred();
  ctx.request = () => gate.promise;
  const pending = ctx.promptReverseStart(); ctx.promptReverseRemove();
  gate.resolve({ id: 'old-job', status: 'completed', result: metadata() }); await pending;
  assert.equal(draft.imageId, ''); assert.equal(draft.jobId, ''); assert.equal(draft.result, '');
});

test('persisted desk/profile drafts restore without creating jobs and keep rewrite v1 data unchanged', async () => {
  const imageId = 'saved-image', fingerprint = JSON.stringify([imageId, 'service', 'vision', 'builtin:reverse:krea2']);
  const saved = { version: 1, mode: 'reverse', drafts: { krea2: { imageId, service: 'service', model: 'vision', template: 'builtin:reverse:krea2', jobId: 'saved-job', jobRevision: 4, revision: 4, jobFingerprint: fingerprint, busy: true } } };
  const { ctx, calls, elements, storage, state } = setup({ saved, request: async url => url.includes('/options') ? { services: [], templates: [] } : url.startsWith('/api/prompt-images/') ? asset(imageId, { source: 'none' }) : { status: 'completed', result: metadata({ source: 'ai', text: 'recovered AI' }) } });
  storage.set('anima-studio:prompt-assistant:v1', 'legacy rewrite data'); await tick(); await tick();
  assert.equal(ctx.promptReverseDraft('krea2').result, 'recovered AI'); assert.equal(ctx.promptReverseDraft('krea2').busy, false);
  assert.equal(elements.reverseResult.value, ''); assert.equal(calls.filter(item => item.init?.method === 'POST').length, 0);
  assert.equal(state.mode, 'reverse'); assert.equal(storage.get('anima-studio:prompt-assistant:v1'), 'legacy rewrite data');
  assert.equal(JSON.parse(storage.get('anima-studio:prompt-reverse:v2')).drafts.krea2.results.vision.result, 'recovered AI');
});

test('missing saved image keeps preview and cannot trigger a new AI request on restore', async () => {
  const { ctx, configure, calls } = setup(); await tick(); const draft = configure();
  ctx.promptReverseApplyResult(draft, metadata());
  ctx.request = async (url, init) => { calls.push({ url, init }); throw new Error('图片不存在'); };
  await ctx.promptReverseRestore('anima');
  assert.equal(draft.result, 'a quiet forest'); assert.equal(draft.image, null); assert.equal(draft.imageId, 'image-a');
  assert.match(draft.status, /图片不存在/); assert.equal(calls.filter(item => item.init).length, 0);
});

test('options edits invalidate AI previews but cannot invalidate extracted metadata', async () => {
  const { ctx, configure, elements } = setup(); await tick(); const draft = configure();
  ctx.promptReverseApplyResult(draft, metadata()); ctx.promptReverseEdit('model', 'other'); assert.equal(elements.reverseReplace.disabled, false);
  ctx.promptReverseApplyResult(draft, metadata({ source: 'ai' })); ctx.promptReverseEdit('model', 'third'); assert.equal(elements.reverseReplace.disabled, true);
});

test('image validation, independent mode controls and keyboard navigation never route to generation', async () => {
  const { ctx, elements, uploads } = setup(); await tick();
  await ctx.promptReverseAcceptInput([file(), file()]); await ctx.promptReverseAcceptInput([{ ...file(), size: 0 }]);
  assert.equal(uploads.length, 0);
  elements.promptDeskReverse.emit('keydown', { key: 'ArrowLeft' });
  assert.equal(elements.promptRewritePanel.hidden, false); assert.equal(elements.promptReversePanel.hidden, true);
  assert.equal(elements.promptDeskRewrite.focused, true);
  const drop = elements.reverseInputDropZone.emit('drop', { dataTransfer: { types: ['Files'], files: [file()] } });
  assert.equal(drop.prevented, undefined); assert.equal(uploads.length, 0);
  elements.promptDeskRewrite.emit('keydown', { key: 'End' });
  assert.equal(elements.promptReversePanel.hidden, false); assert.equal(elements.promptDeskReverse.getAttribute('aria-selected'), 'true');
});

test('transient polling errors retry reads only, and clearing drafts invalidates in-flight requests', async () => {
  const { ctx, configure, timers } = setup(); await tick(); const draft = configure(asset('plain', { source: 'none' }));
  let reads = 0, posts = 0;
  ctx.request = async (_url, init) => { if (init) { posts++; return { id: 'job', status: 'queued' }; } if (++reads === 1) throw new Error('offline'); return { status: 'completed', result: metadata({ source: 'ai' }) }; };
  await ctx.promptReverseStart(); assert.equal(draft.busy, true); await timers[0](); assert.equal(draft.result, 'a quiet forest'); assert.equal(posts, 1);
  const gate = deferred(); ctx.request = () => gate.promise;
  const pending = ctx.promptReverseStart(); ctx.promptReverseClear(); gate.resolve({ id: 'obsolete', status: 'completed', result: metadata() }); await pending;
  assert.equal(ctx.promptReverseDraft().result, ''); assert.equal(ctx.promptReverseDraft().busy, false);
});

test('methods preserve independent edited results and controls without submitting jobs', async () => {
  const { ctx, configure, calls, elements } = setup(); await tick(); const draft = configure(asset('plain', { source: 'none' }));
  ctx.promptReverseEditSeed('18446744073709551615');
  ctx.promptReverseApplyResult(draft, metadata({ source: 'ai', text: 'AI description', negative: '', parameters: {}, recognition: { seed: '18446744073709551615' } }));
  ctx.promptReverseEdit('result', 'edited AI description');
  ctx.promptReverseSetMethod('tagger');
  assert.equal(draft.result, ''); ctx.promptReverseEditTagger('general_threshold', '0.42');
  ctx.promptReverseApplyResult(draft, metadata({ source: 'tagger', text: 'tag, tag 2', negative: '', parameters: {}, recognition: { model: 'pixai-tagger-v0.9-timm', general_threshold: 0.42 } }));
  ctx.promptReverseSetMethod('metadata'); assert.equal(draft.result, '');
  ctx.promptReverseSetMethod('vision');
  assert.equal(draft.result, 'edited AI description'); assert.equal(draft.seed, '18446744073709551615');
  assert.equal(elements.reverseRecognitionDetails.hidden, false);
  assert.equal(elements.reverseRecognition.options[0].children[0].textContent, '反推种子');
  assert.equal(elements.reverseRecognition.options[0].children[1].textContent, '18446744073709551615');
  ctx.promptReverseSetMethod('tagger'); assert.equal(draft.result, 'tag, tag 2'); assert.equal(draft.tagger.general_threshold, 0.42);
  assert.equal(elements.reverseDetails.hidden, true); assert.equal(elements.reverseRecognitionDetails.hidden, false);
  assert.equal(calls.filter(item => item.init?.method === 'POST').length, 0);
});

test('tagger runs without vision configuration using a frozen exact local payload', async () => {
  const { ctx, state, configure, calls, options } = setup(); await tick(); const draft = configure(asset('plain', { source: 'none' }));
  state.options = { ...options, available: false, services: [], methods: { ...options.methods, vision: { available: false } } };
  ctx.promptReverseSetMethod('tagger'); ctx.promptReverseEditTagger('exclude_tags', 'text, watermark');
  const gate = deferred();
  ctx.request = async (url, init) => { calls.push({ url, init }); return gate.promise; };
  const pending = ctx.promptReverseStart();
  const payload = JSON.parse(calls.at(-1).init.body);
  assert.deepEqual(payload, { kind: 'reverse', method: 'tagger', model_profile: 'anima', image_id: 'plain', tagger: { model: 'pixai-tagger-v0.9-timm', general_threshold: 0.35, character_threshold: 0.75, exclude_tags: 'text, watermark' } });
  ctx.promptReverseEditTagger('general_threshold', '0.5');
  assert.equal(payload.tagger.general_threshold, 0.35);
  gate.resolve({ id: 'local-job', status: 'completed', result: metadata({ source: 'tagger', text: 'obsolete tags' }) }); await pending;
  assert.equal(draft.result, ''); assert.match(draft.status, /未覆盖/);
});

test('only ready local models can execute even with metadata, explicit metadata extraction remains available', async () => {
  const { ctx, state, configure, elements, calls } = setup(); await tick(); const draft = configure(asset('plain', { source: 'none' }));
  ctx.promptReverseSetMethod('tagger');
  for (const status of ['missing', 'incomplete', 'invalid', 'unverifiable']) {
    state.options.methods.tagger.models[0] = { name: draft.tagger.model, state: status, reason: `repair ${status}` };
    ctx.promptReverseRender(); assert.equal(elements.reverseStart.disabled, true); assert.match(elements.reverseTaggerState.textContent, new RegExp(status));
    await ctx.promptReverseStart();
  }
  assert.equal(calls.filter(item => item.init).length, 0);
  draft.image = asset(); draft.imageId = draft.image.id;
  ctx.promptReverseRender(); assert.equal(elements.reverseStart.disabled, true);
  await ctx.promptReverseStart(); assert.equal(calls.filter(item => item.init).length, 0);
  assert.equal(draft.method, 'tagger');
  ctx.promptReverseSetMethod('metadata');
  await ctx.promptReverseStart(); assert.equal(draft.method, 'metadata'); assert.equal(draft.source, 'metadata');
  assert.equal(JSON.parse(calls.at(-1).init.body).method, 'metadata');
});

for (const hasMetadata of [false, true]) {
  test(`seed strings and local thresholds reject invalid values without model calls (metadata: ${hasMetadata})`, async () => {
    const { ctx, configure, elements, calls } = setup(); await tick();
    const draft = configure(asset('image', hasMetadata ? metadata() : { source: 'none' }));
    ctx.promptReverseSetMethod('vision');
    for (const seed of ['', '-1', '0.1', '18446744073709551616', '999999999999999999999', '1e3']) {
      ctx.promptReverseEditSeed(seed); assert.equal(elements.reverseStart.disabled, true); await ctx.promptReverseStart();
    }
    for (const seed of ['0', '18446744073709551615']) { ctx.promptReverseEditSeed(seed); assert.equal(elements.reverseStart.disabled, false); assert.equal(draft.seed, seed); }
    ctx.promptReverseEditSeed('random', true); assert.equal(draft.seed, 'random');
    ctx.promptReverseEditSeed('fixed', true); assert.equal(draft.seed, '18446744073709551615');
    ctx.promptReverseSetMethod('tagger');
    for (const threshold of ['', '-0.1', '1.1', 'NaN']) { ctx.promptReverseEditTagger('general_threshold', threshold); assert.equal(elements.reverseStart.disabled, true); await ctx.promptReverseStart(); }
    for (const threshold of ['0', '1']) { ctx.promptReverseEditTagger('general_threshold', threshold); assert.equal(elements.reverseStart.disabled, false); }
    assert.equal(calls.filter(item => item.init).length, 0);
  });
}

test('one task per profile and switched-away completion fills only its original method', async () => {
  const { ctx, configure, calls, elements } = setup(); await tick(); const draft = configure(asset());
  ctx.promptReverseSetMethod('vision');
  const gate = deferred(); ctx.request = async (url, init) => { calls.push({ url, init }); return init ? { id: 'vision-job', status: 'queued' } : gate.promise; };
  const pending = ctx.promptReverseStart(); await tick();
  ctx.promptReverseSetMethod('tagger'); ctx.promptReverseEdit('result', 'my local draft');
  assert.equal(elements.reverseStart.disabled, true); await ctx.promptReverseStart();
  assert.equal(calls.filter(item => item.init).length, 1);
  gate.resolve({ status: 'completed', result: metadata({ source: 'ai', text: 'finished vision' }) }); await pending;
  assert.equal(draft.result, 'my local draft'); assert.equal(draft.method, 'tagger'); assert.equal(draft.busy, false);
  ctx.promptReverseSetMethod('vision'); assert.equal(draft.result, 'finished vision');
});

test('editing a method then switching away protects its result from late completion', async () => {
  const { ctx, configure } = setup(); await tick(); const draft = configure(asset('plain', { source: 'none' }));
  const gate = deferred(); ctx.request = async (_url, init) => init ? { id: 'vision-job', status: 'queued' } : gate.promise;
  const pending = ctx.promptReverseStart(); await tick();
  ctx.promptReverseEdit('result', 'keep my changes'); ctx.promptReverseSetMethod('metadata');
  gate.resolve({ status: 'completed', result: metadata({ source: 'ai', text: 'late AI' }) }); await pending;
  ctx.promptReverseSetMethod('vision'); assert.equal(draft.result, 'keep my changes'); assert.match(draft.status, /未覆盖/);
});

test('v2 persisted active job resumes into its own method without creating jobs', async () => {
  const initial = setup(); await tick(); const draft = initial.configure(asset('plain', { source: 'none' }));
  initial.ctx.promptReverseApplyResult(draft, metadata({ source: 'ai', text: 'previous vision' }));
  draft.busy = true; draft.jobId = 'existing-job'; draft.jobRevision = 7; draft.revision = 7;
  draft.jobMethod = 'vision'; draft.jobImageId = 'plain'; draft.jobViewRevision = draft.viewRevision;
  draft.jobFingerprint = initial.ctx.promptReverseFingerprint(draft, 'vision');
  initial.ctx.promptReverseSetMethod('tagger'); initial.ctx.promptReverseEdit('result', 'local result');
  const saved = JSON.parse(initial.storage.get('anima-studio:prompt-reverse:v2'));
  const restored = setup({ saved, request: async url => url.includes('/options') ? initial.options : url.startsWith('/api/prompt-images/') ? asset('plain', { source: 'none' }) : { status: 'completed', result: metadata({ source: 'ai', text: 'restored vision' }) } });
  await tick(); await tick();
  assert.equal(restored.ctx.promptReverseDraft().result, 'local result'); assert.equal(restored.ctx.promptReverseDraft().method, 'tagger');
  restored.ctx.promptReverseSetMethod('vision'); assert.equal(restored.ctx.promptReverseDraft().result, 'restored vision');
  assert.equal(restored.calls.filter(item => item.url === '/api/prompt-jobs' && item.init?.method === 'POST').length, 0);
});

test('replacing an image resets results to metadata while retaining model preferences', async () => {
  const { ctx, configure } = setup({ fetch: async () => response(asset('replacement', { source: 'none' })), request: async url => url.includes('/options') ? {} : { id: 'metadata-job', status: 'completed', result: { source: 'none', outcome: 'no_metadata' } } });
  await tick(); const draft = configure(asset('plain', { source: 'none' }));
  ctx.promptReverseEditSeed('42'); ctx.promptReverseApplyResult(draft, metadata({ source: 'ai', text: 'previous image' }));
  ctx.promptReverseSetMethod('tagger'); ctx.promptReverseEditTagger('character_threshold', '0.8'); ctx.promptReverseEdit('result', 'old tags');
  await ctx.promptReverseAcceptInput([file()]);
  assert.equal(draft.method, 'metadata'); assert.equal(draft.imageId, 'replacement'); assert.equal(draft.result, '');
  ctx.promptReverseSetMethod('vision'); assert.equal(draft.result, ''); assert.equal(draft.seed, '42');
  ctx.promptReverseSetMethod('tagger'); assert.equal(draft.result, ''); assert.equal(draft.tagger.character_threshold, 0.8);
});

test('method tabs support arrow, home, end and profile isolation', async () => {
  const { ctx, configure, elements, calls } = setup(); await tick(); configure(asset('plain', { source: 'none' }));
  ctx.promptReverseSetMethod('metadata'); elements['reverseMethod-metadata'].emit('keydown', { key: 'ArrowRight' });
  assert.equal(ctx.promptReverseDraft().method, 'vision'); assert.equal(elements['reverseMethod-vision'].focused, true);
  assert.equal(elements.reverseVisionOptions.hidden, false); assert.equal(elements.reverseTaggerOptions.hidden, true);
  elements['reverseMethod-vision'].emit('keydown', { key: 'End' }); assert.equal(ctx.promptReverseDraft().method, 'tagger');
  ctx.promptReverseEditTagger('exclude_tags', 'anima tags'); ctx.profile = 'krea2'; ctx.promptReverseRender();
  assert.equal(ctx.promptReverseDraft().method, 'metadata'); assert.notEqual(ctx.promptReverseDraft().tagger.exclude_tags, 'anima tags');
  ctx.profile = 'anima'; ctx.promptReverseRender(); assert.equal(ctx.promptReverseDraft().method, 'tagger'); assert.equal(elements.reverseExcludeTags.value, 'anima tags');
  elements['reverseMethod-tagger'].emit('keydown', { key: 'Home' }); assert.equal(ctx.promptReverseDraft().method, 'metadata');
  assert.equal(calls.filter(item => item.init).length, 0);
});

test('server workflow defaults apply once to new and legacy drafts but preserve edits', async () => {
  const defaults = { model: 'pixai-tagger-v0.9-timm', general_threshold: 0.35, character_threshold: 0.75, exclude_tags: 'watermark, username, artist name, lower text, blurry' };
  const choiceGate = deferred();
  const ui = setup({ request: async url => url === '/api/prompt-tagger/options' ? choiceGate.promise : {} });
  ui.ctx.promptReverseEditTagger('exclude_tags', 'my edited exclusions');
  choiceGate.resolve({ ...ui.options.methods.tagger, defaults }); await tick();
  assert.equal(ui.ctx.promptReverseDraft().tagger.exclude_tags, 'my edited exclusions');
  assert.equal(ui.ctx.promptReverseDraft('krea2').tagger.exclude_tags, defaults.exclude_tags);
  const legacy = setup({ saved: { version: 1, mode: 'reverse', drafts: { anima: { source: 'ai', result: 'old vision' } } }, request: async url => url === '/api/prompt-tagger/options' ? { defaults } : ui.options });
  await tick(); assert.equal(legacy.ctx.promptReverseDraft().result, 'old vision'); assert.equal(legacy.ctx.promptReverseDraft().tagger.exclude_tags, defaults.exclude_tags);
  const saved = JSON.parse(ui.storage.get('anima-studio:prompt-reverse:v2'));
  const restored = setup({ saved, request: async url => url === '/api/prompt-tagger/options' ? { defaults: { ...defaults, exclude_tags: 'changed upstream default' } } : ui.options });
  await tick(); assert.equal(restored.ctx.promptReverseDraft().tagger.exclude_tags, 'my edited exclusions');
  assert.equal(restored.ctx.promptReverseDraft('krea2').tagger.exclude_tags, defaults.exclude_tags);
});

test('legacy stale AI output stays stale through draft migration', async () => {
  const saved = { version: 1, drafts: { anima: { imageId: 'plain', source: 'ai', result: 'old result', model: 'new model', service: 'service', template: 'builtin:reverse:anima', resultFor: JSON.stringify(['plain', 'service', 'old model', 'builtin:reverse:anima']) } } };
  const ui = setup({ saved }); await tick(); assert.equal(ui.ctx.promptReverseStale(ui.ctx.promptReverseDraft()), true);
});

test('visual AI keeps structured metadata hidden and method switching cannot leak it into local results', async () => {
  const ui = setup(); await tick();
  const { ctx, elements } = ui, draft = ui.configure(asset('plain', { source: 'none' }));
  const item = { title: '林间光线', subtitle: '宁静的绿色森林', prompt: 'a quiet forest' };
  ctx.promptReverseApplyResult(draft, metadata({ source: 'ai', method: 'vision', pool_item: item,
    candidates: [{ id: 'ai', label: '视觉 AI', text: item.prompt, pool_item: item }] }));
  ctx.promptReverseRender(); ctx.promptReversePersist();
  assert.equal(elements.reverseResult.value, item.prompt);
  assert.deepEqual(plain(ctx.promptPoolMetadataForText('anima', item.prompt, elements.reverseResult)), item);
  ctx.promptReverseSetMethod('tagger'); ctx.promptReverseEdit('result', item.prompt);
  assert.equal(ctx.promptPoolMetadataForText('anima', item.prompt, elements.reverseResult), null);
  ctx.promptReverseSetMethod('vision');
  assert.deepEqual(plain(ctx.promptPoolMetadataForText('anima', item.prompt, elements.reverseResult)), item);
  const saved = JSON.parse(ui.storage.get('anima-studio:prompt-reverse:v2'));
  const restored = setup({ saved }); await tick();
  assert.deepEqual(plain(restored.ctx.promptPoolMetadataForText('anima', item.prompt, restored.elements.reverseResult)), item);
  ctx.promptReverseEdit('result', 'manual'); ctx.promptReverseSelectCandidate('ai');
  assert.equal(ctx.promptPoolMetadataForText('anima', item.prompt, elements.reverseResult), null);
});

test('format failure retains previous visual prompt without adopting JSON or stale metadata', async () => {
  const ui = setup(); await tick();
  const { ctx, elements } = ui, draft = ui.configure(asset('plain', { source: 'none' }));
  const item = { title: '林间光线', subtitle: '宁静的绿色森林', prompt: 'a quiet forest' };
  ctx.promptReverseApplyResult(draft, metadata({ source: 'ai', pool_item: item })); ctx.promptReverseRender();
  ctx.request = async (url, init) => init ? { id: 'bad-output', status: 'queued' } : { status: 'error', error: 'AI 返回的随机池格式无效' };
  await ctx.promptReverseStart();
  assert.equal(elements.reverseResult.value, item.prompt);
  assert.match(elements.reverseStatus.textContent, /格式无效/);
  assert.equal(elements.single_positive_prompt.value, 'current body');
});

test('lease heartbeat protects both profiles while their panels are hidden and deduplicates shared images', async () => {
  const { ctx, configure, leases, leaseTimers, state } = setup(); await tick();
  assert.equal(leases.length, 0);
  configure(asset('anima-image'), 'anima'); configure(asset('krea-image'), 'krea2');
  ctx.promptReverseSetMode('rewrite'); ctx.profile = 'krea2';
  leaseTimers.at(-1).fn(); await tick();
  assert.deepEqual(leases.at(-1).payload.image_ids, ['anima-image', 'krea-image']);
  assert.match(leases.at(-1).url, /\/leases\/[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/);
  assert.equal(state.mode, 'rewrite');
  configure(asset('anima-image'), 'krea2');
  leaseTimers.at(-1).fn(); await tick();
  assert.deepEqual(leases.at(-1).payload.image_ids, ['anima-image']);
  assert.equal(leases.at(-1).payload.revision, leases[0].payload.revision + 1);
  assert.equal(leaseTimers.filter(timer => !timer.cancelled).length, 1);
});

test('separate pages never share a lease identity and clearing only releases that page snapshot', async () => {
  const saved = { version: 2, drafts: { anima: { imageId: 'shared-image', result: 'saved text' } } };
  const first = setup({ saved }), second = setup({ saved }); await tick(); await tick();
  assert.notEqual(first.leases[0].url, second.leases[0].url);
  assert.deepEqual(first.leases[0].payload.image_ids, ['shared-image']);
  assert.deepEqual(second.leases[0].payload.image_ids, ['shared-image']);
  first.ctx.promptReverseClear(); await tick();
  assert.deepEqual(first.leases.at(-1).payload.image_ids, []);
  assert.equal(first.leases.at(-1).url, first.leases[0].url);
  assert.ok(first.leases.at(-1).payload.revision > first.leases[0].payload.revision);
  assert.equal(second.ctx.promptReverseDraft().imageId, 'shared-image');
  assert.equal(second.ctx.promptReverseDraft().result, 'saved text');
  assert.equal(second.leases.length, 1);
  assert.equal(JSON.stringify([...second.storage.values()]).includes(second.state.lease.clientId), false);
});

test('saved images are leased before restore reads and a lease outage does not discard saved results', async () => {
  const gate = deferred(), saved = { version: 2, drafts: { anima: { imageId: 'saved-image', result: 'keep this' } } };
  const first = setup({ saved, leaseRequest: () => gate.promise }); await tick();
  assert.equal(first.leases.length, 1);
  assert.equal(first.calls.some(item => item.url === '/api/prompt-images/saved-image'), false);
  gate.resolve({ revision: first.leases[0].payload.revision, missing_image_ids: [] }); await tick();
  assert.equal(first.ctx.promptReverseDraft().image.id, 'saved-image');
  assert.equal(first.ctx.promptReverseDraft().result, 'keep this');
  const second = setup({ saved, leaseRequest: async () => { throw new Error('offline'); } }); await tick(); await tick();
  assert.equal(second.ctx.promptReverseDraft().result, 'keep this');
  assert.equal(second.ctx.promptReverseDraft().image.id, 'saved-image');
  assert.equal(second.calls.some(item => item.url === '/api/prompt-jobs' && item.init?.method === 'POST'), false);
});

test('adopted uploads renew protection without waiting for the lease response and abandoned uploads never acquire a page lease', async () => {
  const leaseGate = deferred(), oldUpload = deferred(), newUpload = deferred(); let uploads = 0;
  const ui = setup({ leaseRequest: () => leaseGate.promise, fetch: () => ++uploads === 1 ? oldUpload.promise : newUpload.promise }); await tick();
  const first = ui.ctx.promptReverseAcceptInput([file('old.png')]);
  const second = ui.ctx.promptReverseAcceptInput([file('new.png')]);
  newUpload.resolve(response(asset('new-image'))); assert.equal(await second, true);
  assert.equal(ui.ctx.promptReverseDraft().result, 'a quiet forest');
  assert.deepEqual(ui.leases.at(-1).payload.image_ids, ['new-image']);
  oldUpload.resolve(response(asset('abandoned-image'))); assert.equal(await first, false);
  assert.equal(ui.leases.some(call => call.payload.image_ids.includes('abandoned-image')), false);
  const cancelled = deferred(); ui.ctx.fetch = () => cancelled.promise;
  const pending = ui.ctx.promptReverseAcceptInput([file('cancelled.png')]);
  await ui.ctx.promptReverseCancel(); cancelled.resolve(response(asset('cancelled-image'))); await pending;
  assert.equal(ui.leases.some(call => call.payload.image_ids.includes('cancelled-image')), false);
  assert.equal(ui.ctx.promptReverseDraft().imageId, 'new-image');
  leaseGate.resolve({ revision: ui.leases.at(-1).payload.revision, missing_image_ids: [] }); await tick();
});

test('late lease results cannot clear a newer image, a newer revision of the same image, or cleared drafts', async () => {
  const pending = [];
  const ui = setup({ leaseRequest: call => { const gate = deferred(); pending.push({ ...gate, revision: call.payload.revision }); return gate.promise; } }); await tick();
  const draft = ui.configure(asset('same-image')); draft.result = 'edited result';
  const older = ui.ctx.promptReverseRenewLease(), newer = ui.ctx.promptReverseRenewLease();
  pending[1].resolve({ revision: pending[1].revision, missing_image_ids: [] }); await newer;
  pending[0].resolve({ revision: pending[0].revision, missing_image_ids: ['same-image'] }); await older;
  assert.equal(draft.image.id, 'same-image'); assert.equal(draft.result, 'edited result');
  const staleImage = ui.ctx.promptReverseRenewLease();
  ui.configure(asset('replacement'));
  pending[2].resolve({ revision: pending[2].revision, missing_image_ids: ['same-image'] }); await staleImage;
  assert.equal(draft.image.id, 'replacement');
  const staleClear = ui.ctx.promptReverseRenewLease(); ui.ctx.promptReverseClear();
  assert.deepEqual(ui.leases.at(-1).payload.image_ids, []);
  pending[4].resolve({ revision: pending[4].revision, missing_image_ids: [] }); await tick();
  pending[3].resolve({ revision: pending[3].revision, missing_image_ids: ['replacement'] }); await staleClear;
  assert.equal(ui.ctx.promptReverseDraft().imageId, ''); assert.equal(ui.ctx.promptReverseDraft().result, '');
});

test('failed renewals retry silently and waking pages check missing images without resubmitting jobs', async () => {
  let fail = true, missing = [];
  const ui = setup({ leaseRequest: async call => { if (fail) throw new Error('offline'); return { revision: call.payload.revision, missing_image_ids: missing }; } }); await tick();
  const draft = ui.configure(asset('sleeping-image')); draft.result = 'keep positive'; draft.negative = 'keep negative'; draft.status = 'edited status';
  await ui.ctx.promptReverseRenewLease();
  assert.equal(draft.status, 'edited status'); assert.equal(draft.image.id, 'sleeping-image');
  fail = false; ui.leaseTimers.at(-1).fn(); await tick();
  assert.equal(ui.leases.length, 2);
  assert.equal(ui.leases.at(-1).payload.revision, 2);
  missing = ['sleeping-image']; ui.ctx.window.emit('pageshow'); await tick();
  assert.equal(draft.image, null); assert.equal(draft.imageId, 'sleeping-image');
  assert.equal(draft.result, 'keep positive'); assert.equal(draft.negative, 'keep negative');
  assert.match(draft.status, /重新添加/);
  assert.equal(ui.calls.some(call => call.url === '/api/prompt-jobs' && call.init?.method === 'POST'), false);
  const count = ui.leases.length;
  ui.document.hidden = true; ui.document.emit('visibilitychange'); await tick();
  assert.equal(ui.leases.length, count);
  missing = []; ui.document.hidden = false; ui.document.emit('visibilitychange'); await tick(); await tick();
  assert.equal(draft.image.id, 'sleeping-image');
  ui.ctx.window.emit('online'); await tick();
  assert.equal(ui.leases.length, count + 2);
  assert.equal(draft.result, 'keep positive');
});

test('a late image check cannot undo a newer successful restore or missing-image lease response', async () => {
  let missing = [];
  const ui = setup({ leaseRequest: async call => ({ revision: call.payload.revision, missing_image_ids: missing }) }); await tick();
  const draft = ui.configure(asset('image-a')), old = deferred(); let reads = 0;
  ui.ctx.request = async () => ++reads === 1 ? old.promise : asset('image-a');
  const older = ui.ctx.promptReverseRestore('anima', { poll: false });
  await ui.ctx.promptReverseRestore('anima', { poll: false });
  old.reject(new Error('stale network error')); await older;
  assert.equal(draft.image.id, 'image-a');
  const late = deferred(); ui.ctx.request = () => late.promise;
  const lateRestore = ui.ctx.promptReverseRestore('anima', { poll: false });
  missing = ['image-a']; await ui.ctx.promptReverseRenewLease();
  late.resolve(asset('image-a')); await lateRestore;
  assert.equal(draft.image, null); assert.match(draft.status, /重新添加/);
});

test('a visibility image check cannot swallow restoration of a persisted recognition job', async () => {
  const firstRead = deferred(); let imageReads = 0;
  const saved = { version: 2, drafts: { anima: { imageId: 'saved-image', jobId: 'saved-job', busy: true,
    method: 'metadata', jobMethod: 'metadata', jobImageId: 'saved-image', jobRevision: 1, revision: 1,
    jobFingerprint: JSON.stringify(['saved-image']), jobViewRevision: 0 } } };
  const ui = setup({ saved, request: async url => {
    if (url.includes('/options')) return {};
    if (url === '/api/prompt-images/saved-image') return ++imageReads === 1 ? firstRead.promise : asset('saved-image');
    if (url === '/api/prompt-jobs/saved-job') return { id: 'saved-job', status: 'completed', result: metadata() };
    throw new Error(`Unexpected request: ${url}`);
  } });
  await tick(); assert.equal(imageReads, 1);
  ui.ctx.window.emit('pageshow'); await tick(); assert.equal(imageReads, 2);
  firstRead.resolve(asset('saved-image')); await tick();
  assert.equal(ui.ctx.promptReverseDraft().busy, false);
  assert.equal(ui.ctx.promptReverseDraft().result, 'a quiet forest');
  assert.equal(ui.calls.filter(call => call.url === '/api/prompt-jobs/saved-job').length, 1);
});
