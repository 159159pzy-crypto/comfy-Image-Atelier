const test = require('node:test');
const assert = require('node:assert/strict');
let versions;
test.before(async () => { versions = await import('../static/modules/layout-versions.mjs'); });
const frame = {width:640, height:480};
const text = {label:'text',text:' North\n  风 ',caption:'blue sign',bbox:[.1,.2,.3,.4]};
const scene = () => ({caption:'  morning  ',layout:{items:[text],summary:{palette:['blue']}},frame,
  pieces:[{start:2, id:'scene', text:'morning'}]});

test('appending a composition adds its description and foreground together and keeps the previous text anchors', () => {
  const original = scene();
  const tree = {label:'object',caption:'tree',bbox:[.1,.2,.3,.4]};
  const result = versions.planLayout(original, {action:'append', value:{caption:'  tree ',layout:{items:[tree]},frame}});
  assert.deepEqual(result, {...original, caption:'  morning\n\ntree',
    layout:{items:[text,tree],summary:{palette:['blue']}}});
  result.layout.items[0].text = 'new sign';
  result.pieces[0].text = 'evening';
  assert.deepEqual(original,scene());
  assert.equal(tree.caption,'tree');
});

test('clearing and replacing regions preserves raw text, layer order and original aspect ratio', () => {
  const current = scene(), old = {caption:'old', layout:{items:[]}};
  assert.equal(versions.planLayout(old,{action:'clear'}),null);
  assert.deepEqual(versions.planLayout(current,{action:'clear'}),{...old,caption:current.caption,pieces:current.pieces});
  const equivalent = {caption:current.caption,layout:{summary:{palette:['blue']},items:[text]}};
  assert.equal(versions.planLayout(current,{action:'replace',value:equivalent}),null);
  const incoming = {caption:'  next\n', layout:{items:[{label:'object',caption:'sky',bbox:[0,0,1,1]},text]},frame};
  const next = versions.planLayout(current,{action:'replace',value:incoming});
  assert.deepEqual(next,incoming);
  assert.equal(versions.aspectChanged(next, {width:1280,height:960}),false);
  assert.equal(versions.aspectChanged(next, {width:480,height:640}),true);
  assert.equal(versions.aspectChanged(old, frame),false);
});

test('a combined composition must fit before either the text or boxes change', () => {
  const full = {caption:'x'.repeat(19997), layout:{items:Array(127).fill(text)}};
  const value = {caption:'树', layout:{items:[text]}};
  assert.equal(versions.planLayout(full,{action:'append',value}).layout.items.length,128);
  assert.throws(() => versions.planLayout(full,{action:'append',value:{...value,caption:'两棵树'}}), /20,000/);
  assert.throws(() => versions.planLayout(full,{action:'append',value:scene()}), /20,000/);
  assert.throws(() => versions.planLayout(full,{action:'append',value:{...value,layout:{items:[text,text]}}}), /128/);
  assert.equal(full.layout.items.length,127);
});

test('a region shows its four coordinates together without changing quoted or multiline text', () => {
  const layout = {items:[{...text, text:'"bbox": [3, 4]\n  北'}]};
  const json = versions.formatLayoutPreview(layout);
  assert.match(json, /"bbox": \[0\.1, 0\.2, 0\.3, 0\.4\]/);
  assert.deepEqual(versions.readLayoutPreview('sign', json).layout, layout);
});

test('a composition and its undo must fit the draft together before applying either field', () => {
  const original = scene();
  const large = {...scene(), layout:{items:Array(22).fill({...text, caption:'雪'.repeat(19000)})}};
  const draft = {settings:{single:{positive_prompt:original.caption},moss_layout:original.layout},
    profileDrafts:{another:large},layoutUndo:large};
  const undo = {action:'replace', ...original};
  versions.checkLayoutDraft(draft, large, undo);
  assert.throws(() => versions.checkLayoutDraft(draft, large, {action:'append', ...large}), /2 MiB/);
  assert.equal(draft.settings.moss_layout, original.layout);
  assert.equal(draft.layoutUndo, large);
});

test('editable JSON accepts a complete composition and rejects invalid regions before applying', () => {
  const caption = "  A sign  ";
  const valid = JSON.stringify({items:[text]});
  assert.deepEqual(versions.readLayoutPreview(caption,valid),{caption,layout:{items:[text]}});
  assert.throws(() => versions.readLayoutPreview("   ",valid), /描述/);
  for (const invalid of ["", "not json", "null", "{}", '{"items":[]}', JSON.stringify({items:[text],extra:1}),
    JSON.stringify({items:[text, {...text, text:" "}]}), JSON.stringify({items:[{...text,bbox:[0,.8,1,.5]}]})]) {
    assert.throws(() => versions.readLayoutPreview(caption,invalid), /JSON|区域/);
  }
});

test('text layouts send only the caption, canvas and selected text model, and bind responses to the exact job', () => {
  const input = {
    ...frame, caption:'  poster\n北 ', service:'writer', model:'llm',
    input_image_id:'local-only', prefix:'private', negative_prompt:'private', seed:'27',
  };
  const target = versions.textLayoutRequest(input);
  assert.deepEqual(target, {kind:'rewrite',model_profile:'moss_image', output_format:'moss_layout_v1',
    width:640,height:480,source_text:input.caption,service_id:'writer',model_name:'llm'});
  for (const change of [{caption:' \n '}, {width:601}, {height:0}, {service:''}, {model:''}]) {
    assert.throws(() => versions.textLayoutRequest({...input,...change}));
  }
  const value = {...scene(), format:target.output_format, method:'text'};
  const result = {id:'one', status:'completed', settings:target, result:{...value,layout:{items:[text]}}};
  const accepted = versions.textLayoutCandidate(target,'one',result);
  assert.deepEqual(accepted,{caption:value.caption,layout:{items:[text]}});
  const bad = [
    {...result, id:'two'}, {...result, status:'cancelled'}, {...result, settings:{...target,width:480}},
    {...result, settings:{...target,source_text:input.caption.trim()}}, {...result,settings:null},
    ...[{caption:'  '},{method:'vision'},{format:'bad'}, {layout:{items:[]}},
      ...[{...text, text:''},{...text,bbox:[.4,.1,.3,.2]},null,{...text,caption:''},
        {...text,label:'unknown'}, {...text,bbox:[0,0,1,2]}].map(item => ({layout:{items:[text,item]}})),
    ].map(change => ({...result,result:{...result.result,...change}})),
  ];
  for (const job of bad) assert.throws(() => versions.textLayoutCandidate(target,'one',job));
  accepted.layout.items[0].text = 'independent';
  assert.equal(result.result.layout.items[0].text,text.text);
});
