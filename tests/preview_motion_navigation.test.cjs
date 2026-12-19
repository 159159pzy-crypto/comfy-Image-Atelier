const { artworkLinks, work } = require('./artwork-record.cjs');
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const app = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
const single = fs.readFileSync(path.join(__dirname, '../static/single-gallery.js'), 'utf8');
const historyDetail = fs.readFileSync(path.join(__dirname, '../static/history-detail.js'), 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));
const record = id => ({ ...work(id), filename: `${id}.png`, settings: { workbench: 'single' } });
function deferred() { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; }
function install(ctx, source, name) {
  let start = source.indexOf(`function ${name}(`);
  if (source.slice(start - 6, start) === 'async ') start -= 6;
  vm.runInContext(source.slice(start, source.indexOf('\n}', start) + 2), ctx);
}
function setup() {
  const displayed = [], notices = [], pages = [];
  const image = { src: artworkLinks.image(work(1)), currentSrc: artworkLinks.image(work(1)), hidden: false, style: {}, decode: async () => {}, getAttribute() { return this.src; }, focus() {} };
  const ctx = vm.createContext({ artworkLinks,
    imagePreview: { phase: 'open', context: { kind: 'random' }, navigationRequest: 0, navigationCursor: null, token: 0, committedSrc: artworkLinks.image(work(1)) },
    selectedRecord: record(1), historyItems: [1, 2, 3, 4].map(record), historyPage: 1, historyPages: 2,
    ui: { imagePreviewImage: image, imagePreviewTitle: {}, imagePreviewStatus: {}, imagePreviewDialog: { classList: { add() {}, remove() {} } } },
    selectedHistoryLocation: () => ({ page: 1, items: ctx.historyItems, index: ctx.historyItems.findIndex(value => value.id === ctx.selectedRecord.id) }),
    loadHistoryPageForPreview: async page => { pages.push(page); return { page, items: [5, 6, 7].map(record) }; },
    switchPreviewImage: async value => { displayed.push(value.id); ctx.selectedRecord = value; ctx.imagePreview.phase = 'open'; return true; },
    renderHistoryPage() {}, updatePreviewNavigation() {}, announcePreview: value => notices.push(value),
    cancelImagePreviewAnimation() {}, layoutImagePreview() {},
  });
  for (const name of ['historyViewState', 'previewHistoryView', 'previewNeighbor', 'navigatePreview']) install(ctx, app, name);
  return { ctx, displayed, notices, pages, image };
}
test('three rapid random navigation intents reach the third neighbor without decoding intermediate images', async () => {
  const h = setup();
  await Promise.all([h.ctx.navigatePreview(1), h.ctx.navigatePreview(1), h.ctx.navigatePreview(1)]);
  assert.deepEqual(h.displayed, [4]);
});
test('reversing navigation while a page is loading accumulates from the intended cursor', async () => {
  const h = setup(), pending = deferred(); h.ctx.selectedRecord = record(4);
  h.ctx.loadHistoryPageForPreview = page => { h.pages.push(page); return pending.promise; };
  const first = h.ctx.navigatePreview(1), second = h.ctx.navigatePreview(1), third = h.ctx.navigatePreview(-1);
  pending.resolve({ page: 2, items: [5, 6, 7].map(record) });
  await Promise.all([first, second, third]);
  assert.deepEqual(h.pages, [2]); assert.deepEqual(h.displayed, [5]);
});
test('a pending cursor cannot repaint after its dialog owner changes', async () => {
  const h = setup(), pending = deferred(); h.ctx.selectedRecord = record(4);
  h.ctx.loadHistoryPageForPreview = () => pending.promise;
  const operation = h.ctx.navigatePreview(1); await flush();
  h.ctx.imagePreview.context = { kind: 'single' }; h.ctx.imagePreview.navigationRequest++;
  pending.resolve({ page: 2, items: [5].map(record) }); await operation;
  assert.deepEqual(h.displayed, []);
});

