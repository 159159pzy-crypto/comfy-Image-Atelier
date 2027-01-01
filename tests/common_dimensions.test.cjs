const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { createCommonDimensionsController, dimensionLabel } = require('../static/common-dimensions.js');

class Input extends EventTarget {
  constructor(value) {
    super();
    this.value = String(value);
    this.events = [];
    this.ownerDocument = { defaultView: { Event } };
  }

  dispatchEvent(event) {
    this.events.push({ type: event.type, bubbles: event.bubbles });
    return super.dispatchEvent(event);
  }
}

const entry = (id, name, width, height) => ({ id, name, width, height });

test('legacy built-ins use ratio labels and apply the exact values through form events', async () => {
  const width = new Input(832), height = new Input(1216), requests = [];
  const builtins = [
    entry('builtin:1x1', '正方形', 1024, 1024),
    entry('builtin:portrait', '竖幅', 832, 1216),
    entry('builtin:landscape', '横幅', 1216, 832),
    entry('builtin:tall', '高竖幅', 768, 1344),
    entry('builtin:wide', '宽横幅', 1344, 768),
    entry('builtin:portrait-medium', '中竖幅', 896, 1152),
    entry('builtin:landscape-medium', '中横幅', 1152, 896),
  ];
  const controller = createCommonDimensionsController({
    request: async (...args) => { requests.push(args); return { builtins, custom: [] }; },
    widthInput: width, heightInput: height,
    currentProfile: () => 'anima',
  });

  await controller.load();
  assert.deepEqual(controller.snapshot().builtins, builtins);
  assert.deepEqual(builtins.map(dimensionLabel), ['1:1', '13:19', '19:13', '4:7', '7:4', '7:9', '9:7']);
  assert.equal(dimensionLabel(entry('custom:one', '1:1', 832, 1216)), '1:1');
  assert.equal(controller.apply('builtin:1x1'), true);
  assert.deepEqual([width.value, height.value], ['1024', '1024']);
  assert.deepEqual(width.events, [{ type: 'input', bubbles: true }, { type: 'change', bubbles: true }]);
  assert.deepEqual(height.events, [{ type: 'input', bubbles: true }, { type: 'change', bubbles: true }]);
  assert.deepEqual(requests, [['/api/common-dimensions']]);
});

test('built-ins keep nominal labels and only round unsupported pixels for the active model', async () => {
  const width = new Input(1024), height = new Input(1024);
  const builtins = [entry('builtin:16x9', '16:9', 1152, 648), entry('builtin:21x9', '21:9', 1264, 544),
    entry('builtin:9x16', '9:16', 648, 1152)];
  let profile = 'anima';
  const controller = createCommonDimensionsController({
    request: async () => ({builtins, custom: []}), widthInput: width, heightInput: height,
    currentProfile: () => profile,
  });
  await controller.load();
  for (const model of ['anima', 'moss_image', 'krea2']) {
    profile = model;
    const items = controller.snapshot().builtins;
    assert.deepEqual(items.map(dimensionLabel), ['16:9', '21:9', '9:16']);
    const short = model === 'moss_image' ? 656 : 648;
    assert.deepEqual(items.map(item => [item.width, item.height]), [[1152, short], [1264, 544], [short, 1152]]);
    for (const item of items) {
      assert.equal(controller.apply(item.id), true);
      assert.deepEqual([Number(width.value), Number(height.value)], [item.width, item.height]);
    }
  }
});

test('a delayed read cannot replace a newer list or a successful write', async () => {
  const reads = [];
  const item = entry('custom:one', '测试', 832, 1216);
  const controller = createCommonDimensionsController({
    request: async (path, options) => options ? {item} : new Promise(resolve => reads.push(resolve)),
    widthInput: new Input(832), heightInput: new Input(1216),
  });
  const old = controller.load(), latest = controller.load();
  reads[1]({builtins: [], custom: [item]});
  await latest;
  reads[0]({builtins: [], custom: []});
  await old;
  assert.deepEqual(controller.snapshot().custom, [item]);
  const stale = controller.load();
  await controller.add(item.name);
  reads[2]({builtins: [], custom: []});
  await stale;
  assert.deepEqual(controller.snapshot().custom, [item]);
});

