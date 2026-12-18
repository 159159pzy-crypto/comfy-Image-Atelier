const assert = require('node:assert/strict');
const test = require('node:test');
const startup = import('../static/modules/startup.mjs');
const config = require('./helpers/model-profile-config.cjs');

test('independent startup never retries writes or waits for an unrelated response', async () => {
  const { startWorkbench } = await startup;
  const actions = [], failures = [];
  let finish;
  const pending = startWorkbench({
    history() { actions.push("history"); return new Promise(resolve => { finish = resolve; }); },
    drafts() { actions.push("drafts"); throw new Error("broken JSON"); },
    tasks() { actions.push("tasks"); },
    async environment() { actions.push("environment"); throw new Error("offline"); },
  }, (part, error) => failures.push([part, error.message]));
  assert.deepEqual(actions.sort(), ["drafts", "environment", "history", "tasks"]);
  finish();
  await pending;
  assert.deepEqual(failures.sort(), [["drafts", "broken JSON"], ["environment", "offline"]]);
  assert.equal(actions.length, 4);
});

test('a failed write cannot advance the local revision and stale pages cannot clear it', async () => {
  const { openDraftSource } = await startup;
  let revision = null, full = true;
  const writes = [];
  const draft = openDraftSource({
    read: () => revision,
    write(value) {
      if (full) throw new Error('no space');
      writes.push(value);
      revision = value;
    },
    remove() { revision = null; },
  });
  assert.equal(draft.saved, null);
  assert.equal(draft.issue, "");
  assert.throws(() => draft.save('draft 1'), /no space/);
  full = false;
  draft.save('draft 1');
  draft.save('draft 2');
  revision = 'from a second tab';
  assert.throws(() => draft.save('late write'), /其他窗口/);
  assert.throws(() => draft.clear(), /其他窗口/);
  assert.deepEqual(writes, ['draft 1', 'draft 2']);
  assert.equal(revision, 'from a second tab');
});

test('invalid or newer envelopes are distinct from a missing draft and cannot be auto-saved', async () => {
  const { openDraftSource } = await startup;
  for (const raw of ['{bad', '', 'null', '{"version":2,"drafts":{}}']) {
    let revision = raw;
    const source = openDraftSource({
      read: () => revision,
      write: value => { revision = value; },
      remove: () => { revision = null; },
    });
    assert.equal(source.saved, null);
    assert.ok(source.issue);
    assert.throws(() => source.save(''));
    assert.equal(revision, raw);
    source.clear();
    assert.equal(revision, null);
  }
});

test('draft validation isolates bad slots, including editor-only data, and leaves the input unchanged', async () => {
  const { restoreDrafts } = await startup;
  const raw = {
    random: {
      unknown: { settings: {} },
      anima: { settings: { count: 0 } },
      krea2: { settings: { model_profile: 'anima' } },
      moss_image: { settings: null },
    },
    single: {
      anima: { seed: '0', settings: { count: 1, single: { positive_prompt: "saved" } } },
      krea2: { settings: {}, profileDrafts: { krea2: { pools: { pose: { ids: 42 } } } } },
    },
  };
  const original = structuredClone(raw);
  const requests = [];
  const { drafts, issues } = await restoreDrafts(raw, {
    profileId(name) {
      if (name === 'unknown') throw new Error('unrecognized');
      return name;
    },
    migrate: structuredClone,
    async normalize(settings) {
      requests.push(settings);
      if (settings.count === 0) throw new Error('invalid count');
      return { ...settings, pipeline_version: 5 };
    },
  });
  assert.deepEqual(raw, original);
  assert.deepEqual(drafts.random, {});
  assert.equal(drafts.single.anima.seed, '0');
  assert.equal(drafts.single.anima.settings.pipeline_version, 5);
  assert.equal(drafts.single.anima.settings.single.positive_prompt, 'saved');
  drafts.single.anima.settings.single.positive_prompt = "edited";
  assert.equal(raw.single.anima.settings.single.positive_prompt, "saved");
  assert.equal(issues.length, 5);
  assert.equal(requests.length, 3);
});

test('explicit editor identities must agree with the slot, including legacy source settings', async () => {
  const { createProfileDirectory, restoreDrafts } = await startup;
  const { resolve } = createProfileDirectory(config());
  for (const marker of ["future", null, "", false, "krea-2", "__proto__"]) {
    for (const foreign of [{model_profile: marker}, {sourceSettings: { model_profile: marker }}]) {
      const raw = {random: {anima: { settings: {extra_prompt: "valid"}, profileDrafts: {
        anima: {...foreign, fixed: {pose: "foreign"}},
        "Krea 2": {sourceSettings: {model_profile: "krea-2"}, fixed: {pose: "valid"}},
      }}}, single: {}};
      const before = structuredClone(raw);
      const result = await restoreDrafts(raw, { profileId: resolve, migrate: structuredClone, normalize: async value => value });
      assert.deepEqual(raw, before);
      assert.equal(result.issues.length, 1);
      assert.match(result.issues[0], /anima/);
      assert.equal(result.drafts.random.anima.settings.extra_prompt, "valid");
      assert.equal(result.drafts.random.anima.profileDrafts.anima, undefined);
      assert.equal(result.drafts.random.anima.profileDrafts.krea2.fixed.pose, "valid");
    }
  }
});

test('draft aliases cannot pick the first or last of two conflicting slots', async () => {
  const { createProfileDirectory, restoreDrafts } = await startup;
  const { resolve } = createProfileDirectory(config());
  for (const aliases of [["krea2", "Krea 2"], ["krea-2", "Krea 2", "krea2"]]) {
    const raw = {random: {}, single: {anima: {settings: {}, profileDrafts: {moss: {fixed: {pose: "saved"}}}}}};
    for (const key of aliases) {
      raw.random[key] = {settings: {extra_prompt: key}};
      raw.single.anima.profileDrafts[key] = {extra_prompt: key};
    }
    const checked = [];
    const { drafts, issues } = await restoreDrafts(raw, {
      profileId: resolve, migrate: structuredClone, normalize: async value => { checked.push(value); return value; },
    });
    assert.equal(drafts.random.krea2, undefined);
    assert.equal(drafts.single.anima.profileDrafts.krea2, undefined);
    assert.equal(drafts.single.anima.profileDrafts.moss_image.fixed.pose, "saved");
    assert.deepEqual(checked.map(value => value.model_profile), ["anima"]);
    assert.ok(issues.length >= 2 && issues.every(issue => /重复/.test(issue)));
  }
});