test('history invalidation cancels an old page cursor and the next arrow uses refreshed ordering', async () => {
  const h = setup(), pending = deferred();
  const view = { kind: 'home', queryEpoch: 0, requestId: 0, cache: new Map([[1, {}]]), page: 1, pages: 2, items: [record(4)] };
  h.ctx.imagePreview.context.historyView = view; h.ctx.selectedRecord = record(4); h.ctx.imagePreview.committedSrc = artworkLinks.image(work(4));
  h.ctx.selectedHistoryLocation = () => ({ page: view.page, items: view.items, index: view.items.findIndex(item => item.id === h.ctx.selectedRecord.id) });
  h.ctx.loadHistoryPageForPreview = () => pending.promise; h.ctx.clearPreviewCache = () => {};
  for (const name of ['currentPreviewRecord', 'restorePreviewCommittedImage']) install(h.ctx, app, name);
  install(h.ctx, historyDetail, 'invalidateHistoryView');
  const old = h.ctx.navigatePreview(1); await flush();
  h.ctx.invalidateHistoryView(view); await flush();
  assert.equal(h.ctx.imagePreview.navigationCursor, null); assert.equal(h.ctx.imagePreview.phase, 'open');
  assert.equal(view.cache.size, 0); assert.equal(h.image.src, artworkLinks.image(work(4))); assert.equal(h.image.style.opacity, '1');
  view.items = [record(4), record(9)];
  pending.resolve({ page: 2, items: [record(5)] }); await old;
  assert.deepEqual(h.displayed, []);
  await h.ctx.navigatePreview(1); assert.deepEqual(h.displayed, [9]);
});

test('invalidating another list never cancels the current preview owner or single navigation', () => {
  const h = setup(), archivedView = { kind: 'home', queryEpoch: 0, requestId: 0, cache: new Map() };
  const current = { kind: 'home' }, cursor = { promise: Promise.resolve({}) };
  h.ctx.imagePreview.context.historyView = current; h.ctx.imagePreview.navigationCursor = cursor;
  install(h.ctx, historyDetail, 'invalidateHistoryView');
  h.ctx.invalidateHistoryView(archivedView);
  assert.equal(h.ctx.imagePreview.navigationCursor, cursor); assert.equal(h.ctx.imagePreview.navigationRequest, 0);
  h.ctx.imagePreview.context = { kind: 'single', historyView: archivedView };
  h.ctx.invalidateHistoryView(archivedView);
  assert.equal(h.ctx.imagePreview.navigationCursor, cursor); assert.equal(h.ctx.imagePreview.navigationRequest, 0);
});
test('failed latest decode resets intent and restores the last committed bitmap and detail together', async () => {
  const h = setup();
  for (const name of ['currentPreviewRecord', 'restorePreviewCommittedImage']) install(h.ctx, app, name);
  h.ctx.switchPreviewImage = async () => { h.image.src = artworkLinks.image(work(2)); h.image.style.opacity = '0'; return false; };
  await h.ctx.navigatePreview(1);
  assert.equal(h.ctx.selectedRecord.id, 1); assert.equal(h.image.src, artworkLinks.image(work(1)));
  assert.equal(h.image.style.opacity, '1'); assert.equal(h.ctx.imagePreview.navigationCursor, null);
});
test('single cursor accumulates three rapid directions across one older-history read', async () => {
  const h = setup(), state = { viewerOpen: true, viewerRecord: record(4), items: [4, 3].map(record), epoch: 1, navigationIntent: 0, hasMore: true, failedImages: new Set() };
  h.ctx.imagePreview.context = { kind: 'single' }; h.ctx.singleGalleryState = state;
  h.ctx.singleGalleryLoad = async () => { h.pages.push(1); state.items.push(record(2), record(1)); state.hasMore = false; };
  h.ctx.singleGallerySelect = async value => { h.displayed.push(value.id); state.viewerRecord = value; h.ctx.imagePreview.phase = 'open'; return true; };
  install(h.ctx, single, 'singleGalleryNavigate');
  await Promise.all([h.ctx.singleGalleryNavigate(1), h.ctx.singleGalleryNavigate(1), h.ctx.singleGalleryNavigate(1)]);
  assert.deepEqual(h.pages, [1]); assert.deepEqual(h.displayed, [1]);
});
test('a superseded element decode cannot commit a record or overwrite the newest source', async () => {
  const h = setup(), old = deferred();
  h.ctx.preloadRecord = async () => ({}); h.ctx.playPreviewAnimation = async () => true;
  h.ctx.liveImagePreviewFrame = () => ({}); h.ctx.previewMotion = (_, value) => value;
  h.ctx.imagePreviewFrame = () => ({ transform: 'none' }); h.ctx.imagePreviewReducedMotion = () => true;
  h.ctx.previewPositionLabel = () => ''; h.ctx.preloadPreviewNeighbors = () => {}; h.ctx.renderDetail = () => {};
  h.image.decode = () => h.image.src === artworkLinks.image(work(2)) ? old.promise : Promise.resolve();
  Object.assign(h.ctx, { detailContext: null, regenerationRequest: 0, regenerationOptions: {}, closeRegenerationDrawers() {} });
  for (const name of ['currentPreviewRecord', 'setCurrentPreviewRecord', 'switchPreviewImage', 'updateDetailRecord']) install(h.ctx, app, name);
  h.ctx.imagePreview.navigationRequest = 1; h.ctx.imagePreview.phase = 'switching';
  const first = h.ctx.switchPreviewImage(record(2), 1); await flush();
  assert.equal(h.ctx.selectedRecord.id, 1, 'preparing a bitmap does not commit its detail');
  h.ctx.imagePreview.navigationRequest = 2;
  await h.ctx.switchPreviewImage(record(3), 2);
  old.resolve(); assert.equal(await first, false);
  assert.equal(h.ctx.selectedRecord.id, 3); assert.equal(h.image.src, artworkLinks.image(work(3)));
  assert.equal(h.ctx.imagePreview.committedSrc, artworkLinks.image(work(3)));
});

