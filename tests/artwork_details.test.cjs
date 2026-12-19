const test = require("node:test");
const assert = require("node:assert/strict");

let artworkFacts;
test("only a recovered load receipt is displayed as proof, independent of saved model selection", () => {
  const record = { settings: { model_name: "same-name" },
    bound_resources: { model_load: { status: "verified", receipt: { sha256: "not-proof" } } } };
  const details = model_load => new Map(artworkFacts({ ...record, model_load }).basic);
  assert.equal(details(undefined).has("加载凭据"), false);
  assert.match(details({ status: "unverified" }).get("加载凭据"), /无法直接重生成/);
  const checked = details({ status: "verified", version: 1, sha256: "a".repeat(64) });
  assert.equal(checked.get("模型 SHA-256"), "a".repeat(64));
  assert.match(checked.get("加载凭据"), /已核实.*v1/);
});
test.before(async () => {
  ({ artworkFacts } = await import("../static/modules/artwork-details.mjs"));
});

test("history facts preserve empty encoder text, exact seeds, off states and recorded resource paths", () => {
  const record = {
    sample_seed: 0, prompt_seed: "9007199254740993",
    positive_prompt: "fallback", negative_prompt: "fallback", resolved_prompt: "older",
    prompt_assembly: { encoder_inputs: [
      { pipeline: "primary", slot: "positive", text: "  line\n<next>  " },
      { pipeline: "primary", slot: "negative", text: "" },
    ] },
    settings: { workbench: "random", model_profile: "moss_image", model_name: "asked",
      moss_variant: "wrong", spectrum_enabled: true, zero_negative: false, prompt_source: "anima_tags" },
    bound_resources: { unet: "actual", clip: "saved clip", vae: "saved vae", moss_variant: "sft", spectrum_enabled: false },
    resolved_selection: { character: [], clothing: [{ title: "red coat" }, { title: "grey vest" }] },
  };
  const before = JSON.stringify(record), data = artworkFacts(record), values = new Map(data.basic);
  assert.equal(data.positive, "  line\n<next>  ");
  assert.equal(data.negative, "");
  assert.equal(data.zeroNegative, false);
  assert.equal(values.get("图像种子"), 0);
  assert.equal(values.get("提示词种子"), "9007199254740993");
  assert.equal(values.get("主模型"), "actual");
  assert.equal(values.get("CLIP"), "saved clip");
  assert.equal(values.get("VAE"), "saved vae");
  assert.equal(values.get("权重版本"), "SFT");
  assert.equal(values.get("Spectrum"), false);
  assert.equal(values.get("提示词来源"), "Anima 标签池");
  assert.deepEqual(data.draw, [["角色", "未使用"], ["服装", "red coat、grey vest"]]);
  assert.equal(JSON.stringify(record), before);
});

test("sparse records never acquire inferred profiles, routes, versions, people or empty collections", () => {
  for (const workbench of ["random", "single"]) {
    const data = artworkFacts({ settings: { workbench, model_profile: "moss_image" } });
    const values = new Map(data.basic);
    for (const key of ["人物", "工作流版本", "权重版本", "Spectrum", "底图尺寸", "提示词种子", "布局区域"]) {
      assert.equal(values.get(key), undefined, key);
    }
    assert.equal(data.zeroNegative, undefined);
    assert.equal(data.positive, undefined);
    assert.equal(data.negative, undefined);
    assert.equal(data.layout, undefined);
    assert.deepEqual(data.draw, []);
    assert.equal(new Map(artworkFacts({ settings: { workbench } }).basic).get("模型档案"), undefined);
  }
});

test("ordered outfits preserve actor and written order including repeated pieces", () => {
  const selection = { krea_cast: [{ actors: [
    { written: { character: "A", clothing: { coat: "red", shoes: "red" } } },
    { character: { title: "B" }, outfit: { text: "grey" } },
  ], motif: { title: "Lake", body_field: "composition_text", effective_text: "At dusk" } }] };
  const data = artworkFacts({ workbench: "random", settings: { model_profile: "krea2" }, resolved_selection: selection });
  assert.deepEqual(data.draw, [["母题", "Lake"], ["本次正文", "组合正文"], ["第 1 位", "A · red / red"], ["第 2 位", "B · grey"]]);
  assert.equal(data.motifBody, "At dusk");
  assert.equal(new Map(data.basic).get("人物"), "2 人");
});

