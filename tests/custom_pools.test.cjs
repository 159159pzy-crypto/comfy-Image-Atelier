const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const filters = require('../static/history-filters.js');
const source = fs.readFileSync(path.join(__dirname, '../static/custom-pools.js'), 'utf8');
const first = 'pool-' + 'a'.repeat(32);
const second = 'pool-' + 'b'.repeat(32);
const snapshot = [{ id: second, name: '旧光影' }, { id: first, name: '旧风格' }];
const plain = value => JSON.parse(JSON.stringify(value));

function manager(context = {}) {
  vm.runInNewContext(source, context);
  return context.CustomPools;
}

test('old expression evidence is captured before numeric recovery only for an enabled random source', async () => {
  const { createNumericDrafts } = await import('../static/modules/startup.mjs');
  const draftNumbers = createNumericDrafts({ fields: {}, defaults: {anima:{}}, alignment: {anima:8} });
  const pools = manager({draftNumbers});
  for (const [workbench, mode, expected] of [
    ['random','off',false], ['random','pool',true], ['random','fixed',true], ['random',undefined,true],
    ['single','fixed',false],
  ]) {
    const entry = {
      settings: { workbench, fixed_expression: 'archived', random_expression_count: 1 },
      profileDrafts: { anima: { modes: mode ? {expression:mode} : {}, fixed: {expression:'archived'} } },
    };
    pools.recoverLegacy(entry,'anima');
    assert.equal(entry.settings.random_expression === true, expected, workbench + '/' + mode);
    assert.equal('fixed_expression' in entry.settings, false);
    assert.equal('expression' in entry.profileDrafts.anima.fixed, false);
    assert.equal('expression' in entry.profileDrafts.anima.modes, false);
  }
});

test('an ordered custom directory is used only in random Anima and MOSS tags submissions', async () => {
  const { configureRandomPools, sanitizeRandomSettings } = await import('../static/modules/startup.mjs');
  const definitions = [{kind:'custom', id:first, name:'新风格'}];
  configureRandomPools(definitions);
  const old = { workbench:'random', model_profile:'anima', custom_pools:snapshot, pools:{[second]:{mode:'all'}},
    fixed_expression:'smile', ['fixed_' + second]:'outdated', ['random_' + second + '_count']:4 };
  for (const options of [{}, {model_profile:'moss_image',prompt_source:'anima_tags'}]) {
    const result = sanitizeRandomSettings({...old,...options});
    assert.deepEqual(result.custom_pools, [{id:first, name:'新风格'}]);
    assert.deepEqual(result.pools[first], {mode:'include',ids:[],excluded_ids:[]});
    assert.equal(result['random_' + first], false);
    assert.equal(result['random_' + first + '_count'], 1);
    assert.equal(result['fixed_' + first], '');
    assert.doesNotMatch(JSON.stringify(result), new RegExp(second + '|expression'));
    result['fixed_' + first] = 'handwritten';
    for (const inactive of [{workbench:'single'}, {model_profile:'krea2'}, {model_profile:'moss_image',prompt_source:'krea_cards'}]) {
      const other = sanitizeRandomSettings({...result,...inactive});
      assert.doesNotMatch(JSON.stringify(other), /custom_pools|pool-[a-f0-9]{32}/);
    }
  }
  assert.equal(old.fixed_expression, 'smile');
  assert.deepEqual(old.custom_pools, snapshot);
});

test('history uses original names in snapshot order, including retired pools, while editing keeps destination choices', async () => {
  const { artworkFacts } = await import('../static/modules/artwork-details.mjs');
  const { plan, settingsForEdit } = await import('../static/modules/artwork-edit.mjs');
  const settings = { workbench:'random', custom_pools:snapshot, pools:{[first]:{},[second]:{}},
    fixed_expression:'archived smile', ['fixed_' + second]:'warm light', ['random_' + first]:true,
    ['random_' + second + '_count']:2, extra_prompt:'ink' };
  const record = { settings, resolved_selection:{[first]:[{title:'木刻'},{title:'水墨'}]} };
  assert.deepEqual(artworkFacts(record).draw,
    [['表情（固定）','archived smile'], ['旧光影（固定）','warm light'], ['旧风格','木刻、水墨']]);
  const edited = settingsForEdit(settings, plan(record,'settings',settings), ['character','clothing','pose','background',first]);
  assert.deepEqual(edited, {workbench:'random', extra_prompt:'ink'});
  assert.deepEqual(settings.custom_pools, snapshot);
});

test('history filter identity distinguishes retired custom pools and rejects unknown namespaces', () => {
  const token = pool => ({pool, kind:'item', value:'same text'});
  const include = [first, second, 'expression'].map(token);
  assert.deepEqual(filters.normalize({include:[...include, token('pool-short'), token('__proto__')]}), {include, exclude:[]});
  assert.deepEqual(filters.restore(JSON.stringify({version:1, contentFilters:{include}})).contentFilters.include, include);
});

test('custom item edits send no character fields and preserve untouched imported lists', () => {
  const fields = {customPoolCategories:{value:'光，影, 暖色'}, customPoolTraits:{value:'a,b, c'}};
  const pools = manager({document:{getElementById:key => fields[key]}});
  const payload = {gender:'unknown',hair:'blue',eye:'black',copyright:'',title:'test',categories:[],traits:[]};
  pools.entryFields(payload,{categories:[],traits:['a,b','c']});
  assert.deepEqual(plain(payload), {title:'test',categories:['光','影','暖色']});
  fields.customPoolTraits.value = '';
  pools.entryFields(payload,{traits:['a,b','c']});
  assert.deepEqual(plain(payload.traits), []);
});

test('restoring a single draft relinquishes deleted sources without modifying any prompt text', () => {
  const field = {id:'single_positive_prompt',value:'sun, smile, indoor'};
  const ctx = vm.createContext({document:{getElementById:id => id === field.id ? field : null},
    CustomPools: {retired:id => id === second}, singleWorkbenchState:{drafts:{single:{}}}});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/single-pool-text.js'),'utf8'),ctx);
  const text = ctx.SinglePoolText;
  text.restore({[field.id]:[
    {start:0,text:'sun',source:'anima',section:second,id:'a'}, {start:3,text:', '},
    {start:5,text:'smile',source:'anima',section:'expression',id:'b'}, {start:10,text:', '},
    {start:12,text:'indoor',source:'anima',section:first,id:'c'},
  ]});
  assert.deepEqual(plain(text.ids('anima',second)), []);
  assert.deepEqual(plain(text.ids('anima','expression')), []);
  assert.deepEqual(plain(text.ids('anima',first)), ['c']);
  text.forget('anima',first,null);
  assert.deepEqual(plain(text.snapshot()), {});
  assert.equal(field.value, 'sun, smile, indoor');
});
