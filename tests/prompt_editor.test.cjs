const assert = require("node:assert/strict");
const test = require("node:test");
const { querySpans, weightEdit, matchingRange, compatibleEncoder, tagLeafAt, completionRange, formatTagCount } = require("../static/prompt-editor.js");

test("dictionary counts stay exact below a thousand and use compact units above", () => {
  const counts = [0, 26, 999, 1000, 4900, 8354, 999949, 999950, 1000000, 1500000, 1000000000];
  assert.deepEqual(counts.map(count => formatTagCount({count}).compact),
    ["0", "26", "999", "1K", "4.9K", "8.4K", "999.9K", "1M", "1M", "1.5M", "1000M"]);
  const exact = "9223372036854775807";
  assert.deepEqual(formatTagCount({count: Number(exact), count_exact: exact}),
    {compact: "9223372036854.8M", full: "9,223,372,036,854,775,807"});
});

function atCaret(source) {
  const caret = source.indexOf("¦");
  assert.notEqual(caret, -1);
  return { text: source.replace("¦", ""), caret };
}
function complete(source, query, result) {
  const { text, caret } = atCaret(source);
  const span = querySpans(text, caret).find(item => item.query === query);
  assert.ok(span, query);
  const range = matchingRange(text, span, result);
  return text.slice(0, range.start) + result.insert_text + text.slice(range.end);
}
function weigh(source, direction = 1, step = 0.1) {
  const { text, caret } = atCaret(source);
  const edit = weightEdit(text, caret, caret, direction, step, null, true);
  if (!edit) return null;
  return text.slice(0, edit.start) + edit.replacement + text.slice(edit.end);
}

test("replacement boundaries follow the field's purpose and the user's selection", () => {
  function replace(source, mode, query, length = 0, artist = false, result = {name: "blue_eyes", insert_text: "blue eyes"}) {
    const {text, caret} = atCaret(source);
    const context = {value: text, start: caret, end: caret + length, mode, artist};
    const span = querySpans(text, context.start, context.end).find(s => s.query === query);
    assert.ok(span, source + " " + query);
    const target = completionRange(context, span, result, tagLeafAt(context));
    return text.slice(0, target.start) + result.insert_text + text.slice(target.end);
  }
  assert.equal(replace("sky,  bl¦ue hair  , trees", "tags", "bl"), "sky,  blue eyes  , trees");
  assert.equal(replace('sky, "蓝眼睛¦", trees', "tags", "蓝眼睛"), 'sky, "blue eyes", trees');
  assert.equal(replace('sky, "bl¦ue hair", trees', "tags", "bl"), 'sky, "blue eyes", trees');
  assert.equal(replace('sky, "a bird, bl¦ue hair", trees', "tags", "bl"), 'sky, "a bird, blue eyes hair", trees');
  assert.equal(replace('She writes “draw a bl¦ue bird” carefully.', "prose", "bl"), 'She writes “draw a blue eyes bird” carefully.');
  assert.equal(replace("sky, ((bl¦ue hair:1.4)), trees", "tags", "bl"), "sky, ((blue eyes:1.4)), trees");
  assert.equal(replace("sky, green bl¦ue, trees", "tags", "bl"), "sky, blue eyes, trees");
  assert.equal(replace("sky, ¦blue hair, trees", "tags", "blue", 4), "sky, blue eyes hair, trees");
  assert.equal(replace("sky, bl¦ue hair, trees\n\nA person watches.", "mixed", "bl"), "sky, blue eyes hair, trees\n\nA person watches.");
  assert.equal(replace("sky, (bl¦ue hair:1.2), trees", "mixed", "bl"), "sky, (blue eyes:1.2), trees");
  assert.equal(replace("Sn¦ow falls, rain returns", "mixed", "Sn", 0, false, {name: "snowflake", insert_text: "snowflake"}),
    "snowflake falls, rain returns");
  assert.equal(replace("She's painting bl¦ue hair in a field.", "mixed", "bl"), "She's painting blue eyes hair in a field.");
  assert.equal(replace("今天在公园，她喜欢蓝发¦的女孩", "mixed", "蓝发"), "今天在公园，她喜欢blue eyes的女孩");
  assert.equal(replace("sky, bl¦ue hair, trees", "prose", "bl"), "sky, blue eyes hair, trees");
  assert.equal(replace("@first @bl¦ue hair @third", "tags", "@bl", 0, true), "@first blue eyes @third");
});

