const test = require('node:test');
const assert = require('node:assert/strict');
let versions;
test.before(async () => { versions = await import('../static/modules/layout-versions.mjs'); });
const frame = {width:640, height:480};
const text = {label:'text',text:' North\n  风 ',caption:'blue sign',bbox:[.1,.2,.3,.4]};
const scene = () => ({caption:'  morning  ',layout:{items:[text],summary:{palette:['blue']}},frame,
  pieces:[{start:2, id:'scene', text:'morning'}]});

test('clear owns only the old region set and the two editable versions never share mutable values', () => {
  const original = scene();
  const step = versions.planLayout(original, null, {action:'clear'});
  assert.equal(step.replacePrevious, false);
  assert.deepEqual(step.current, {caption:'  morning  ', layout:{items:[]}, pieces:original.pieces});
  assert.deepEqual(step.previous, original);
  step.current.caption = 'evening';
  step.current.pieces[0].text = 'evening';
  assert.deepEqual(step.previous, original);
  const switched = versions.planLayout(step.current, step.previous, {action:'swap'});
  assert.equal(switched.replacePrevious, false);
  assert.equal(switched.current.layout.items[0].text, ' North\n  风 ');
  switched.current.layout.items[0].text = 'new sign';
  const back = versions.planLayout(switched.current, switched.previous, {action:'swap'});
  assert.equal(back.current.caption,'evening');
  assert.equal(back.previous.layout.items[0].text,'new sign');
  assert.deepEqual(original,scene());
});

test('only effective replacements consume a comparison, preserving raw text and layer order', () => {
  const current = scene(), old = {caption:'old', layout:{items:[]}};
  assert.equal(versions.planLayout(old,current,{action:'clear'}),null);
  assert.equal(versions.planLayout(old,null,{action:'swap'}),null);
  const equivalent = {caption:current.caption,layout:{summary:{palette:['blue']},items:[text]}};
  assert.equal(versions.planLayout(current,old,{action:'replace',value:equivalent}),null);
  const incoming = {caption:'  next\n', layout:{items:[{label:'object',caption:'sky',bbox:[0,0,1,1]},text]},frame};
  const step = versions.planLayout(current,old,{action:'replace',value:incoming});
  assert.equal(step.replacePrevious,true);
  assert.deepEqual(step.previous,current);
  assert.deepEqual(step.current,incoming);
  assert.equal(versions.aspectChanged(step.current, {width:1280,height:960}),false);
  assert.equal(versions.aspectChanged(step.current, {width:480,height:640}),true);
  assert.equal(versions.aspectChanged(old, frame),false);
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