test("cropped wardrobes show only the phrases actually used and explain skipped clothing", () => {
  const actor = {written:{character:"Mira",clothing:{upper:"green coat"}},
    wardrobe:{used_clothing:false, discarded:["black boots"]},outfit:{text:"white shoes"}};
  const selection = { krea_cast:[{actors:[actor], wardrobe_mode:"partial", clothing_mode:"pool"}] };
  const data = artworkFacts({settings:{workbench:"random",model_profile:"moss_image"},resolved_selection:selection});
  assert.deepEqual(data.draw, [["换装方式","局部换装"],["第 1 位","Mira · green coat"],["第 1 位服装卡","本次构图未使用"]]);
});

test("card details show exact recorded trigger sources without consulting live rules", () => {
  const selection = { krea_cast:[{trigger_sources:[
    {source:"character", actor:1, raw:"Mira", text:"Mira"},
    {source:"clothing", actor:2, raw:"Blue_Coat", text:"Navy"},
    {source:"manual", raw:"Blue_Coat", text:"Blue_Coat"},
    {source:"lora", raw:"Blue_Coat", text:"Ink"},
    null, {source:"clothing", raw:"Incomplete"}, {source:"other", text:"Unknown"},
  ]}] };
  const data = artworkFacts({settings:{workbench:"random",model_profile:"krea2"},resolved_selection:selection});
  assert.deepEqual(data.draw, [["第 1 位人物触发词","Mira"],["第 2 位服装触发词","Blue_Coat → Navy"],
    ["手写附加词","Blue_Coat"],["LoRA 触发词","Blue_Coat → Ink"]]);
});

test("MOSS layout uses the historical text and original normalized bounds, including zero and empty arrays", () => {
  const settings = { workbench: "single", model_profile: "moss_image", moss_layout: { items: [
    { label: "text", caption: "title", text: "Cloud\nTea", bbox: [0, 0.1, 0.4, 1] },
    { label: "object", caption: "cup", bbox: [0, 0, 1, 1] },
  ] } };
  const data = artworkFacts({ settings });
  assert.equal(new Map(data.basic).get("布局区域"), 2);
  assert.deepEqual(data.layout[0].rows, [["外观描述", "title"], ["画面原文", "Cloud\nTea"], ["上、左、下、右", "0, 0.1, 0.4, 1"]]);
  assert.deepEqual(data.layout[1].rows, [["外观描述", "cup"], ["上、左、下、右", "0, 0, 1, 1"]]);
  settings.moss_layout.items = [];
  assert.equal(new Map(artworkFacts({ settings }).basic).get("布局区域"), 0);
  assert.equal(artworkFacts({ settings: { ...settings, workbench: "random" } }).layout, undefined);
});

test("Anima history reports only the actual archived count, source and uncertainty", () => {
  const settings = {model_profile:"anima",workbench:"random",female_count:0,male_count:0};
  for (const [detail, expected] of [
    [{source:"draw", count:2, female:2, male:0}, "实抽 2 人（2 女 / 0 男）"],
    [{source:"draw", count:2}, "实抽 2 人"],
    [{source:"manual", count:2, female:0, male:2}, "手填 2 人（0 女 / 2 男）"],
    [{source:"fixed", reason:"固定角色文本未自动补人数"}, "固定角色文本未自动补人数"],
    [{source:"unknown", reason:"标注不足，未自动补人数"}, "标注不足，未自动补人数"],
    [{source:"none"}, "未抽取角色"],
  ]) {
    const result = artworkFacts({settings, resolved_selection:{anima_people:[detail]}});
    assert.equal(new Map(result.basic).get("人物"), expected);
  }
  assert.equal(new Map(artworkFacts({settings}).basic).get("人物"), "0 女 / 0 男");
});
