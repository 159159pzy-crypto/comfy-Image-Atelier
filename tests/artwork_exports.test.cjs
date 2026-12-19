const { artworkLinks, work } = require('./artwork-record.cjs');
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(__dirname, '../static/artwork-exports.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '../static/index.html'), 'utf8');
const endpoint = '/api/exports';
const flush = () => new Promise(resolve => setImmediate(resolve));

function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function job(id, status, { image = 17, mode = 'clean', kind = 'single', reason = '' } = {}) {
  const total = kind === 'single' ? 1 : 2;
  const ready = status === 'ready';
  const failures = reason ? [{ image_id: image, filename: image + '.png', reason }] : [];
  const succeeded = ready ? total - failures.length : 0;
  return {
    id, kind, mode, image_id: kind === 'single' ? image : null, filename: image + '.png', status,
    failures, total, processed: failures.length + succeeded, failed: failures.length, succeeded,
    download_url: ready ? endpoint + '/' + id + '/download' : null,
  };
}

function harness(handler) {
  const elements = new Map(), timers = new Map(), downloads = [], notices = [], calls = [];
  const windows = new Map(), documents = new Map();
  let timerId = 0, focused = null;
  function get(id) {
    if (!elements.has(id)) elements.set(id, {
      id, hidden: true, handlers: {}, attrs: {}, textContent: '', classList: { toggle() {} },
      setAttribute(name, value) { this.attrs[name] = String(value); },
      addEventListener(name, callback) { this.handlers[name] = callback; },
      focus() { focused = id; },
      reset() { this.elements.exportMode.value = 'original'; },
    });
    return elements.get(id);
  }
  get('exportBatchForm').elements = { exportMode: { value: 'original' } };
  get('detailDialog').open = true;
  const state = { selected: new Map() };
  const context = vm.createContext({ artworkLinks,
    artworkFavoritesState: state, selectedRecord: null, toast: message => notices.push(message),
    request(url, options = {}) {
      const call = { url, method: options.method || 'GET', body: options.body ? JSON.parse(options.body) : null };
      calls.push(call);
      return handler(call);
    },
    document: {
      getElementById: get, addEventListener: (name, cb) => documents.set(name, cb), body: { append() {} },
      createElement: () => ({ click() { downloads.push(this.href); }, remove() {} }),
    },
    window: { addEventListener: (name, cb) => windows.set(name, cb) },
    setTimeout(cb) { timers.set(++timerId, cb); return timerId; },
    clearTimeout(id) { timers.delete(id); },
    motionDialog(dialog, open) { dialog.open = open; },
  });
  const controller = vm.runInContext(script + '\nArtworkExports', context);
  controller.initialize();
  function show(id) {
    context.selectedRecord = work(id);
    controller.showRecord(context.selectedRecord);
  }
  async function tick() {
    await flush();
    const entries = [...timers];
    for (const [id, cb] of entries) if (timers.delete(id)) cb();
    await flush();
  }
  async function refocus() {
    windows.get('focus')?.();
    documents.get('visibilitychange')?.();
    await flush();
  }
  function select(...ids) {
    for (const id of ids) state.selected.set(String(id), work(id));
  }
  const click = (id) => get(id).handlers.click({ detail: 1 });
  const submit = () => get('exportBatchForm').handlers.submit({ preventDefault() {} });
  function key(key, handler) {
    const event = { key, preventDefault() { this.prevented = true; }, stopPropagation() { this.stopped = true; } };
    handler(event);
    return event;
  }
  return { get, show, state, click, select, submit, controller, downloads, notices, calls, tick, refocus, timers,
    key, documents, focused: () => focused };
}

test('opening, refocusing or reloading either workbench never lists exports or offers a task panel', async () => {
  assert.doesNotMatch(html, /id="(?:exportTasksToggle|exportTasksPanel|exportTaskList|exportTaskTemplate)"/);
  const h = harness(() => ({}));
  h.show(17);
  h.controller.initialize();
  await h.refocus();
  await h.tick();
  assert.deepEqual(h.calls, []);
  assert.equal(h.timers.size, 0);
  assert.deepEqual(h.downloads, []);
});

test('a single download freezes the clicked artwork, polls its returned ID and downloads once', async () => {
  const create = deferred();
  let status = 'running';
  const h = harness(call => call.method === 'POST' ? create.promise : job('a1', status));
  h.show(17);
  h.click('detailDownloadClean');
  h.click('detailDownloadOriginal'); // Double-submit through the same detail while POST is pending.
  h.show(18);
  create.resolve(job('a1', 'queued'));
  await flush();
  h.show(17);
  assert.equal(h.get('detailDownloadOriginal').disabled, true);
  assert.equal(h.get('detailExportStatus').hidden, true);
  assert.equal(h.get('detailExportStatus').textContent, '');
  assert.equal(h.get('detailDownload').attrs['aria-busy'], 'true');
  h.click('detailDownload');
  h.key('ArrowDown', h.get('detailDownload').handlers.keydown);
  assert.equal(h.get('detailDownloadMenu').hidden, true);
  h.show(18);
  assert.equal(h.get('detailExportStatus').hidden, true);
  await h.tick();
  status = 'ready';
  await h.tick();
  await h.tick();
  await h.refocus();
  assert.deepEqual(h.calls[0], { method: 'POST', url: endpoint, body: { kind: 'single', image_ids: [17], artworks: {17: work(17).artwork_ref}, mode: 'clean' } });
  assert.deepEqual(h.calls.slice(1).map(call => [call.method, call.url]), [
    ['GET', endpoint + '/a1'], ['GET', endpoint + '/a1'],
  ]);
  assert.deepEqual(h.downloads, [endpoint + '/a1/download']);
  assert.deepEqual(h.notices, []);
  assert.equal(h.timers.size, 0);
  assert.equal(h.get('detailExportStatus').hidden, true);
  // The new page has no references to the previous page's download.
  const restored = harness(() => job('a1', 'ready'));
  await restored.refocus();
  await restored.tick();
  assert.deepEqual(restored.calls, []);
  assert.deepEqual(restored.downloads, []);
});

test('concurrent single exports keep late preparation and submission errors on the initiating artwork', async () => {
  const first = deferred(), second = deferred();
  const h = harness(({ method, body }) => {
    if (method === 'POST') return body.image_ids[0] === 41 ? first.promise : second.promise;
    return job('older-job', 'failed', { image: 41, reason: '文件格式不受支持' });
  });
  h.show(41);
  h.click('detailDownloadClean');
  h.show(42);
  h.click('detailDownloadOriginal');
  first.resolve(job('older-job', 'running', { image: 41 }));
  await flush();
  await h.tick();
  assert.doesNotMatch(h.get('detailExportStatus').textContent, /文件格式不受支持/);
  assert.ok(h.notices.some(message => /#41.*文件格式不受支持/.test(message)));
  h.show(43);
  second.reject(new Error('读取超时'));
  await flush();
  assert.equal(h.get('detailExportStatus').hidden, true);
  assert.ok(h.notices.some(message => /#42.*读取超时/.test(message)));
  h.show(41);
  assert.match(h.get('detailExportStatus').textContent, /文件格式不受支持/);
  h.show(42);
  assert.match(h.get('detailExportStatus').textContent, /读取超时/);
  assert.equal(h.get('detailDownloadOriginal').disabled, false);
  assert.deepEqual(h.downloads, []);
});

test('batch confirmation freezes the current IDs and mode and preserves later selection changes', async () => {
  const create = deferred();
  const h = harness(({ method }) => method === 'POST' ? create.promise :
    job('batch-A', 'ready', { kind: 'batch', reason: '原图不存在' }));
  h.select(14);
  h.controller.openBatch();
  h.select(27);
  h.get('exportBatchForm').elements.exportMode.value = 'clean';
  const pending = h.submit();
  h.state.selected.delete('14');
  h.select(51);
  create.resolve(job('batch-A', 'running', { kind: 'batch' }));
  await pending;
  assert.equal(h.get('exportBatchDialog').open, false);
  await h.tick();
  await h.tick();
  assert.deepEqual(h.calls, [
    { method: 'POST', url: endpoint, body: { kind: 'batch', image_ids: [14, 27], artworks: {14: work(14).artwork_ref, 27: work(27).artwork_ref}, mode: 'clean' } },
    { method: 'GET', url: endpoint + '/batch-A', body: null },
  ]);
  assert.deepEqual([...h.state.selected.keys()], ['27', '51']);
  assert.deepEqual(h.downloads, [endpoint + '/batch-A/download']);
  assert.ok(h.notices.some(message => /原图不存在/.test(message) && /1/.test(message)));
});

test('batch creation failure or too many selections leaves an actionable reason in the confirm dialog', async () => {
  const h = harness(() => Promise.reject(new Error('已有批量任务正在打包')));
  h.select(14);
  h.controller.openBatch();
  await h.submit();
  assert.match(h.get('exportBatchError').textContent, /已有批量任务/);
  assert.equal(h.get('exportBatchDialog').open, true);
  for (let i = 1; i <= 501; i++) h.select(i);
  h.controller.openBatch();
  assert.equal(h.get('exportBatchForm').elements.exportMode.value, 'original');
  assert.equal(h.get('exportBatchConfirm').disabled, true);
  assert.match(h.get('exportBatchError').textContent, /500/);
  await h.submit();
  assert.equal(h.calls.length, 1);
  assert.deepEqual(h.downloads, []);
});

test('a batch with no successful files reports the reason without downloading', async () => {
  const failed = job('batch-empty', 'failed', { kind: 'batch', reason: '源文件不存在' });
  failed.failures.push({ image_id: 43, filename: '43.png', reason: '图片已损坏' });
  failed.failed = failed.processed = 2;
  const h = harness(({ method }) => method === 'POST' ? job('batch-empty', 'queued', { kind: 'batch' }) : failed);
  h.select(17, 43);
  h.controller.openBatch();
  await h.submit();
  await h.tick();
  await h.tick();
  assert.deepEqual(h.downloads, []);
  assert.equal(h.timers.size, 0);
  assert.ok(h.notices.some(message => /2/.test(message) && /源文件不存在/.test(message)));
  assert.deepEqual([...h.state.selected.keys()], ['17', '43']);
});

test('a successful batch downloads silently even when the file is already ready at submission', async () => {
  const h = harness(() => job('batch-fast', 'ready', { kind: 'batch' }));
  h.select(17, 43);
  h.controller.openBatch();
  const pending = h.submit();
  await h.submit();
  await pending;
  await h.tick();
  assert.deepEqual(h.downloads, [endpoint + '/batch-fast/download']);
  assert.equal(h.calls.length, 1);
  assert.deepEqual(h.notices, []);
});

test('a temporary per-ID polling error can recover, and a missing job stops without resubmitting', async () => {
  for (const httpStatus of [503, 404, 410]) {
    let reads = 0;
    const h = harness(({ method }) => {
      if (method === 'POST') return job('issued-job', 'queued');
      if (++reads === 1) throw Object.assign(new Error('导出任务暂不可用'), { status: httpStatus });
      return job('issued-job', 'ready');
    });
    h.show(17);
    await h.click('detailDownloadOriginal');
    for (let i = 0; i < 5; i++) await h.tick();
    assert.deepEqual(h.calls.filter(call => call.method === 'POST').map(call => call.url), [endpoint]);
    assert.ok(h.calls.slice(1).every(call => call.url === endpoint + '/issued-job'));
    assert.deepEqual(h.downloads, httpStatus === 503 ? [endpoint + '/issued-job/download'] : []);
    assert.equal(h.timers.size, 0);
    assert.equal(h.get('detailDownloadOriginal').disabled, false);
    if (httpStatus !== 503) assert.equal(h.get('detailExportStatus').hidden, false);
  }
});

test('ArrowDown and Escape move focus between the download button and its original-mode action', () => {
  const h = harness(() => ({}));
  h.show(27);
  assert.equal(h.key('ArrowDown', h.get('detailDownload').handlers.keydown).prevented, true);
  assert.equal(h.get('detailDownloadMenu').hidden, false);
  assert.equal(h.focused(), 'detailDownloadOriginal');
  const escape = h.key('Escape', h.documents.get('keydown'));
  assert.equal(escape.prevented, true);
  assert.equal(h.get('detailDownloadMenu').hidden, true);
  assert.equal(h.focused(), 'detailDownload');
  assert.equal(h.get('detailDialog').open, true);
  h.click('detailDownload');
  h.documents.get('pointerdown')({ target: { closest: () => null } });
  assert.equal(h.get('detailDownloadMenu').hidden, true);
  assert.deepEqual(h.calls, []);
});
