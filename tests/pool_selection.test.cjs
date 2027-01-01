const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
const plain = value => JSON.parse(JSON.stringify(value));
const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return { promise, resolve, reject }; };
function setup({ items = ['a', 'b', 'c'], request } = {}) {
  const calls = [], messages = [];
  let saves = 0;
  const view = { query: '', sort: '', selectedOnly: false, filters: { collection: '', customGroup: '', categories: [], traits: [], gender: '', hair: '', eye: '', series: '' } };
  const ui = new Proxy({}, { get: (target, name) => target[name] ||= { disabled: false, hidden: false, textContent: '', value: '' } });
  const ctx = vm.createContext({
    AbortController, poolQueryController: null, characterFacetCache: null, poolPreviews: { stop() {}, start() {} },
    console, ui, profile: 'anima', currentProfile: () => ctx.profile, currentView: () => view, clone: plain,
    draft: { pools: { pose: { mode: 'include', ids: [], excluded_ids: [] } } },
    activeSection: 'pose', poolPage: 1, poolPages: 1, poolItems: [], poolFacets: {}, poolRequest: 0,
    suspendedCatalog: null, favoritesRequest: 0, customGroupsRequest: 0, poolOpening: null,
    poolContextRevision: 0, poolSelectionOperation: null, poolResultContext: '', poolQueryStats: null,
    poolSelectionStats: new Map(), config: { catalog: { counts: { pose: items.length } } },
    poseItemCache: new Map(), favoritesAvailable: true, clearTimeout() {}, requestAnimationFrame: fn => fn(),
    renderPoolItems: () => ctx.updatePoolSelectionControls(), renderDimensions() {}, renderPoolSidebar() {}, updatePoolOverview() {}, updatePoseConflict() {},
    updateGenerationAvailability() {}, updateFavoriteSelectionButton() {},
    showPoolSelectionFeedback: (element, message) => { element.textContent = message; },
    schedulePersist: () => saves++, toast: text => messages.push(text),
    request: async (url, init) => {
      const body = JSON.parse(init.body); calls.push({ url, body });
      if (request) { const result = request(url, body); if (result !== undefined) return result; }
      const selected = s => items.filter(id => !s.excluded_ids.includes(id) && (s.mode === 'all' || s.ids.includes(id)));
      let matches = items.filter(id => !body.q || id.includes(body.q));
      if (body.selection) {
        const allowed = new Set(selected(body.selection));
        matches = matches.filter(id => allowed.has(id));
      }
      const checked = new Set(selected(body.selection_state));
      const stats = { total: matches.length, pool_total: items.length, selected_total: checked.size,
        matched_selected_total: matches.filter(id => checked.has(id)).length };
      if (url.endsWith('/ids')) return { ...stats, ids: matches };
      const pages = Math.max(1, Math.ceil(matches.length / body.limit)), page = Math.min(body.page, pages);
      return { ...stats, page, pages, items: matches.slice((page - 1) * body.limit, page * body.limit).map(id => ({ id })), facets: {} };
    },
  });
  ui.poolGrid.children = [];
  for (const name of ['includedPoolIds', 'setPoolItemsSelected', 'characterPickerSession', 'poolBrowserProfile', 'poolBrowserSelection', 'poolBrowserCount', 'selectedCount', 'selectionHas', 'poolQueryBody', 'invalidatePoolContext', 'poolSelectionContext', 'poolSelectionQuery', 'updatePoolSelectionControls', 'poolSelectionChanged', 'cachePoolSelectedTotal', 'changeGenerationPoolItems', 'renderPoolSelectionOverview', 'selectFilteredPool', 'setPoolMoreSelection', 'useEntirePool', 'clearPoolSelection', 'loadPool', 'toggleSelection', 'selectCurrentPage']) {
    const start = source.search(new RegExp(`^(?:async )?function ${name}\\(`, 'm'));
    assert.ok(start >= 0, name);
    vm.runInContext(source.slice(start, source.indexOf('\n}', start) + 2), ctx);
  }
  return { ctx, ui, view, calls, messages, saves: () => saves };
}

