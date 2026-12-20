const { test } = require('node:test');
const assert = require('node:assert/strict');
const { attachPreviewView } = require('../static/modules/artwork-preview-view.mjs');
const { artworkLinks, work } = require('./artwork-record.cjs');

const tick = () => new Promise(resolve => setImmediate(resolve));
const missing = () => ({ status: 'missing', retryable: true, reason: '请检查磁盘空间' });

function fixture(t, fields = {}) {
  const record = work(7, { preview: missing(), ...fields });
  const span = {}, action = new EventTarget();
  const root = { querySelector: name => name === 'span' ? span : action };
  const state = { requests: [], current: record, redraws: [], writable: true };
  const controller = attachPreviewView(record, {
    root,
    current: () => state.current === record,
    redraw: () => state.redraws.push(artworkLinks.image(record)),
    writable: () => state.writable,
    request: (url, options) => new Promise((resolve, reject) => state.requests.push({ url, options, resolve, reject })),
  });
  t.after(() => controller?.dispose());
  return { record, span, root, action, state, controller, click: () => action.dispatchEvent(new Event('click')) };
}

test('viewing an old thumbnail never exposes the unrelated permanent-preview failure or triggers a repair', t => {
  const { root, state, click, controller } = fixture(t, {
    original: { status: 'unverified', code: 'legacy' },
    preview: { status: 'missing', retryable: false, reason: '缺少原图归属证据' },
  });
  assert.equal(root.hidden, true);
  controller?.displayFailed();
  click();
  assert.equal(root.hidden, true);
  assert.deepEqual(state.requests, []);
});

test('ordinary browsing stays quiet while a permanent preview is prepared in the background', t => {
  const { root, action } = fixture(t, { preview: { status: 'pending', reason: '正在后台准备本地预览' } });
  assert.equal(root.hidden, true);
  assert.equal(action.hidden, true);
});

test('one versioned repair is sent and the visible record stays pending until a status response', async t => {
  const { record, span, root, action, state, controller, click } = fixture(t);
  assert.equal(action.textContent, '补齐预览');
  click();
  click();
  assert.equal(action.disabled, true);
  assert.equal(state.requests.length, 1);
  const sent = state.requests[0];
  assert.equal(sent.url, '/api/images/7/preview/retry?artwork=' + record.artwork_ref);
  assert.deepEqual(sent.options, { method: 'POST', body: '{}' });
  sent.resolve({ status: 'pending', reason: '准备中' });
  await tick();
  assert.equal(span.textContent, '准备中');
  assert.equal(root.hidden, false);
  assert.equal(action.hidden, true);
  controller.displayFailed();
  assert.equal(state.requests[1].url, '/api/images/7/preview/status?artwork=' + record.artwork_ref);
  assert.deepEqual(state.requests[1].options, { cache: 'no-store' });
  state.requests[1].resolve({ status: 'ready' });
  await tick();
  assert.deepEqual(state.redraws, [artworkLinks.previewUrl(record)]);
});

for (const change of ['close', 'select another work', 'different content']) {
  test('a delayed preview response is discarded after ' + change, async t => {
    const { record, span, root, state, controller, click } = fixture(t);
    click();
    if (change === 'close') controller.dispose();
    if (change === 'select another work') state.current = work(7);
    if (change === 'different content') record.artwork_ref = record.artwork_ref.replace(/c{64}$/, 'd'.repeat(64));
    span.textContent = '下一张';
    root.hidden = true;
    state.requests[0].resolve({ status: 'ready' });
    await tick();
    click();
    assert.equal(state.requests.length, 1);
    assert.equal(span.textContent, '下一张');
    assert.equal(root.hidden, true);
    assert.deepEqual(record.preview, missing());
    assert.deepEqual(state.redraws, []);
  });
}

test('rechecking the original only changes the display URL, never the stored proof', t => {
  const { record, action, state, controller, click } = fixture(t, { preview: { status: 'ready' } });
  const proof = record.original, original = artworkLinks.image(record);
  controller.displayFailed();
  assert.equal(action.textContent, '重试原图');
  click();
  assert.deepEqual(state.redraws, [artworkLinks.previewUrl(record), original]);
  assert.equal(record.original, proof);
  assert.deepEqual(state.requests, []);
});

test('a failing local read checks the cause once and never posts an unrequested repair', async t => {
  const { record, action, span, state, controller } = fixture(t, { preview: { status: 'ready', prefer_local: true } });
  controller.displayFailed();
  assert.equal(state.requests.length, 1);
  assert.equal(state.requests[0].url, artworkLinks.previewUrl(record, 'status'));
  assert.deepEqual(state.requests[0].options, { cache: 'no-store' });
  state.requests[0].resolve(missing());
  await tick();
  assert.equal(span.textContent, '请检查磁盘空间');
  assert.equal(action.textContent, '补齐预览');
  assert.equal(action.hidden, false);
  assert.deepEqual(state.redraws, []);
});

test('a decoder failure on a ready file does not create an automatic reload loop', async t => {
  const { action, span, state, controller } = fixture(t, { preview: { status: 'ready', prefer_local: true } });
  controller.displayFailed();
  assert.equal(state.requests.length, 1);
  state.requests[0].resolve({ status: 'ready' });
  await tick();
  assert.match(span.textContent, /无法读取/);
  assert.equal(action.textContent, '刷新状态');
  assert.deepEqual(state.redraws, []);
});
