const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../static/single-pool-text.js"), "utf8");

function fixture() {
  const names = ["single_positive_prompt", "singleNegative", "single_prefix", "single_suffix"];
  let saves = 0;
  const fields = Object.fromEntries(names.map(id => [id, {
    id, value: "", selectionStart: 0, selectionEnd: 0, listeners: {},
    addEventListener(type, handler) { this.listeners[type] = handler; },
    dispatchEvent(event) { this.listeners[event.type]?.(event); },
    setRangeText(text, start, end) { this.value = this.value.slice(0, start) + text + this.value.slice(end); },
    setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; },
  }]));
  const ctx = vm.createContext({ document: { getElementById: id => fields[id] }, singleWorkbenchState: {},
    Event, schedulePersist: () => saves++ });
  vm.runInContext(source, ctx);
  const api = ctx.SinglePoolText;
  for (const field of Object.values(fields)) api.bind(field);
  function open(field, start = field.value.length, end = start) {
    field.setSelectionRange(start, end);
    ctx.singleWorkbenchState.promptTarget = field;
    api.captureTarget();
  }
  function edit(field, start, end, replacement, type = "insertText", changeStart = start, changeEnd = end) {
    field.setSelectionRange(start, end);
    field.dispatchEvent({ type: "beforeinput", inputType: type });
    field.setRangeText(replacement, changeStart, changeEnd);
    field.setSelectionRange(changeStart + replacement.length, changeStart + replacement.length);
    field.dispatchEvent({ type: "input", inputType: type });
  }
  return { api, body: fields.single_positive_prompt, negative: fields.singleNegative,
    state: ctx.singleWorkbenchState, open, edit, saves: () => saves };
}

function card(id, text = id, source = "anima", section = "pose") { return { source, section, id, text }; }
function selected(api, item) { return api.has(item.source, item.section, item.id); }

test("retired Krea passages and adjacent separators remain authored text after restoring and deselecting live cards", () => {
  const { api, body } = fixture();
  const retired = card("retired", "original", "krea2", "prompt");
  const left = card("left"), right = card("right", "right", "krea2", "motif");
  const pieces = [
    { ...left, start: 0 }, { text: "\n", start: 4 }, { ...retired, start: 5 },
    { text: ", ", start: 13 }, { ...right, start: 15 },
  ];
  body.value = "left\noriginal, right";
  const saved = { [body.id]: pieces };
  api.restore(saved);
  assert.equal(selected(api, retired), false);
  assert.equal(selected(api, left), true);
  assert.equal(selected(api, right), true);
  assert.equal(body.value, "left\noriginal, right");
  assert.deepEqual(JSON.parse(JSON.stringify(api.snapshot()[body.id])).map(piece => piece.id), ["left", "right"]);
  api.toggle(left); api.toggle(right);
  assert.equal(body.value, "\noriginal, ");
  assert.equal(pieces.length, 5);
});

test("inserts after a selection, keeps handwritten duplicates, and removes the original text after a source edit", () => {
  const { api, body, open, saves } = fixture();
  body.value = "red, blue";
  open(body, 0, 3);
  const item = card("colour", "red");
  assert.equal(api.toggle(item), true);
  assert.equal(body.value, "red, red, blue");
  api.captureTarget();
  assert.equal(api.toggle({ ...item, text: "new source" }), false);
  assert.equal(body.value, "red, blue");
  assert.equal(saves(), 2);
});

test("defaults to the end of the main prompt and removes a selected card from its original field", () => {
  const { api, body, negative, open } = fixture();
  body.value = "Scene.";
  const item = card("same", "Lights.", "krea2", "motif");
  api.captureTarget();
  api.toggle(item);
  assert.equal(body.value, "Scene.\nLights.");
  negative.value = "Own text";
  open(negative);
  api.toggle(item);
  assert.equal(negative.value, "Own text");
  assert.equal(body.value, "Scene.");
  api.toggle(item);
  assert.equal(negative.value, "Own text\nLights.");
});

test("every deselection order restores user punctuation and whitespace at a start, end, or middle insertion point", () => {
  const orders = [[1,2,3], [1,3,2], [2,1,3], [2,3,1], [3,1,2], [3,2,1]];
  for (const [original, caret] of [["", 0], ["leftright", 4], ["left, right", 6], ["right", 0], ["left", 4]]) {
    for (const order of orders) {
      const { api, body, open } = fixture();
      body.value = original;
      open(body, caret);
      for (const id of [1,2,3]) api.toggle(card(String(id)));
      for (const id of order) {
        api.toggle(card(String(id)));
        assert.doesNotMatch(body.value, /^, |, $|, , /, JSON.stringify([original, order, id]));
      }
      assert.equal(body.value, original);
    }
  }
});

test("tracked edits move ranges, detach only touched cards, and never reclaim a retyped duplicate", () => {
  const { api, body, open, edit } = fixture();
  body.value = "hand";
  open(body);
  const first = card("one", "same"), second = card("two", "same");
  api.toggle(first); api.toggle(second);
  edit(body, 0, 0, "lead ");
  assert.equal(selected(api, first), true);
  const lastStart = body.value.lastIndexOf("same");
  edit(body, lastStart, lastStart + 4, "same", "insertFromPaste");
  assert.equal(selected(api, second), false);
  assert.equal(selected(api, first), true);
  api.toggle(first);
  assert.equal(body.value, "lead hand, same");
});