test('single catalog taps use the prompt snapshot and leave random candidates and totals untouched', async () => {
  const h = setup(), used = new Map();
  const { ctx } = h;
  ctx.draft.pools.pose = { mode: 'all', ids: [], excluded_ids: ['a'] };
  ctx.SinglePoolUI = {
    current: section => section === 'pose', profile: () => 'anima', active: () => true,
    ids: () => [...used.keys()], has: id => used.has(id),
    toggle(id, prompt) { if (used.has(id)) used.delete(id); else used.set(id, prompt); },
  };
  await ctx.loadPool();
  Object.assign(ctx.poolItems[0], { title: 'Display title', prompt: 'actual, tags' });
  await ctx.toggleSelection('pose', 'a', true);
  assert.equal(used.get('a'), 'actual, tags');
  assert.equal(h.ui.poolSelectionLabel.textContent, '已使用 1 项');
  assert.deepEqual(h.calls[0].body.selection_state, { mode: 'include', ids: [], excluded_ids: [] });
  assert.equal(ctx.poolSelectionStats.size, 0);
  await ctx.selectFilteredPool(); ctx.selectCurrentPage(true); ctx.useEntirePool(); ctx.clearPoolSelection();
  assert.deepEqual(plain(ctx.draft.pools.pose), { mode: 'all', ids: [], excluded_ids: ['a'] });
  assert.equal(h.saves(), 0);
  h.view.selectedOnly = true;
  await ctx.loadPool();
  assert.deepEqual(plain(ctx.poolItems.map(item => item.id)), ['a']);
  await ctx.toggleSelection('pose', 'a', false);
  assert.equal(ctx.poolItems.length, 0); assert.equal(used.size, 0);
});

test('artist favorites use canonical tags, descendant groups, search, pagination and editor selection', async () => {
  const h = setup(), { ctx, view } = h;
  ctx.activeSection = 'artist';
  ctx.SinglePoolUI = {
    current: section => section === 'artist', profile: () => 'moss_image', active: () => true,
    ids: () => ['artist-49'], has: id => id === 'artist-49',
  };
  ctx.favoritesData = {items: Array.from({ length: 52 }, (_, index) => ({
    name: 'artist-' + index, nickname: '展示名', groupIds: [index === 51 ? 'other' : 'child'],
  }))};
  ctx.favoriteDescendantIds = () => new Set(['parent', 'child']);
  const name = 'queryArtistFavorites', start = source.indexOf('function ' + name + '(');
  vm.runInContext(source.slice(start, source.indexOf('\n}', start) + 2), ctx);
  view.filters.collection = 'parent'; view.query = '展示'; ctx.poolPage = 2;
  await ctx.loadPool();
  assert.equal(ctx.poolQueryStats.total, 51); assert.equal(ctx.poolPage, 2);
  assert.deepEqual(plain(ctx.poolItems.map(item => item.prompt)), ['@artist-48', '@artist-49', '@artist-50']);
  view.query = '@artist-4'; view.selectedOnly = true;
  await ctx.loadPool();
  assert.equal(ctx.poolPage, 1); assert.deepEqual(plain(ctx.poolItems.map(item => item.prompt)), ['@artist-49']);
  assert.equal(h.calls.length, 0);
});

for (const size of [49, 101, 8000]) test(`filtered selection appends all ${size} matches in one IDs request`, async () => {
  const h = setup({ items: ['outside', ...Array.from({ length: size }, (_, i) => `match-${i}`)] });
  h.ctx.draft.pools.pose.ids = ['outside', 'match-0']; h.view.query = 'match-';
  await h.ctx.loadPool();
  assert.equal(h.ctx.poolItems.length, 48);
  await h.ctx.selectFilteredPool();
  assert.equal(h.ctx.draft.pools.pose.ids.length, size + 1);
  assert.equal(h.ctx.draft.pools.pose.ids[0], 'outside');
  assert.equal(h.calls.filter(call => call.url.endsWith('/ids')).length, 1);
  assert.equal(h.ctx.selectedCount('pose'), size + 1);
  assert.equal(h.saves(), 1);
});

test('all-mode re-includes filtered exclusions without changing unrelated exclusions', async () => {
  const h = setup({ items: ['a', 'b', 'c'] });
  h.ctx.draft.pools.pose = { mode: 'all', ids: [], excluded_ids: ['a', 'c', 'deleted'] };
  h.view.query = 'a'; await h.ctx.selectFilteredPool();
  assert.deepEqual(plain(h.ctx.draft.pools.pose), { mode: 'all', ids: [], excluded_ids: ['c', 'deleted'] });
  assert.equal(h.ctx.selectedCount('pose'), 2);
  assert.equal(h.ui.poolModeNote.hidden, false);
});

