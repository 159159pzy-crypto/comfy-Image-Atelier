const { artworkLinks, work } = require('./artwork-record.cjs');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
function load(ctx, ...names) {
  for (const name of names) {
    const start = source.indexOf(`function ${name}(`);
    assert.ok(start >= 0, name);
    vm.runInContext(source.slice(start, source.indexOf('\n}', start) + 2), ctx);
  }
}
function element(tag = '') {
  const classes = new Set(), attributes = new Map(), listeners = new Map();
  return {
    tag, children: [], style: {}, dataset: {}, hidden: false, complete: false,
    classList: { add: value => classes.add(value), remove: value => classes.delete(value), contains: value => classes.has(value) },
    setAttribute: (key, value) => attributes.set(key, value), getAttribute: key => attributes.get(key) ?? null,
    removeAttribute(key) { if (key === 'src') this.src = ''; attributes.delete(key); },
    addEventListener: (name, handler) => listeners.set(name, handler), listeners,
    append(child) { child.remove(); child.parentElement = this; this.children.push(child); },
    insertBefore(child, before) { child.remove(); child.parentElement = this; const index = this.children.indexOf(before); this.children.splice(index < 0 ? this.children.length : index, 0, child); },
    remove() { if (this.parentElement) { const parent = this.parentElement; parent.children.splice(parent.children.indexOf(this), 1); this.parentElement = null; } },
    replaceChildren(...children) { this.children.forEach(child => { child.parentElement = null; }); this.children = []; children.forEach(child => this.append(child)); },
    set innerHTML(value) {
      this.markup = value;
      if (tag === 'button') {
        this.image = element('img');
        this.image.dataset.thumbnailUrl = value.match(/\bdata-thumbnail-url="([^"]+)"/)[1];
        this.failure = { hidden: true };
        this.title = { textContent: '' }; this.description = { textContent: '' };
      }
    },
    get innerHTML() { return this.markup || ''; },
    querySelector(selector) {
      if (tag === 'article') return ['button', '.image-card-open'].includes(selector) ? this.children[0] : this.children[0]?.querySelector(selector);
      return selector === 'img' ? this.image : selector === '.card-copy strong' ? this.title : selector === '.card-copy span' ? this.description : this.failure;
    },
    querySelectorAll(selector) { return selector === 'img' ? this.children.flatMap(article => article.children.map(button => button.image).filter(Boolean)) : []; },
  };
}
function setup() {
  const opened = [], attachments = [], removed = [], gallery = element('gallery');
  const empty = { hidden: false, querySelector: () => ({ textContent: '' }) };
  const ctx = vm.createContext({ artworkLinks,
    document: { createElement: element }, escapeHtml: value => String(value || ''), openDetail: record => opened.push(record),
    ui: { gallery, emptyState: empty, pageLabel: {}, prevPage: {}, nextPage: {}, historyCount: {} },
    config: {}, historyDirty: true, historyPage: 1, historyPages: 1, historyItems: [], historyCache: new Map(), updatePreviewNavigation() {},
    DetailImageIntent: { bind() {}, take() { return null; } },
    ArtworkThumbnails: { attach: (...args) => attachments.push(args), remove: article => removed.push(article), refresh() {} },
  });
  load(ctx, 'historyViewState', 'card', 'cacheHistoryPage', 'renderHistoryPage');
  return { ctx, gallery, opened, attachments, removed };
}
const record = (id, workbench = 'random') => ({ ...work(id), filename: `${id}.png`, sequence: id, sample_seed: 0, settings: { workbench } });

test('history cards schedule thumbnails for both workbenches and have a separate retry button', () => {
  const { ctx, opened, attachments } = setup();
  for (const workbench of ['random', 'single']) {
    const value = record(7, workbench), card = ctx.card(value, 0), button = card.children[0];
    assert.equal(button.image.dataset.thumbnailUrl, artworkLinks.image(work(7), 'thumbnail'));
    assert.equal(button.image.src, undefined, 'the scheduler owns assigning src');
    assert.match(button.innerHTML, /decoding="async"/);
    assert.equal(card.children[1].className, 'image-retry');
    assert.equal(card.children[1].hidden, true);
    assert.deepEqual(attachments.at(-1), [card, button.image, card.children[1]]);
    button.listeners.get('click')();
    assert.equal(opened.at(-1), value, 'the thumbnail still opens the original record details');
  }
});