test("completion replaces a partial phrase at the caret without touching either side", () => {
  const result = { name: "blue_hair", insert_text: "blue hair" };
  assert.equal(complete("She has long, blue ha¦, and watches the birds.", "blue ha", result),
    "She has long, blue hair, and watches the birds.");
  assert.equal(complete("She has blu¦e hair in the sunlight.", "blu", result),
    "She has blue hair in the sunlight.");
  assert.equal(complete("sky, ((bl¦ue hair:1.25)), sea", "bl", result), "sky, ((blue hair:1.25)), sea");
  assert.equal(complete("sky，red¦, green", "red", { name: "red_rose", insert_text: "red rose" }), "sky，red rose, green");
  assert.equal(complete("她喜欢蓝发¦，在公园散步。", "蓝发", result), "她喜欢blue hair，在公园散步。");
  assert.equal(complete("Blue ink:blu¦e in the rain.", "blu", {name: "blue_ink", insert_text: "blue ink"}),
    "Blue ink:blue ink in the rain.");
  assert.equal(complete("¦樱花在树上。", "樱花", {name: "cherry_blossoms", zh: "樱花", insert_text: "cherry blossoms"}),
    "cherry blossoms在树上。");
});

test("syntax and explicit selections retain original UTF-16 offsets", () => {
  const escaped = { name: "sakura_(flower)", insert_text: "sakura \\(flower\\)" };
  assert.equal(complete("🌅, (sakura_\\(flo¦wer\\):1.5), sky", "sakura_(flo", escaped), "🌅, (sakura \\(flower\\):1.5), sky");
  for (const source of ['"keep, {{ca¦st}}"', "<lora:blue¦:1.0>", "a {{ca¦st}} here", "(rose:1.¦2)",
    '{"summary":{"caption":"blu¦e"}}', "a,\n ¦"]) {
    const { text, caret } = atCaret(source);
    assert.deepEqual(querySpans(text, caret), [], source);
  }
  const value = "🌸 在 飘落的樱花 中";
  const start = value.indexOf("樱花"), end = start + 2;
  assert.deepEqual(querySpans(value, start, end), [{start, end, query: "樱花"}]);
  const blocked = "ink <lora:tag:1> pen";
  assert.deepEqual(querySpans(blocked, 1, blocked.length), []);
});

test("model spelling and alias acceptance remain local to the matched segment", () => {
  assert.equal(complete("@some¦, glowing", "@some", {name: "some_artist", insert_text: "@some artist"}),
    "@some artist, glowing");
  assert.equal(complete("The sky is pale azu¦re, as it was.", "pale azu",
    {name: "light_blue", matched: "pale azure", insert_text: "light blue"}), "The sky is light blue, as it was.");
  assert.equal(complete("写下天蓝¦然后离开", "天蓝", {name: "sky_blue", zh: "天蓝", insert_text: "sky_blue"}),
    "写下sky_blue然后离开");
});

test("weight changes affect one tag, existing numeric weights and nested leaves", () => {
  assert.equal(weigh("sky, blue h¦air, trees"), "sky, (blue hair:1.1), trees");
  assert.equal(weigh("(sky, bl¦ue hair:1.5)"), "(sky, (blue hair:1.1):1.5)");
  assert.equal(weigh("sky, ((bl¦ue:1.5)), trees", -1, .25), "sky, ((blue:1.25)), trees");
  assert.equal(weigh("sky, (blue:1.1)¦, trees", -1), "sky, blue, trees");
  assert.equal(weigh("(sky:1.1)¦  drifting clouds", -1), "sky  drifting clouds");
  assert.equal(weigh("sky,  ¦  blue"), null);
  assert.equal(weigh("(sky:1.¦25)", -1, .05), "(sky:1.2)");
  assert.equal(weigh("(sky¦)", -1), "sky");
  assert.equal(weigh("This is a long sentence ab¦out the sky."), null);
  assert.equal(weigh("the {{cas¦t}} here"), null);
  assert.equal(weightEdit("sky   blue", 3, 6, 1, .1, null), null);
  assert.equal(weightEdit("(sky:1.2)", 5, 8, 1, .1, null), null);
  const text = "A clear blue sky overhead.";
  const start = text.indexOf("blue sky"), end = start + 8;
  assert.equal(weightEdit(text, start, end, 1, .25, null).replacement, "(blue sky:1.25)");
});

test("weight capability follows the actual encoder and its registered role", () => {
  const defaults = {model_profile: "anima", clip_type: "stable_diffusion", clip_name: "anima/qwen_3_06b_base.safetensors"};
  assert.ok(compatibleEncoder(defaults, []));
  assert.equal(compatibleEncoder({...defaults, model_profile: "krea2"}, []), false);
  assert.equal(compatibleEncoder({...defaults, clip_type: "moss_image"}, []), false);
  const custom = {...defaults, clip_name: "my/clip.safetensors"};
  assert.equal(compatibleEncoder(custom, []), false);
  const entry = {kind: "clips", name: "my\\clip.safetensors", status: "recognized", roles: ["anima.clip"]};
  assert.ok(compatibleEncoder(custom, [entry]));
  assert.equal(compatibleEncoder(custom, [{...entry, roles: ["moss_image.clip"]}]), false);
  assert.equal(compatibleEncoder(defaults, [{...entry, name: defaults.clip_name, status: "excluded"}]), false);
});