function deletionNavigationSetup() {
  const h = setup(), current = h.ctx.selectedRecord;
  h.ctx.singleGalleryState = { viewerOpen: true, viewerRecord: current, lastCompleted: current, items: [current, record(2)], total: 2,
    epoch: 1, request: 1, selectionRequest: 1, navigationIntent: 1, navigationCursor: null, failedImages: new Set() };
  h.ctx.imagePreview.context = { kind: 'single', record: current, onRecordCommit: item => {
    h.displayed.push(item.id); h.ctx.selectedRecord = item; h.ctx.singleGalleryState.viewerRecord = item;
  } };
  h.ctx.imagePreview.preloaded = new Map();
  h.ctx.artworkFavoritesState = { missingRecords: new Set(), selected: new Map(), records: new Map(), memberships: new Map() };
  h.ctx.artworkRenderCards = () => {};
  for (const name of ['currentPreviewRecord', 'setCurrentPreviewRecord', 'restorePreviewCommittedImage']) install(h.ctx, app, name);
  install(h.ctx, single, 'singleGalleryInvalidate');
  install(h.ctx, fs.readFileSync(path.join(__dirname, '../static/artwork-favorites.js'), 'utf8'), 'artworkForgetMissing');
  return h;
}

test('external batch deletion cancels a pending single cursor and settles its surviving committed image', async () => {
  const h = deletionNavigationSetup(), pending = deferred(), state = h.ctx.singleGalleryState;
  state.items = [h.ctx.selectedRecord]; state.hasMore = true;
  h.ctx.singleGalleryLoad = () => pending.promise;
  h.ctx.singleGallerySelect = async item => { h.displayed.push(item.id); return true; };
  install(h.ctx, single, 'singleGalleryNavigate');
  const operation = h.ctx.singleGalleryNavigate(1); await flush();
  const request = h.ctx.imagePreview.navigationRequest, selection = state.selectionRequest;
  assert.equal(h.ctx.imagePreview.phase, 'switching'); assert.ok(state.navigationCursor);
  h.ctx.artworkForgetMissing([2]); await flush();
  assert.ok(h.ctx.imagePreview.navigationRequest > request); assert.ok(state.selectionRequest > selection);
  assert.equal(state.navigationCursor, null); assert.equal(h.ctx.imagePreview.navigationCursor, null);
  assert.equal(h.ctx.imagePreview.phase, 'open'); assert.equal(h.image.src, artworkLinks.image(work(1)));
  assert.equal(h.image.style.opacity, '1');
  pending.resolve(); await operation;
  assert.deepEqual(h.displayed, []); assert.equal(h.ctx.selectedRecord.id, 1); assert.equal(h.ctx.imagePreview.phase, 'open');
});

