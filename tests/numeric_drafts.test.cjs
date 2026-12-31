const {test} = require('node:test');
const assert = require('node:assert/strict');

async function editor() {
  const {createNumericDrafts} = await import('../static/modules/numeric-drafts.mjs');
  const integer = (min,max) => ({min,max,integer:true});
  const fields = {
    'dual.switch_step':integer(0,149), 'dual.scale':{min:1,max:8},
    'upscalers.seedvr2.encode.overlap':integer(0,4096),
    'upscalers.seedvr2.encode.tile_size':integer(64,16384),
    'upscalers.pixel_hires.percent':integer(1,100),
    steps:integer(1,150), cfg:{min:.1,max:30}, count:integer(1,1000), seed:integer(0,2**50),
    width:integer(64,4096), male_count:integer(0,5), female_count:integer(0,5),
    random_pose_count:integer(1,5), 'krea_cast.people_count':integer(1,Number.MAX_SAFE_INTEGER),
    'loras.*.strength':{min:-100,max:100},
  };
  const defaults = {anima:{steps:30,count:4,width:832,'upscalers.seedvr2.encode.overlap':64},
    'anima:legacy':{steps:20,'dual.switch_step':15}, moss_image:{width:1024}};
  return createNumericDrafts({fields,defaults,alignment:{anima:8,moss_image:16}});
}

test('combinations use the current sibling, regardless of rule order, and recover together', async () => {
  const {prepare} = await editor();
  const settings = {pipeline_version:5, steps:8, base_mode:'dual_sampler', dual:{switch_step:8, scale:3, upscale_method:'sesqui'},
    female_count:4, male_count:2, upscalers:{seedvr2:{encode:{tile_size:129, overlap:64}}}};
  const entry = {settings};
  const {edits} = prepare(entry, 'anima');
  assert.deepEqual(edits, {'dual.switch_step':'8','dual.scale':'3',male_count:'2','upscalers.seedvr2.encode.overlap':'64'});
  assert.ok(settings.dual.switch_step < 8);
  assert.ok(settings.dual.scale <= 2);
  assert.ok(settings.male_count + settings.female_count <= 5);
  assert.ok(settings.upscalers.seedvr2.encode.overlap < 64);
  settings.steps = 10;
  settings.dual.upscale_method = 'bicubic';
  settings.female_count = 3;
  settings.upscalers.seedvr2.encode.tile_size = 130;
  assert.deepEqual(prepare(entry,'anima').issues,{});
  assert.equal(settings.dual.switch_step,8);
  assert.equal(settings.dual.scale,3);
  assert.equal(settings.male_count,2);
  assert.equal(settings.upscalers.seedvr2.encode.overlap,64);
  assert.ok(!('numericEdits' in entry));
});

test('last valid value, profile defaults, legacy defaults, blanks and true zero remain distinct', async () => {
  const {prepare} = await editor();
  const value = {settings:{pipeline_version:5, width:840, steps:0, cfg:2.3456789, female_count:0, loras:[{strength:1.33333}]},seed:'0'};
  const {edits} = prepare(value,'moss_image',{steps:'', 'loras.0.strength':''},{steps:46, 'loras.0.strength':0});
  assert.deepEqual(edits,{width:'840',steps:'','loras.0.strength':''});
  assert.equal(value.settings.width,1024);
  assert.equal(value.settings.steps,46);
  assert.equal(value.settings.cfg,2.3456789);
  assert.equal(value.settings.loras[0].strength,1.33333);
  assert.equal(prepare({settings:{steps:0}},'anima').good.steps,20);
  assert.equal(prepare({settings:{pipeline_version:5,steps:0}},'anima').good.steps,30);
  assert.throws(() => prepare({settings:{}, numericEdits:{bad:'1'}},'anima'),/格式无效/);
  assert.throws(() => prepare({settings:{}, seed:'not a number'},'anima'),/种子/);
});

test('shared numeric edits stay with their pool or cards, never inside rendered settings', async () => {
  const {collectRandomLegacy, randomEntry} = await import('../static/modules/random-drafts.mjs');
  const {recover} = await editor();
  const anima = {settings:{model_profile:'anima',random_pose_count:1.5, count:0},seed:'-1'};
  const krea2 = {settings:{model_profile:'krea2',krea_cast:{people_count:-2}}};
  recover(anima,'anima'); recover(krea2,'krea2');
  const {primary} = collectRandomLegacy({anima,krea2},{key:'test',version:1});
  assert.deepEqual(primary.settings.profiles.anima.numericEdits,{count:'0',seed:'-1'});
  const moss = randomEntry(primary,'moss_image',{settings:{}},'krea_cards');
  assert.deepEqual(moss.numericEdits,{random_pose_count:'1.5','krea_cast.people_count':'-2'});
  assert.equal(moss.settings.random_pose_count,1);
  assert.equal(moss.settings.krea_cast.people_count,1);
  assert.doesNotMatch(JSON.stringify(moss.settings),/numericEdits/);
});

test('recovery rejects malformed stages and unrelated mode edits before migration can discard them', async () => {
  const {recover} = await editor();
  for (const upscalers of [[], null, {pixel_hires: []}, {latent: 'broken'}])
    assert.throws(() => recover({settings:{upscalers}}, 'anima'), /放大参数/);
  const samplingModes = {normal:{steps:30, numericEdits:{width:'840'}}};
  assert.throws(() => recover({settings:{}, samplingModes}, 'anima'), /采样/);
});

test('partial legacy stages respect inherited switch, resize method and tile overlap', async () => {
  const {recover} = await editor();
  const entry = {settings:{pipeline_version:5, base_mode:'dual_sampler', steps:8, dual:{scale:3},
    upscalers:{seedvr2:{encode:{tile_size:128}}}}};
  recover(entry,'anima');
  assert.deepEqual(entry.numericEdits, {steps:'8','dual.scale':'3','upscalers.seedvr2.encode.tile_size':'128'});
  assert.ok(entry.settings.steps > 15);
  assert.ok(entry.settings.dual.scale <= 2);
  assert.ok(entry.settings.upscalers.seedvr2.encode.tile_size > 129);
  assert.equal(entry.settings.dual.switch_step, undefined);
  const legacy = {settings:{steps:8, base_mode:'dual_sampler', dual:null}};
  recover(legacy,'anima');
  assert.equal(legacy.numericEdits, undefined);
});
