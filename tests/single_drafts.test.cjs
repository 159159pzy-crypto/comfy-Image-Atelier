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