test('history paging detaches old cards and keeps its rendered list bounded', () => {
  const { ctx, gallery, removed } = setup();
  ctx.renderHistoryPage({ page: 1, pages: 3, total: 50, items: Array.from({ length: 24 }, (_, index) => record(index + 1)) });
  const prior = gallery.querySelectorAll('img');
  const priorCards = [...gallery.children];
  assert.equal(prior.length, 24);
  ctx.renderHistoryPage({ page: 2, pages: 3, total: 50, items: Array.from({ length: 24 }, (_, index) => record(index + 25, 'single')) });
  assert.equal(gallery.children.length, 24);
  assert.ok(priorCards.every(card => !card.parentElement));
  assert.ok(gallery.querySelectorAll('img').every((image, index) => image.dataset.thumbnailUrl === artworkLinks.image(work(index + 25), 'thumbnail')));
  assert.deepEqual(removed, priorCards, 'all detached cards release queued work through the loader');
});
test('a repeated numeric id with a different version releases its old image node and request', () => {
  const { ctx, gallery, removed, opened } = setup();
  const prior = record(1), updated = { ...prior, artwork_ref: 'f'.repeat(32) + prior.artwork_ref.slice(32) };
  for (const item of [prior, updated]) {
    ctx.renderHistoryPage({ page: 1, pages: 1, total: 1, items: [item] });
  }
  assert.equal(removed.length, 1);
  assert.equal(gallery.children.length, 1);
  assert.notEqual(gallery.children[0], removed[0]);
  assert.equal(gallery.querySelectorAll('img')[0].dataset.thumbnailUrl, artworkLinks.image(updated, 'thumbnail'));
  gallery.children[0].querySelector('button').listeners.get('click')();
  assert.equal(opened.at(-1), updated);
});

test('selection handles the main card without opening details and decoration preserves its image', () => {
  const { ctx, gallery, opened } = setup();
  const picked = [], decorated = [];
  ctx.artworkActivateCard = value => { picked.push(value.id); return true; };
  ctx.decorateArtworkCard = (article, value, main) => decorated.push({ article, value, main });
  const value = record(3);
  ctx.renderHistoryPage({ page: 1, pages: 1, total: 1, items: [value] });
  const node = gallery.children[0], image = node.children[0].image;
  node.children[0].listeners.get('click')();
  assert.deepEqual(picked, [3]); assert.equal(opened.length, 0);
  ctx.renderHistoryPage({ page: 1, pages: 1, total: 1, items: [{ ...value, folder_ids: ['portrait'] }] });
  assert.equal(gallery.children[0], node); assert.equal(node.children[0].image, image);
  assert.equal(decorated.at(-1).main, node.children[0]);
  assert.deepEqual(decorated.at(-1).value.folder_ids, ['portrait']);
});

test('unchanged refresh preserves image nodes and focus targets; metadata and click use newest record', () => {
  const { ctx, gallery, opened } = setup();
  const first = record(1), second = record(2);
  ctx.renderHistoryPage({ page: 1, pages: 1, total: 2, items: [first, second] });
  const nodes = [...gallery.children], images = gallery.querySelectorAll('img');
  const updated = { ...first, filename: 'updated.png' };
  ctx.renderHistoryPage({ page: 1, pages: 1, total: 2, items: [updated, second] });
  assert.deepEqual(gallery.children, nodes);
  assert.deepEqual(gallery.querySelectorAll('img'), images);
  assert.equal(nodes[0].querySelector('.card-copy strong').textContent, 'updated.png');
  nodes[0].querySelector('button').listeners.get('click')();
  assert.equal(opened.at(-1), updated);
  ctx.renderHistoryPage({ page: 1, pages: 1, total: 2, items: [second, updated] });
  assert.equal(gallery.children[0], nodes[1]);
  assert.equal(gallery.children[1], nodes[0]);
});