test('selection summary excludes stale IDs and is independent of filtering', async () => {
  const h = setup(); h.ctx.draft.pools.pose.ids = ['a', 'b', 'deleted']; h.view.query = 'a';
  await h.ctx.loadPool();
  assert.equal(h.ctx.poolItems.length, 1); assert.equal(h.ctx.selectedCount('pose'), 2);
  assert.equal(h.ui.poolMeta.textContent, '匹配 1 项 · 匹配中已选 1 项 · 全池已选 2 项');
  assert.equal(h.calls[0].body.selection, undefined);
  assert.deepEqual(h.calls[0].body.selection_state.ids, ['a', 'b', 'deleted']);
});

test('a repeated cross-page cancellation commits the selected intersection only once', async () => {
  const gate = deferred();
  const matching = Array.from({ length: 49 }, (_, i) => `match-${i}`);
  const h = setup({ items: ['outside-1', ...matching, 'outside-2'], request: url => url.endsWith('/ids') ? gate.promise : undefined });
  h.view.query = 'match-';
  h.ctx.draft.pools.pose = { mode: 'include', ids: ['outside-2', ...matching, 'missing', 'outside-1'], excluded_ids: ['match-1'] };
  await h.ctx.loadPool();
  const pending = h.ctx.selectFilteredPool(false);
  assert.equal(h.ui.deselectFilteredPool.disabled, true);
  await h.ctx.selectFilteredPool(false);
  const checked = matching.filter(id => id !== 'match-1');
  gate.resolve({ ids: checked, total: 48, pool_total: 51, matched_selected_total: 48, selected_total: 50 });
  await pending;
  assert.deepEqual(plain(h.ctx.draft.pools.pose), { mode: 'include', ids: ['outside-2', 'match-1', 'missing', 'outside-1'], excluded_ids: ['match-1'] });
  assert.equal(h.ui.poolSelectionFeedback.textContent, '已取消 48 项');
  assert.equal(h.ui.poolMeta.textContent, '匹配 49 项 · 匹配中已选 0 项 · 全池已选 2 项');
  await h.ctx.selectCurrentPage(false);
  await h.ctx.selectFilteredPool(false);
  assert.deepEqual(h.calls.map(call => call.url), ['/api/pools/pose/query', '/api/pools/pose/ids']);
  assert.equal(h.saves(), 1);
});

test('failed cancellation leaves the same page usable for a guarded retry', async () => {
  let fail = true;
  const h = setup({ request: url => { if (url.endsWith('/ids') && fail) throw new Error('offline'); } });
  h.ctx.draft.pools.pose.ids = ['a', 'b']; h.view.query = 'a';
  await h.ctx.loadPool();
  await h.ctx.selectFilteredPool(false);
  assert.match(h.ui.poolSelectionFeedback.textContent, /offline/);
  assert.equal(h.ui.deselectFilteredPool.disabled, false);
  assert.equal(h.saves(), 0);
  assert.deepEqual(plain(h.ctx.draft.pools.pose.ids), ['a', 'b']);
  fail = false;
  await h.ctx.selectFilteredPool(false);
  assert.deepEqual(plain(h.ctx.draft.pools.pose.ids), ['b']);
  assert.equal(h.saves(), 1);
});

test('editing a cast pool keeps both active card totals cached across many selections', async () => {
  const items = Array.from({ length: 48 }, (_, i) => `person-${i}`);
  const { ctx, calls } = setup({ items });
  ctx.activeSection = 'character';
  ctx.draft.krea_cast = {
    character_pool: { mode: 'all', ids: [], excluded_ids: [] },
    clothing_pool: { mode: 'include', ids: ['coat'], excluded_ids: [] },
  };
  ctx.kreaCastUsesCatalog = section => ['character', 'clothing'].includes(section);
  ctx.kreaCastPoolKey = (section, selection) => JSON.stringify([section, selection.mode, selection.ids, selection.excluded_ids]);
  const otherKey = ctx.kreaCastPoolKey('clothing', ctx.draft.krea_cast.clothing_pool);
  ctx.kreaCastView = { totals: new Map([[otherKey, { count: 1 }]]) };
  ctx.kreaCastCount = section => ctx.kreaCastView.totals.get(ctx.kreaCastPoolKey(section, ctx.draft.krea_cast[section + '_pool']))?.count;
  await ctx.loadPool();
  for (const id of items) await ctx.toggleSelection('character', id, false);
  for (const id of items.slice(0, 4)) await ctx.toggleSelection('character', id, true);
  assert.equal(ctx.kreaCastCount('clothing'), 1);
  assert.equal(ctx.kreaCastCount('character'), 4);
  assert.ok(ctx.kreaCastView.totals.size <= 50);
  assert.equal(calls.length, 1);
});