test('reopening during a write waits for it and quick duplicate submissions send one request', async () => {
  const calls = [];
  let finish;
  const item = entry('custom:one', '测试', 832, 1216);
  const controller = createCommonDimensionsController({
    request: (path, options) => {
      calls.push(options?.method || 'GET');
      return options ? new Promise(resolve => { finish = resolve; }) : {builtins: [], custom: [item]};
    },
    widthInput: new Input(832), heightInput: new Input(1216),
  });
  const pending = controller.add(item.name);
  await assert.rejects(controller.add(item.name), /正在保存/);
  const reopened = controller.load();
  assert.deepEqual(calls, ['POST']);
  finish({item});
  await pending;
  assert.deepEqual((await reopened).custom, [item]);
  assert.deepEqual(calls, ['POST', 'GET']);
});

test('editing dimensions cannot submit the generation form and disclosure icons reset with the closing animation', () => {
  const html = readFileSync(require.resolve('../static/index.html'), 'utf8');
  const form = html.match(/<form id="settingsForm"[^>]*>[\s\S]*?<\/form>/)[0];
  assert.match(form, /id="commonDimensionsToggle"/);
  assert.doesNotMatch(form, /id="commonDimensionsName"/);
  const css = readFileSync(require.resolve('../static/styles.css'), 'utf8');
  assert.match(form, /采样参数<\/span><i class="sampler-chevron"/);
  assert.match(css, /\.advanced-section\[open\] > summary \.sampler-chevron\s*\{\s*transform:\s*rotate\(90deg\)/);
  assert.match(css, /\.advanced-section\[data-motion-target-open="false"\] > summary i\s*\{\s*transform:\s*rotate\(0\)/);
});

test('blocks a MOSS-incompatible custom size and leaves the current draft unchanged', async () => {
  const width = new Input(832), height = new Input(1216), warnings = [];
  const custom = entry('custom:one', '8 对齐', 808, 1024);
  const controller = createCommonDimensionsController({
    request: async () => ({ builtins: [], custom: [custom] }),
    widthInput: width, heightInput: height,
    currentProfile: () => 'moss_image',
    warnInvalid: (item, action) => warnings.push([item, action]),
  });
  await controller.load();

  assert.equal(controller.apply(custom.id), false);
  assert.deepEqual([width.value, height.value], ['832', '1216']);
  assert.equal(controller.apply(custom.id), false);
  assert.deepEqual([width.value, height.value], ['832', '1216']);
  assert.equal(width.events.length, 0);
  assert.deepEqual(warnings.map(([, action]) => action), ['apply', 'apply']);
});

test('adds, renames, and deletes custom dimensions using the common-dimensions routes', async () => {
  const width = new Input(896), height = new Input(1152), requests = [];
  const saved = entry('custom:1', '草稿尺寸', 896, 1152);
  const renamed = { ...saved, name: '封面竖幅' };
  const controller = createCommonDimensionsController({
    request: async (path, options) => {
      requests.push([path, options]);
      if (options?.method === 'POST') return { item: saved };
      if (options?.method === 'PUT') return { item: renamed };
      if (options?.method === 'DELETE') return { deleted: true };
      return { builtins: [], custom: [] };
    },
    widthInput: width, heightInput: height,
    currentProfile: () => 'anima',
  });
  await controller.load();

  assert.deepEqual(await controller.add('草稿尺寸'), saved);
  assert.deepEqual(await controller.rename(saved.id, '封面竖幅'), renamed);
  assert.equal(await controller.remove(saved.id), true);
  assert.deepEqual(requests.map(([path, options]) => [path, options?.method || 'GET']), [
    ['/api/common-dimensions', 'GET'],
    ['/api/common-dimensions', 'POST'],
    ['/api/common-dimensions/custom%3A1', 'PUT'],
    ['/api/common-dimensions/custom%3A1', 'DELETE'],
  ]);
  assert.deepEqual(JSON.parse(requests[1][1].body), { name: '草稿尺寸', width: 896, height: 1152 });
  assert.deepEqual(JSON.parse(requests[2][1].body), { name: '封面竖幅' });
  assert.deepEqual(controller.snapshot().custom, []);
});