test('legacy details display the cached preview and never report the thumbnail as the original size', async () => {
  const detailImage = element('img'), detailImageStatus = element('span'), outputSize = {};
  const saved = work(4, { original: { status: 'unverified', code: 'legacy' }, preview: { status: 'missing' } });
  const ctx = vm.createContext({
    artworkLinks, ui: { detailImage, detailImageStatus, detailStats: { querySelector: () => outputSize } },
    detailContext: {}, selectedRecord: saved,
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/single-details.js'), 'utf8'), ctx);
  load(ctx, 'clearDetailImage', 'prepareDetailImage');
  detailImage.decode = async () => {};
  ctx.prepareDetailImage(saved);
  await ctx.detailContext.imageDecode;
  assert.equal(detailImage.src, artworkLinks.image(saved));
  assert.equal(detailImage.getAttribute('aria-label'), '放大查看');
  assert.equal(detailImageStatus.hidden, true);
  Object.assign(detailImage, { complete: true, currentSrc: detailImage.src, naturalWidth: 512, naturalHeight: 256 });
  detailImage.setAttribute('src', detailImage.src);
  ctx.bindDetailImageSize(saved);
  assert.equal(outputSize.textContent, '—');
  detailImage.decode = () => Promise.reject(new Error('not found'));
  ctx.prepareDetailImage(saved);
  await ctx.detailContext.imageDecode.catch(() => {});
  assert.equal(detailImageStatus.textContent, '暂无预览');
});

test('recovering a connection retries only the same failed legacy detail, even if the error arrives later', async () => {
  const detailImage = element('img'), detailImageStatus = element('span'), attempts = [];
  const saved = work(7, { original: { status: 'unverified', code: 'legacy' } });
  const ctx = vm.createContext({
    artworkLinks, ui: { detailImage, detailImageStatus, detailDialog: { open: true } },
    detailContext: {}, selectedRecord: saved, ArtworkThumbnails: { environmentReady() {} },
    singleGalleryEnvironmentReady() {},
  });
  load(ctx, 'clearDetailImage', 'prepareDetailImage', 'retryLegacyPreviews');
  detailImage.decode = () => new Promise((resolve, reject) => attempts.push({ resolve, reject }));
  ctx.prepareDetailImage(saved);
  ctx.retryLegacyPreviews();
  assert.equal(attempts.length, 1);
  attempts[0].reject();
  await new Promise(setImmediate);
  assert.equal(attempts.length, 2);
  attempts[1].reject();
  await new Promise(setImmediate);
  assert.equal(attempts.length, 2);
  ctx.retryLegacyPreviews();
  await new Promise(setImmediate);
  assert.equal(attempts.length, 3);
  attempts[2].resolve();
  ctx.retryLegacyPreviews();
  await new Promise(setImmediate);
  assert.equal(attempts.length, 3);
  ctx.prepareDetailImage(saved);
  ctx.retryLegacyPreviews();
  ctx.selectedRecord = work(9);
  ctx.prepareDetailImage(ctx.selectedRecord);
  attempts[3].reject();
  attempts[4].reject();
  ctx.retryLegacyPreviews();
  await new Promise(setImmediate);
  assert.equal(attempts.length, 5);
  assert.equal(detailImage.src, artworkLinks.image(work(9)));
});

test('details load the original for both workbenches and release it only after the dialog closes', async () => {
  const { artworkFacts } = await import('../static/modules/artwork-details.mjs');
  const image = element('img');
  image.decode = async () => {};
  const negativeLabel = { firstChild: { textContent: '' } }, positiveLabel = { firstChild: {} };
  const ctx = vm.createContext({
    artworkLinks, ui: { revealImageFile: {}, detailImage: image, detailImageStatus: element('span'),
      detailDialog: { open: true, classList: { toggle() {}, remove() {} } }, detailMeta: {}, detailPositive: { closest: () => positiveLabel },
      detailNegative: { closest: () => negativeLabel }, detailStats: element('dl'), detailSelection: element('section'),
      detailMain: { append() {} }, detailScroll: {}, variantButton: {}, reproduceImage: {}, redrawSections: {},
      variantModes: { querySelectorAll: () => [] }, replayDrawer: { querySelector: () => ({}) } },
    artworkFacts, initialized: true, selectedRecord: null, resetRevealImageFile() {}, closeRegenerationDrawers() {},
    normalizeSettings: () => { throw Error('editor defaults cannot supply historical facts'); }, escapeHtml: String,
    detailContext: { origin: 'random' }, closeImagePreview() {}, regenerationRequest: 0, regenerationOptions: {}, document: { getElementById: () => null, querySelector: () => null },
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/single-details.js'), 'utf8'), ctx);
  load(ctx, 'loraRuntimeMarkup', 'clearDetailImage', 'prepareDetailImage', 'updateHistoryEditActions', 'renderDetail', 'finishDetailClose');
  for (const zero of [true, false]) {
    const item = record(7); item.settings.zero_negative = zero; item.negative_prompt = 'original negative';
    ctx.renderDetail(item);
    assert.equal(ctx.ui.detailNegative.value, 'original negative');
    assert.equal(negativeLabel.firstChild.textContent, zero ? '负面提示词 · 编码后条件置零' : '负面提示词');
    assert.match(ctx.ui.detailStats.innerHTML, zero ? /<dd>置零<\/dd>/ : /<dd>使用负面提示词<\/dd>/);
  }
  for (const workbench of ['random', 'single']) {
    ctx.detailContext = { origin: workbench };
    ctx.ui.detailDialog.open = true;
    ctx.renderDetail(record(7, workbench));
    assert.equal(image.src, artworkLinks.image(work(7)));
    image.onload = image.onerror = () => {};
    ctx.finishDetailClose();
    assert.equal(image.src, artworkLinks.image(work(7)), 'a stale close event must not clear an open dialog');
    ctx.ui.detailDialog.open = false;
    ctx.finishDetailClose();
    assert.equal(image.src, '');
    assert.equal(image.onload, null);
    assert.equal(image.onerror, null);
    assert.equal(image.getAttribute('data-pending'), null);
    assert.equal(ctx.ui.detailImageStatus.hidden, true);
  }
});
