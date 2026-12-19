const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../static/moss-workbench.js'), 'utf8');

function page(storage) {
  const prompt = { value: 'Private description' }, status = {}, timers = [], requests = [];
  const geometry = { input_image_id: 'reference', width: 768, height: 512, resize_mode: 'crop' };
  const ctx = vm.createContext({
    currentProfile: () => 'moss_image', singleWorkbenchActive: () => true,
    singleWorkbenchState: { ready: true },
    document: { getElementById: id => id === 'single_positive_prompt' ? prompt : status },
    sessionStorage: {
      getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key),
    },
    setTimeout: fn => timers.push(fn),
    promptReverseDraft: () => ({ service: 's', model: 'm' }), promptVisionServiceIssue: () => '',
    request: async (url, options) => {
      requests.push([url, options?.method || 'GET']);
      if (options) return { id: 'job', status: 'queued' };
      if (ctx.failure) throw ctx.failure;
      return { id: 'job', settings: ctx.settings, status: 'completed', result: {
        layout: { items: [] }, caption: 'Candidate',
      } };
    },
  });
  vm.runInContext(source, ctx);
  ctx.mossRenderControls = () => {};
  ctx.mossGeometry = () => geometry;
  ctx.settings = ctx.mossVisionTarget();
  const editor = vm.runInContext('mossEditor', ctx);
  editor.items = [{ label: 'object', bbox: [0, 0, 1, 1], caption: 'Private region' }];
  return { ctx, editor, geometry, prompt, requests, status, timers };
}

test('MOSS reload uses only the saved ID and a fingerprint, ignoring transient editor revisions', async () => {
  const storage = new Map();
  await page(storage).ctx.mossStartVision();
  const saved = JSON.parse([...storage.values()][0]);
  assert.deepEqual(Object.keys(saved).sort(), ['fingerprint', 'id']);
  assert.match(saved.fingerprint, /^[0-9a-f]+$/);
  const { ctx, editor, prompt, requests } = page(storage);
  editor.revision = 12;
  editor.items = [{ caption: 'Private region', label: 'object', bbox: [0, 0, 1, 1] }];
  ctx.singleWorkbenchState.restoring = true;
  ctx.mossRestoreVision();
  assert.equal(requests.length, 0);
  ctx.singleWorkbenchState.restoring = false;
  ctx.mossRestoreVision();
  ctx.mossRestoreVision();
  await new Promise(setImmediate);
  assert.deepEqual(requests, [['/api/prompt-jobs/job', 'GET']]);
  assert.equal(editor.draft.caption, 'Candidate');
  assert.equal(prompt.value, 'Private description');
  assert.equal(storage.size, 0);
});

test('MOSS rejects changed references, geometry, regions and text before and during a resumed poll', async () => {
  for (const edit of [
    p => { p.geometry.input_image_id = 'replacement'; },
    p => { p.geometry.width = 992; },
    p => { p.geometry.height = 992; },
    p => { p.geometry.resize_mode = 'pad'; },
    p => { p.editor.items[0].caption = 'new region'; p.editor.revision++; },
    p => { p.prompt.value = 'changed'; },
  ]) {
    for (const during of [false, true]) {
      const storage = new Map();
      await page(storage).ctx.mossStartVision();
      const restored = page(storage);
      if (!during) edit(restored);
      restored.ctx.mossRestoreVision();
      if (during) edit(restored);
      await new Promise(setImmediate);
      assert.equal(restored.requests.length, during ? 1 : 0);
      assert.equal(restored.editor.draft, null);
      assert.equal(storage.size, 0);
    }
  }
});

test('layout service defaults are independent from the rewrite desk and an explicit clear stays cleared', () => {
  const {ctx} = page(new Map());
  const rewrite = {service:'text-service',model:'writer',result:'already done'};
  ctx.promptAssistantDraft = () => rewrite;
  ctx.promptAssistantState = {options:{available:true}};
  ctx.promptAssistantFillDefaults = choice => { choice.model ||= 'default'; };
  ctx.mossRenderTextControls = () => {};
  assert.equal(ctx.mossTextChoice().model,'writer');
  ctx.mossEditTextChoice('model','');
  assert.equal(ctx.mossTextChoice().model,'');
  assert.equal(rewrite.model,'writer');
  assert.equal(rewrite.result,'already done');
});