test('selected-only removal clamps the last page and clear removes every displayed card', async () => {
  const h = setup({ items: Array.from({ length: 49 }, (_, i) => `id-${i}`) });
  h.ctx.draft.pools.pose.ids = Array.from({ length: 49 }, (_, i) => `id-${i}`);
  h.view.selectedOnly = true; h.ctx.poolPage = 2;
  await h.ctx.loadPool(); assert.equal(h.ctx.poolItems.length, 1);
  await h.ctx.toggleSelection('pose', 'id-48', false);
  assert.equal(h.ctx.poolPage, 1); assert.equal(h.ctx.poolPages, 1); assert.equal(h.ctx.poolItems.length, 48);
  await h.ctx.clearPoolSelection();
  assert.equal(h.ctx.poolItems.length, 0); assert.equal(h.ctx.selectedCount('pose'), 0);
  assert.equal(h.ui.selectFilteredPool.disabled, true);
});

test('page selection respects the loaded context and does not silently select other pages', async () => {
  const h = setup({ items: Array.from({ length: 60 }, (_, i) => `id-${i}`) });
  await h.ctx.loadPool(); await h.ctx.selectCurrentPage(true);
  assert.equal(h.ctx.draft.pools.pose.ids.length, 48);
  h.view.query = 'id-59'; await h.ctx.selectCurrentPage(true);
  assert.equal(h.ctx.draft.pools.pose.ids.length, 48);
});

test('stale single cards cannot select into a new filter or section', async () => {
  const h = setup(); await h.ctx.loadPool();
  h.view.query = 'b'; h.ctx.updatePoolSelectionControls();
  assert.equal(h.ui.poolGrid.inert, true);
  await h.ctx.toggleSelection('pose', 'a', true);
  assert.deepEqual(plain(h.ctx.draft.pools.pose.ids), []);
  await h.ctx.loadPool(); assert.equal(h.ui.poolGrid.inert, false);
  h.ctx.draft.pools.character = { mode: 'include', ids: [], excluded_ids: [] };
  h.ctx.activeSection = 'character';
  await h.ctx.toggleSelection('character', 'b', true);
  assert.deepEqual(plain(h.ctx.draft.pools.character.ids), []);
});

test('whole library and clearing remain explicit modes', async () => {
  const h = setup(); h.view.query = 'a'; await h.ctx.useEntirePool();
  assert.equal(h.ctx.selectedCount('pose'), 3); assert.equal(h.ctx.draft.pools.pose.mode, 'all');
  assert.match(h.ui.poolModeNote.textContent, /新增词条/);
  await h.ctx.clearPoolSelection();
  assert.equal(h.ctx.draft.pools.pose.mode, 'include'); assert.equal(h.ui.poolModeNote.hidden, true);
});

test('empty results and failures do not change or persist selections', async () => {
  const h = setup(); h.ctx.draft.pools.pose.ids = ['b']; h.view.query = 'missing';
  await h.ctx.selectFilteredPool(); assert.deepEqual(plain(h.ctx.draft.pools.pose.ids), ['b']); assert.equal(h.saves(), 0);
  const failed = setup({ request: url => { if (url.endsWith('/ids')) throw new Error('offline'); } });
  failed.ctx.draft.pools.pose.ids = ['b']; await failed.ctx.selectFilteredPool();
  assert.deepEqual(plain(failed.ctx.draft.pools.pose.ids), ['b']); assert.equal(failed.saves(), 0);
  assert.match(failed.messages[0], /offline/); assert.equal(failed.ui.selectFilteredPool.disabled, false);
});

for (const change of ['clear', 'filter', 'profile', 'section', 'history', 'selection']) test(`late batch selection cannot overwrite a ${change} change`, async () => {
  const gate = deferred();
  const h = setup({ request: url => url.endsWith('/ids') ? gate.promise : undefined });
  h.ctx.draft.pools.pose.ids = ['b']; const pending = h.ctx.selectFilteredPool();
  await h.ctx.selectFilteredPool(); assert.equal(h.calls.filter(call => call.url.endsWith('/ids')).length, 1);
  if (change === 'clear') await h.ctx.clearPoolSelection();
  if (change === 'filter') h.view.query = 'c';
  if (change === 'profile') h.ctx.profile = 'krea2';
  if (change === 'section') { h.ctx.draft.pools.character = { mode: 'include', ids: [], excluded_ids: [] }; h.ctx.activeSection = 'character'; }
  if (change === 'history') h.ctx.invalidatePoolContext();
  if (change === 'selection') h.ctx.draft.pools.pose.ids = ['c'];
  const before = plain(h.ctx.draft); gate.resolve({ ids: ['a'], total: 1 }); await pending;
  assert.deepEqual(plain(h.ctx.draft), before);
});

