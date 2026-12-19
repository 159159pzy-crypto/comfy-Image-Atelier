const {test} = require('node:test');
const assert = require('node:assert/strict');

const text = positive_prompt => ({settings: {workbench: 'single', model_profile: 'anima', single: {positive_prompt}}});
function fixture() {
  const data = Object.create(null);
  const storage = {
    getItem(key) { return data[key] ?? null; },
    setItem(key, value) { data[key] = value; },
    removeItem(key) { delete data[key]; },
  };
  const calls = [];
  let head = {database_id: "fixture", revision: 0, operation: "", receipt: null, candidates: [], draft: null};
  let save;
  const request = async (_, options) => {
    if (!options.body) return structuredClone(head);
    const command = JSON.parse(options.body);
    calls.push(command);
    await save?.(command);
    head = {...head, draft: command.draft, revision: head.revision + 1, operation:command.operation,
      receipt: {operation:command.operation, sequence:command.sequence, revision:head.revision+1, outcome:'saved'}};
    return structuredClone(head);
  };
  const create = async () => {
    const {createSingleDraft} = await import('../static/modules/single-drafts.mjs');
    const session = createSingleDraft({profile:'anima',request,storage:() => Object.assign(Object.create(storage),data),change(){}});
    const record = await session.open();
    session.baseline(record || text(''));
    return session;
  };
  return {calls, data, create, onSave(callback) { save = callback; }};
}

test('a late read failure cannot obscure a later successful refresh or write', async () => {
  const {createSingleDraft} = await import('../static/modules/single-drafts.mjs');
  let hold;
  const head = {database_id:'db', revision:0, candidates:[], draft:null};
  const session = createSingleDraft({profile:'anima', storage:()=>({setItem(){},removeItem(){}}), change() {},
    request:async (_, options) => {
      if (hold) return new Promise((resolve, reject) => { hold = reject; });
      if (!options.body) return {...head};
      const command = JSON.parse(options.body);
      head.draft = command.draft;
      head.revision++;
      return {...head, receipt:{operation:command.operation, revision:head.revision, outcome:'saved'}};
    }});
  await session.open();
  session.baseline(text(''));
  for (const action of ['refresh','edit']) {
    hold = true;
    const slow = session.refresh();
    const fail = hold;
    hold = null;
    if (action === 'refresh') await session.refresh();
    else { session.edit(text('later')); await session.settled(); }
    fail(new Error('stale failure'));
    await slow;
    assert.equal(session.problem, '', action);
  }
  assert.deepEqual(session.head.draft, text('later'));
});

test('a rejected form can be corrected without sending its invalid value forever', async () => {
  const f = fixture(), session = await f.create();
  f.onSave(async item => {
    if (item.draft.seed === '-1') throw Object.assign(new Error('invalid seed'), {status:400});
  });
  session.edit({...text('keep'),seed:'-1'});
  await session.settled();
  assert.match(session.problem, /invalid seed/);
  session.edit({...text('keep'),seed:'0'});
  await session.settled();
  assert.equal(session.head.draft?.seed, '0');
  assert.equal(f.calls.length, 2);
  assert.equal(f.calls.at(-1).before.settings.single.positive_prompt, '');
  assert.equal(session.pending, false);
});

test('a browser reload checks and resumes pending operations with their original identities', async () => {
  const f = fixture(), first = await f.create();
  f.onSave(async () => { throw new Error('local service offline'); });
  first.edit(text('typing'));
  await first.settled();
  assert.equal(first.pending, true);
  const firstOperation = f.calls[0].operation;
  f.onSave(null);
  const second = await f.create();
  assert.equal(second.head.draft.settings.single.positive_prompt, 'typing');
  assert.equal(f.calls[1].operation, firstOperation);
  assert.equal(Object.keys(f.data).length, 0);
});

test('navigation and browser-only controls do not create active edits', async () => {
  const f = fixture(), session = await f.create();
  session.edit({...text(''), favoriteSource: 'anima', profileDrafts:{other:{}}});
  session.edit({...text(''), poolText:{}});
  await session.settled();
  assert.equal(f.calls.length, 0);
});

test('a focus read cannot consume a failed first import and a retry saves the displayed single draft', async () => {
  const {createSingleDraft} = await import('../static/modules/single-drafts.mjs');
  const legacy = text('legacy');
  const writes = [];
  const head = {database_id:'db', revision:0, candidates:[], draft:null};
  let offline = true;
  const session = createSingleDraft({profile:'anima', storage:()=>({}), change() {}, request:async (url, options) => {
    if (offline) throw new Error('offline');
    if (!options.body) return {...head};
    const command = JSON.parse(options.body);
    writes.push(command);
    head.draft = command.draft;
    head.revision++;
    return {...head, receipt:{operation:command.operation, revision:head.revision,
      outcome:command.action === 'import' ? 'imported' : 'saved'}};
  }});
  await assert.rejects(session.open(legacy, {key:'anima-studio:workbenches:v1', version:1}), /offline/);
  session.baseline(legacy);
  session.edit(text('first keystroke'));
  session.edit(text('typed while offline'));
  // Switching away and back renders the cached input as its new baseline.
  session.baseline(text('typed while offline'));
  offline = false;
  await session.refresh();
  assert.match(session.problem, /offline/);
  assert.equal(writes.length, 0);
  await session.retry();
  assert.equal(session.problem, '');
  assert.deepEqual(session.head.draft, text('typed while offline'));
  assert.deepEqual(writes[0].draft, legacy);
  assert.deepEqual(writes.map(item => [item.action, item.base]), [['import', 0], ['edit', 1]]);
});

