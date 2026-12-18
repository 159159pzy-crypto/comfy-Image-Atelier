const { test } = require("node:test");
const assert = require("node:assert/strict");
const sample = require("./fixtures/model-profile-v1.json");
const config = require("./helpers/model-profile-config.cjs");

test("both editors use the exported aliases and modes without guessing from substrings", async () => {
  const { createProfileDirectory } = await import("../static/modules/model-profiles.mjs");
  const source = config();
  const profiles = createProfileDirectory(source);
  assert.equal(profiles.resolve(), sample.default);
  for (const [raw, expected] of Object.entries(sample.valid)) assert.equal(profiles.resolve(raw), expected);
  for (const raw of sample.invalid) assert.throws(() => profiles.resolve(raw), { code: "unknown_model_profile" });
  for (const [id, { random, single }] of Object.entries(sample.modes)) {
    assert.deepEqual(profiles.modes(id, "random"), random);
    assert.deepEqual(profiles.modes(id, "single"), single);
    for (const mode of random) assert.equal(profiles.randomMode(id, mode), mode);
  }
  assert.equal(profiles.randomMode("Krea 2", "anima_tags"), "krea_cards");
  assert.throws(() => profiles.randomMode("moss", "unexpected"));
  source.model_profiles.anima.capabilities.random.push("mode-added-late");
  assert.deepEqual(profiles.modes("anima", "random"), ["anima_tags"]);
});

test("a history alias can be read without rewriting it or ignoring contradictory evidence", async () => {
  const { createProfileDirectory } = await import("../static/modules/model-profiles.mjs");
  const profiles = createProfileDirectory(config());
  const record = {settings: {model_profile: "Krea 2", cfg: 0}, bound_resources: {model_profile: "krea-2"}};
  assert.deepEqual(profiles.historySettings(record), {model_profile: "krea2", cfg: 0});
  assert.equal(record.settings.model_profile, "Krea 2");
  assert.deepEqual(profiles.historySettings({settings: {}}), {});
  for (const value of ["anima", "future", "", null])
    assert.throws(() => profiles.historySettings({...record, bound_resources: {model_profile: value}}));
});

test("future contracts, duplicate aliases and incomplete workbenches are rejected", async () => {
  const { createProfileDirectory } = await import("../static/modules/model-profiles.mjs");
  for (const change of [
    data => { data.model_profile_version++; },
    data => { data.default_model_profile = "future"; },
    data => { data.model_profiles.krea2.capabilities.aliases.push("moss"); },
    data => { data.model_profiles.anima.capabilities.single = []; },
    data => { data.model_profiles.anima.capabilities.single = ["img2img", "img2img"]; },
    data => { data.model_profiles.krea2.capabilities.random = [null]; },
    data => { data.model_profiles.anima.id = "krea2"; },
  ]) {
    const data = config();
    change(data);
    assert.throws(() => createProfileDirectory(data));
  }
});