test("backspace and forward delete respect which identical copy the user edited", () => {
  const { api, body, open, edit } = fixture();
  body.value = "a";
  open(body);
  const item = card("a");
  api.toggle(item);
  edit(body, 1, 1, "", "deleteContentBackward", 0, 1);
  assert.equal(selected(api, item), true);
  const start = body.value.lastIndexOf("a");
  edit(body, start, start, "", "deleteContentForward", start, start + 1);
  assert.equal(selected(api, item), false);
});

test("pasting unrelated paragraphs preserves manual prefixes and suffixes when removing a natural-language card", () => {
  const { api, body, open, edit } = fixture();
  body.value = "A.\nB.";
  open(body, 2);
  const item = card("para", "A.\nB.", "krea2", "motif");
  api.toggle(item);
  assert.equal(body.value, "A.\nA.\nB.\nB.");
  edit(body, 0, 0, "Heading.\n", "insertFromPaste");
  edit(body, body.value.length, body.value.length, "\nCoda.", "insertFromPaste");
  api.toggle(item);
  assert.equal(body.value, "Heading.\nA.\nB.\nCoda.");
});

test("native undo and a direct programmatic normalization followed by undo do not resurrect ownership", () => {
  const { api, body, open, edit } = fixture();
  const item = card("a");
  open(body); api.toggle(item);
  edit(body, 0, 1, "a", "historyUndo");
  assert.equal(selected(api, item), false);
  open(body); api.toggle(item);
  assert.equal(body.value, "a, a");
  body.value = "a"; api.changed(body);
  body.value = "a, a"; api.changed(body);
  assert.equal(selected(api, item), false);
  assert.equal(body.value, "a, a");
});

test("valid draft ranges restore across categories with the same IDs; stale or unknown text stays untouched", () => {
  const { api, body, negative, state, open } = fixture();
  const pose = card("one", "same"), motif = card("one", "same", "krea2", "motif");
  open(body); api.toggle(pose);
  open(negative); api.toggle(motif);
  const saved = JSON.parse(JSON.stringify(api.snapshot()));
  api.reset();
  api.restore(saved);
  assert.deepEqual([...api.ids("anima", "pose")], ["one"]);
  assert.deepEqual([...api.ids("krea2", "motif")], ["one"]);
  negative.value = "different";
  api.changed(negative);
  assert.equal(selected(api, motif), false);
  assert.equal(selected(api, pose), true);
  api.restore(saved);
  assert.equal(selected(api, motif), false);
  state.drafts = { single: { moss_image: { poolText: JSON.parse(JSON.stringify(saved)) } } };
  api.forget("anima", "pose", ["one"]);
  assert.equal(body.value, "same");
  assert.equal(selected(api, pose), false);
  assert.equal(state.drafts.single.moss_image.poolText.single_positive_prompt, undefined);
  assert.ok(state.drafts.single.moss_image.poolText.singleNegative);
  api.restore({});
  assert.equal(selected(api, pose), false);
});

test("unknown replacements and input-method edits with ambiguous locations relinquish their field", () => {
  const { api, body, negative, open, edit } = fixture();
  const first = card("first"), other = card("negative");
  open(body); api.toggle(first);
  open(negative); api.toggle(other);
  edit(body, 0, 0, "new", "insertCompositionText", 1, 3);
  assert.equal(selected(api, first), false);
  assert.equal(selected(api, other), true);
  negative.value = "negative negative";
  negative.dispatchEvent(new Event("input"));
  assert.equal(selected(api, other), false);
  assert.equal(negative.value, "negative negative");
});

test("switching a MOSS caption restores its own ranges without stealing a card moved to a shared field", () => {
  const { api, body, negative, open } = fixture();
  const motif = card("morning", "Morning.", "krea2", "motif");
  open(body); api.toggle(motif);
  const pieces = api.snapshot().single_positive_prompt;
  body.value = "Other version";
  api.restoreCaption(null);
  assert.equal(selected(api, motif), false);
  body.value = "Morning.";
  api.restoreCaption(pieces);
  assert.equal(selected(api, motif), true);
  api.toggle(motif);
  assert.equal(body.value, "");

  open(negative); api.toggle(motif);
  body.value = "Morning.";
  api.restoreCaption(pieces);
  assert.equal(selected(api, motif), true);
  api.toggle(motif);
  assert.equal(negative.value, "");
  assert.equal(body.value, "Morning.");
});

test("caption range conflicts release only the card moved to another field", () => {
  const {api, body, negative, open, state} = fixture();
  const stay = card("stay"), moved = card("moved");
  open(body); api.toggle(stay); api.toggle(moved);
  const pieces = api.snapshot().single_positive_prompt;
  api.restoreCaption(null);
  open(negative); api.toggle(moved);
  api.restoreCaption(pieces);
  assert.equal(selected(api, stay), true);
  assert.equal(selected(api, moved), true);
  api.toggle(stay); api.toggle(moved);
  assert.equal(negative.value, "");
  assert.equal(body.value, "moved"); // The leading card owned its generated separator.
  const previousLayout = {caption:"stay, moved", pieces};
  const layoutUndo = { ...previousLayout, action: "append" };
  state.drafts = {single:{moss_image:{previousLayout, layoutUndo}}};
  api.forget("anima", "pose", ["moved"]);
  for (const snapshot of [previousLayout, layoutUndo]) {
    assert.equal(snapshot.caption, "stay, moved");
    assert.deepEqual(Array.from(snapshot.pieces, piece => piece.id), ["stay", undefined]);
  }
});