test('an initial read and a retry both require the database known when the editor opened', async () => {
  const {createSingleDraft} = await import('../static/modules/single-drafts.mjs');
  for (const databaseId of ['original database', null]) {
    const writes = [];
    const session = createSingleDraft({profile:'anima', databaseId, storage:()=>({}), change() {},
      request: async (url, options) => {
        if (options.body) writes.push(options.body);
        return {database_id:'replacement database', revision:0, draft:null, candidates:[]};
      }});
    await assert.rejects(session.open(text('local only'), {key:'anima-studio:workbenches:v1', version:1}), /创作库/);
    await assert.rejects(session.retry(), /创作库/);
    assert.equal(session.head, null);
    assert.deepEqual(writes, []);
  }
});

test('debouncing keeps the edit time of each independent change and does not redate retries', async () => {
  const f = fixture(), session = await f.create();
  const edit = (value, editedAt) => session.edit(value, false, undefined, {defer:true, editedAt});
  edit(text('l'), 1000);
  edit(text('left'), 1100);
  // A second window writes "right" at 1200, before this window changes its seed.
  edit({...text('left'), seed:'42'}, 1300);
  assert.equal(f.calls.length, 0);
  f.onSave(() => { throw new Error('offline'); });
  await session.flush();
  assert.equal(session.pending, true);
  f.onSave(null);
  await session.retry();
  assert.deepEqual(f.calls.map(item => item.edited_at), [1100, 1100, 1300]);
  assert.deepEqual(f.calls[0], f.calls[1]);
  assert.deepEqual(f.calls[2].before, text('left'));
  assert.equal(f.calls[2].draft.seed, '42');
});

test('a transient write failure is retried automatically with the original identity', async () => {
  const f = fixture(), session = await f.create();
  let confirm;
  const saved = new Promise(resolve => { confirm = resolve; });
  f.onSave(() => {
    if (f.calls.length === 1) throw Object.assign(new Error('offline'), {status:503});
    confirm();
  });
  session.edit(text('held offline'));
  await session.settled();
  assert.equal(session.problem, 'offline');
  const timeout = setTimeout(() => confirm(), 2000);
  try { await saved; } finally { clearTimeout(timeout); }
  await session.settled();
  assert.equal(f.calls.length, 2);
  assert.deepEqual(f.calls[0], f.calls[1]);
  assert.equal(session.problem, '');
  assert.equal(session.pending, false);
});

test('typing the original value again still updates its clock after a concurrent edit', async () => {
  const f = fixture(), session = await f.create();
  session.baseline(text('x'));
  session.edit(text('y'), false, undefined, {defer:true, editedAt:1000});
  // A different tab commits "z" at 1100, before local typing returns to "x".
  session.edit(text('x'), false, undefined, {defer:true, editedAt:1200});
  await session.flush();
  const latest = f.calls.at(-1);
  assert.equal(latest.edited_at, 1200);
  assert.deepEqual(latest.before, text('y'));
  assert.deepEqual(latest.draft, text('x'));
});

test('an interrupted autosave verifies the library before retrying any pending writes', async () => {
  const {createSingleDraft} = await import('../static/modules/single-drafts.mjs');
  let database = 'original';
  const writes = [];
  const session = createSingleDraft({profile:'anima', databaseId:database, storage:()=>({}), change() {},
    request: async (url, options) => {
      if (options.body) writes.push(database);
      if (!database) throw new Error('offline');
      const cmd = options.body && JSON.parse(options.body);
      return {database_id:database, revision:cmd ? 1 : 0, draft:cmd?.draft ?? null, candidates:[],
        receipt:cmd && {operation:cmd.operation, revision:1, outcome:'saved'}};
    }});
  await session.open();
  session.baseline(text(''));
  database = null;
  session.edit(text('pending'));
  await session.settled();
  database = 'other';
  await session.retry();
  assert.match(session.problem, /创作库已更换/);
  assert.equal(session.pending, true);
  assert.deepEqual(writes, [null]);
  database = 'original';
  await session.retry();
  assert.deepEqual(writes, [null, 'original']);
  assert.equal(session.pending, false);
  assert.deepEqual(session.head.draft, text('pending'));
});