test('late selected-only reads cannot repopulate a cleared list', async () => {
  const gate = deferred(); let reads = 0;
  const h = setup({ request: url => url.endsWith('/query') && ++reads === 1 ? gate.promise : undefined });
  h.ctx.draft.pools.pose.ids = ['a']; h.view.selectedOnly = true;
  const old = h.ctx.loadPool(); await h.ctx.clearPoolSelection();
  gate.resolve({ items: [{ id: 'a' }], total: 1, page: 1, pages: 1, selected_total: 1 }); await old;
  assert.equal(h.ctx.poolItems.length, 0); assert.equal(h.ctx.selectedCount('pose'), 0);
});

test('a late background resource refresh cannot cancel a newer selection operation', async () => {
  const h = setup(), groups = deferred(); let loads = 0;
  Object.assign(h.ctx, { loadResources() {}, loadLoraInventory() {}, loadStylePresets() {}, loadCustomGroups: () => groups.promise, loadPool: () => loads++ });
  const start = source.indexOf('function refreshProfileData(');
  vm.runInContext(source.slice(start, source.indexOf('\n}', start) + 2), h.ctx);
  const pending = h.ctx.refreshProfileData();
  h.ctx.invalidatePoolContext();
  groups.resolve(); await pending;
  assert.equal(loads, 0);
});

test('restored draft totals validate every pool without opening its drawer and reject replaced drafts', async () => {
  const h = setup(); h.ctx.SECTIONS = ['pose']; h.ctx.poolTotalsRequest = 0;
  h.ui.poolDrawer.classList = { contains: () => false };
  const start = source.indexOf('async function refreshPoolSelectionTotals(');
  vm.runInContext(source.slice(start, source.indexOf('\n}', start) + 2), h.ctx);
  h.ctx.draft.pools.pose.ids = ['a', 'deleted'];
  await h.ctx.refreshPoolSelectionTotals();
  assert.equal(h.ctx.selectedCount('pose'), 1);
  const gate = deferred(); h.ctx.request = () => gate.promise;
  const old = h.ctx.refreshPoolSelectionTotals(); await Promise.resolve();
  h.ctx.draft.pools = { pose: { mode: 'include', ids: ['b'], excluded_ids: [] } };
  gate.resolve({ selected_total: 99, pool_total: 999 }); await old;
  assert.equal(h.ctx.selectedCount('pose'), 1);
  assert.equal(h.ctx.config.catalog.counts.pose, 3);
});

test('closing a pool restores focus to the rebuilt manage button before hiding the drawer', () => {
  const h = setup(); let focused = false;
  h.ctx.drawerTrigger = {}; h.ctx.document = { contains: () => false };
  h.ctx.setPoolSidebarOpen = () => {}; h.ctx.hideDrawerBackdrop = () => {};
  h.ui.dimensionList.querySelector = () => ({ focus: () => { focused = true; } });
  h.ui.poolDrawer.classList = { remove() {} };
  h.ui.poolDrawer.setAttribute = name => { if (name === 'aria-hidden') assert.equal(focused, true); };
  const start = source.indexOf('function closePool(');
  vm.runInContext(source.slice(start, source.indexOf('\n}', start) + 2), h.ctx);
  h.ctx.closePool();
  assert.equal(focused, true); assert.equal(h.ctx.drawerTrigger, null);
});

for (const profile of ['anima', 'krea2']) test(`${profile} shared catalog picker honors exclusions and explicitly reselects included IDs`, async () => {
  const { ctx } = setup({ items: ['a', 'b', 'c', 'd'] });
  const selection = { mode: 'include', ids: ['a', 'b', 'c'], excluded_ids: ['b', 'c', 'd', 'other'] };
  ctx.activeSection = 'character';
  if (profile === 'krea2') {
    ctx.draft.krea_cast = { character_pool: selection };
    ctx.kreaCastUsesCatalog = section => section === 'character';
    ctx.kreaCastCount = () => 1;
  } else {
    ctx.draft.pools.character = selection;
    assert.equal(ctx.selectedCount('character'), 1);
  }
  ctx.poolSelectionChanged = () => {};
  ctx.poolResultContext = ctx.poolSelectionContext();
  assert.equal(ctx.selectionHas('character', 'b'), false);
  ctx.toggleSelection('character', 'b', true);
  assert.equal(ctx.selectionHas('character', 'b'), true);
  assert.deepEqual(plain(selection.excluded_ids), ['c', 'd', 'other']);
  ctx.poolItems = [{ id: 'c' }];
  ctx.poolResultContext = ctx.poolSelectionContext();
  ctx.selectCurrentPage(true);
  assert.equal(ctx.selectionHas('character', 'c'), true);
  await ctx.selectFilteredPool();
  assert.deepEqual(plain(selection.ids), ['a', 'b', 'c', 'd']);
  assert.deepEqual(plain(selection.excluded_ids), ['other']);
});