test('external batch deletion during single image decode cannot reintroduce the deleted neighbor', async () => {
  const h = deletionNavigationSetup(), oldDecode = deferred();
  h.ctx.preloadRecord = async () => ({}); h.ctx.playPreviewAnimation = async () => true;
  h.ctx.liveImagePreviewFrame = () => ({}); h.ctx.previewMotion = (_, value) => value;
  h.ctx.imagePreviewFrame = () => ({ transform: 'none' }); h.ctx.imagePreviewReducedMotion = () => true;
  h.ctx.previewPositionLabel = () => ''; h.ctx.preloadPreviewNeighbors = () => {};
  h.image.decode = () => h.image.src === artworkLinks.image(work(2)) ? oldDecode.promise : Promise.resolve();
  install(h.ctx, app, 'switchPreviewImage');
  h.ctx.imagePreview.phase = 'switching'; h.ctx.imagePreview.navigationRequest = 1;
  const operation = h.ctx.switchPreviewImage(record(2), 1); await flush();
  assert.equal(h.image.src, artworkLinks.image(work(2))); assert.equal(h.ctx.selectedRecord.id, 1);
  h.ctx.artworkForgetMissing([2]); await flush();
  oldDecode.resolve(); assert.equal(await operation, false);
  assert.deepEqual(h.displayed, []); assert.equal(h.ctx.selectedRecord.id, 1);
  assert.equal(h.ctx.singleGalleryState.viewerRecord.id, 1);
  assert.equal(h.ctx.imagePreview.context.record.id, 1); assert.equal(h.image.src, artworkLinks.image(work(1)));
  assert.equal(h.ctx.imagePreview.phase, 'open'); assert.equal(h.image.style.opacity, '1');
});

test('deletion recovery cannot settle an obsolete owner or overwrite a navigation started while restore decodes', async () => {
  for (const change of ['new-navigation', 'new-context', 'closing', 'closed']) {
    const h = deletionNavigationSetup(), restoreDecode = deferred();
    h.image.src = artworkLinks.image(work(2)); h.image.style.opacity = '0';
    h.image.decode = () => restoreDecode.promise;
    h.ctx.imagePreview.phase = 'switching';
    h.ctx.artworkForgetMissing([2]);
    if (change === 'new-navigation') h.ctx.imagePreview.navigationRequest++;
    if (change === 'new-context') h.ctx.imagePreview.context = { kind: 'single', record: record(3) };
    const phase = ['closing', 'closed'].includes(change) ? change : 'switching';
    h.ctx.imagePreview.phase = phase; h.image.src = artworkLinks.image(work(3)); h.image.style.opacity = '.4';
    restoreDecode.resolve(); await flush();
    assert.equal(h.ctx.imagePreview.phase, phase, change);
    assert.equal(h.image.src, artworkLinks.image(work(3)), change); assert.equal(h.image.style.opacity, '.4', change);
  }
});