test('a delayed text layout cannot restore a candidate after cancellation, service edits or a newer import', async () => {
  const versions = await import('../static/modules/layout-versions.mjs');
  const target = versions.textLayoutRequest({caption:'Private description',width:768,height:512,service:'llm',model:'writer'});
  for (const scenario of ['valid','cancel','cancel-failed','changed-service','new-file','wrong-job']) {
    const storage = new Map();
    const {ctx,editor,prompt,status} = page(storage);
    ctx.promptAssistantCancelNotice = () => '';
    ctx.mossRenderTextControls = () => target;
    ctx.mossTextChoice = () => ({});
    editor.versions = versions;
    let finish;
    const calls = [];
    ctx.request = async url => {
      calls.push(url);
      if (!url.endsWith('/cancel')) return new Promise(resolve => { finish = resolve; });
      if (scenario === 'cancel-failed') throw new Error('cannot confirm');
      return complete;
    };
    const complete = {
      id:'pending',status:'completed',settings:scenario === 'wrong-job' ? {...target,width:640} : target,
      result:{format:'moss_layout_v1',method:'text',caption:'new',layout:{items:[
        {label:'object',caption:'leaf',bbox:[0,.1,.7,1]},
      ]}},
    };
    const pending = ctx.mossStartText();
    if (scenario.startsWith('cancel')) await ctx.mossCancelLayoutJob();
    if (scenario === 'changed-service') ctx.mossEditTextChoice('model','newer');
    if (scenario === 'new-file') {
      ctx.mossInvalidateProposal();
      editor.draft = {caption:'later file'};
    }
    finish(complete);
    await pending;
    assert.equal(storage.size,0);
    assert.equal(editor.job,null);
    assert.equal(prompt.value,'Private description');
    assert.equal(editor.draft?.caption,scenario === 'valid' ? 'new' : scenario === 'new-file' ? 'later file' : undefined);
    assert.equal(calls.length,scenario.startsWith('cancel') ? 2 : 1);
    if (scenario === 'cancel-failed') assert.match(status.textContent,/仍在处理/);
    if (scenario === 'wrong-job') assert.match(status.textContent,/不匹配/);
  }
});

test('superseding an in-flight vision layout forgets its reload handle even after an ABA edit', async () => {
  const storage = new Map();
  const active = page(storage);
  await active.ctx.mossStartVision();
  assert.equal(storage.size, 1);
  active.ctx.mossInvalidateProposal();
  assert.equal(storage.size, 0);
  const other = page(storage);
  other.ctx.mossRestoreVision();
  assert.equal(other.requests.length, 0);

  let release;
  active.ctx.request = () => new Promise(resolve => { release = resolve; });
  const second = page(storage);
  second.ctx.request = active.ctx.request;
  const pending = second.ctx.mossStartVision();
  second.ctx.mossInvalidateProposal();
  release({id:'late', status:'queued'});
  await pending;
  assert.equal(storage.size, 0);
});

test('MOSS drops expired or mismatched jobs without retrying or offering a draft', async () => {
  for (const missing of [true, false]) {
    const storage = new Map();
    await page(storage).ctx.mossStartVision();
    const { ctx, timers, status, editor } = page(storage);
    if (missing) ctx.failure = { status: 404 };
    else ctx.settings.input_image_id = 'different';
    ctx.mossRestoreVision();
    await new Promise(setImmediate);
    assert.match(status.textContent, /请重新识别/);
    assert.equal(timers.length, 0);
    assert.equal(editor.job, null);
    assert.equal(editor.draft, null);
    assert.equal(storage.size, 0);
  }
});