for (const outcome of ['already selected', 'no matches', 'IDs request fails']) {
  test(`selecting during search debounce loads the new results when ${outcome}`, async () => {
    const h = setup({ request: url => {
      if (outcome === 'IDs request fails' && url.endsWith('/ids')) throw new Error('offline');
    } });
    h.ctx.draft.pools.pose.ids = ['a'];
    await h.ctx.loadPool();
    h.view.query = outcome === 'no matches' ? 'absent' : 'a';
    h.ctx.invalidatePoolContext();
    h.ctx.updatePoolSelectionControls();
    await h.ctx.selectFilteredPool();
    await new Promise(resolve => setImmediate(resolve));

    assert.deepEqual(plain(h.ctx.poolItems.map(item => item.id)), outcome === 'no matches' ? [] : ['a']);
    assert.equal(h.ui.poolGrid.inert, false);
    assert.deepEqual(plain(h.ctx.draft.pools.pose.ids), ['a']);
    assert.equal(h.saves(), 0);
  });
}

test('closing before the selected-only refresh completes leaves the overview at the committed count', async () => {
  const gate = deferred();
  let delayList = false;
  const h = setup({ request: url => delayList && url.endsWith('/query') ? gate.promise : undefined });
  h.ctx.updatePoolOverview = () => { h.ui.poolOverview.textContent = `${h.ctx.selectedCount('pose')} 项已选`; };
  h.ctx.drawerTrigger = null;
  h.ctx.document = { contains: () => false };
  h.ctx.setPoolSidebarOpen = () => {};
  h.ctx.hideDrawerBackdrop = () => {};
  h.ui.dimensionList.querySelector = () => ({ focus() {} });
  h.ui.poolDrawer.classList = { remove() {} };
  h.ui.poolDrawer.setAttribute = () => {};
  const start = source.indexOf('function closePool(');
  vm.runInContext(source.slice(start, source.indexOf('\n}', start) + 2), h.ctx);

  h.view.selectedOnly = true;
  h.ctx.draft.pools.pose.ids = ['a', 'b'];
  await h.ctx.loadPool();
  assert.equal(h.ui.poolOverview.textContent, '2 项已选');
  delayList = true;
  const pending = h.ctx.selectCurrentPage(false);
  h.ctx.closePool();
  gate.resolve({ items: [], total: 0, matched_selected_total: 0, selected_total: 0, page: 1, pages: 1 });
  await pending;
  assert.equal(h.ui.poolOverview.textContent, '0 项已选');
});

test('removing matches in dynamic mode reconciles entries added after the page was loaded', async () => {
  const items = ['match-first', 'outside'];
  const h = setup({ items });
  h.ctx.draft.pools.pose.mode = 'all';
  h.view.query = 'match';
  await h.ctx.loadPool();
  items.push('match-second');
  await h.ctx.selectFilteredPool(false);
  await new Promise(resolve => setImmediate(resolve));

  assert.deepEqual(plain(h.ctx.draft.pools.pose), { mode: 'all', ids: [], excluded_ids: ['match-first', 'match-second'] });
  assert.equal(h.ui.poolMeta.textContent, '匹配 2 项 · 匹配中已选 0 项 · 全池已选 1 项');
  assert.equal(h.ui.deselectFilteredPool.disabled, true);
  assert.equal(h.ui.poolSelectionFeedback.textContent, '已取消 2 项');
  items.push('match-future');
  await h.ctx.loadPool();
  assert.equal(h.ctx.selectionHas('pose', 'match-future'), true);
  assert.equal(h.ui.poolMeta.textContent, '匹配 3 项 · 匹配中已选 1 项 · 全池已选 2 项');
  assert.equal(h.saves(), 1);
});
