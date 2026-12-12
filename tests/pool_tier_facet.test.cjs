/* The packaged pose rating column: view state, query payload and facet wiring. */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');

function element(tag) {
  const children = [];
  const node = {
    tag, className: '', innerHTML: '', children, listeners: {},
    querySelector(selector) {
      if (selector === 'div') return node.child ||= element('div');
      return null;
    },
    append(...items) { children.push(...items); },
    addEventListener(name, callback) { node.listeners[name] = callback; },
  };
  return node;
}

function setup() {
  const view = { query: '', sort: '', language: 'zh', selectedOnly: false,
    filters: { gender: '', hair: '', eye: '', series: '', tier: '', categories: [], traits: [], collection: '', customGroup: '' } };
  const calls = { loads: 0, persists: 0 };
  const ctx = vm.createContext({
    activeSection: 'pose', poolPage: 1, currentView: () => view, poolBrowserProfile: () => 'anima',
    characterPickerSession: () => null, poolBrowserSelection: () => ({ mode: 'include', ids: [], excluded_ids: [] }),
    clone: value => JSON.parse(JSON.stringify(value)),
    escapeHtml: value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;'),
    document: { createElement: tag => element(tag) },
    persistPoolView: () => calls.persists++, loadPool: () => calls.loads++,
  });
  for (const name of ['defaultView', 'poolQueryBody', 'sidebarSection']) {
    const start = source.search(new RegExp(`^(?:async )?function ${name}\\(`, 'm'));
    assert.ok(start >= 0, name);
    vm.runInContext(source.slice(start, source.indexOf('\n}', start) + 2), ctx);
  }
  return { ctx, view, calls };
}

const tiers = [
  { value: '1级 全年齢', label: '1级 全年齢', label_zh: '1级 全年齢', count: 131 },
  { value: '2级 R-15', label: '2级 R-15', label_zh: '2级 R-15', count: 124 },
  { value: '3级 R-18(軟派)', label: '3级 R-18(軟派)', label_zh: '3级 R-18(軟派)', count: 123 },
  { value: '4级 R-18', label: '4级 R-18', label_zh: '4级 R-18', count: 130 },
  { value: '5级 R-18(硬派)', label: '5级 R-18(硬派)', label_zh: '5级 R-18(硬派)', count: 126 },
];

test('default pose view starts without a tier filter and query payload carries it', () => {
  const { ctx, view } = setup();
  assert.equal(ctx.defaultView().filters.tier, '');
  assert.equal(ctx.poolQueryBody().tier, '');
  view.filters.tier = '1级 全年齢';
  assert.equal(ctx.poolQueryBody().tier, '1级 全年齢');
});

test('rating column renders only the five packaged levels and toggles a single filter', () => {
  const { ctx, view, calls } = setup();
  const section = ctx.sidebarSection('姿势分级', tiers, 'tier', '1级 全年齢');
  assert.ok(section);
  assert.equal(section.innerHTML.includes('姿势分级'), true);
  const buttons = section.querySelector('div').children;
  assert.equal(buttons.length, 5);
  assert.match(buttons[0].innerHTML, /1级 全年齢/);
  assert.match(buttons[0].innerHTML, /131/);
  assert.equal(buttons[0].className, 'active');
  assert.equal(buttons[4].className, '');
  buttons[1].listeners.click();
  assert.equal(view.filters.tier, '2级 R-15');
  assert.equal(calls.loads, 1);
  assert.equal(calls.persists, 1);
  buttons[1].listeners.click();
  assert.equal(view.filters.tier, '');
  assert.equal(calls.loads, 2);
});

test('rating column is omitted when the pool has no packaged levels', () => {
  const { ctx } = setup();
  assert.equal(ctx.sidebarSection('姿势分级', [], 'tier', ''), null);
  assert.equal(ctx.sidebarSection('姿势分级', undefined, 'tier', ''), null);
});
