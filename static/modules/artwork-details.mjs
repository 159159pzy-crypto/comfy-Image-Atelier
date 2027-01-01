/**
 * Facts are a read-only projection of a saved work, never a draft. Missing
 * properties stay absent. In particular a missing collection is not an empty
 * collection, and empty encoder text must not fall back to an earlier prompt.
 *
 * @typedef {Record<string, unknown>} Fields
 * @typedef {string | number | boolean} Value
 * @typedef {[string, Value]} Row
 */

/** @param {unknown} value @returns {Fields} */
function fields(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? /** @type {Fields} */ (value) : {};
}

/** @param {unknown} value */
function text(value) {
  return typeof value === "string" ? value : undefined;
}

/** @param {unknown} value */
function number(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

/** @param {unknown} value @returns {value is Value} */
function present(value) {
  return typeof value === "boolean" || number(value) !== undefined || Boolean(text(value));
}

/** @param {unknown} values */
function first(values) {
  return fields(Array.isArray(values) ? values[0] : null);
}

/** @param {Fields} selection @param {Fields} settings */
function randomDraw(selection, settings) {
  const cast = first(selection.krea_cast);
  const moss = first(selection.moss_people);
  const anima = first(selection.anima_people);
  const actors = Array.isArray(cast.actors) ? cast.actors : undefined;
  let people;
  if (cast.character_mode === "off") people = "由母题决定";
  else if (actors) people = actors.length + " 人";
  else if (moss.source === "draw" && number(moss.count) != null) people = "抽取 " + moss.count + " 人";
  else if (moss.source === "fixed") people = "固定角色文本";
  else if (moss.source === "none") people = "未抽取角色";
  else if (anima.source === "none") people = "未抽取角色";
  else if (anima.source === "unknown" || anima.source === "fixed") people = text(anima.reason);
  else if ((anima.source === "draw" || anima.source === "manual") && number(anima.count) != null) {
    people = (anima.source === "draw" ? "实抽 " : "手填 ") + anima.count + " 人";
    if (number(anima.female) != null && number(anima.male) != null)
      people += `（${anima.female} 女 / ${anima.male} 男）`;
  }
  else {
    const counts = [];
    if (number(settings.female_count) != null) counts.push(settings.female_count + " 女");
    if (number(settings.male_count) != null) counts.push(settings.male_count + " 男");
    people = counts.join(" / ");
  }

  /** @type {Row[]} */
  const draw = [];
  const motif = fields(cast.motif);
  const title = text(motif.title) || (cast.motif_source_mode === "fixed" ? "固定母题" : cast.motif_source_mode === "off" ? "关闭" : "");
  if (title) draw.push(["母题", title]);
  if (motif.body_field === "composition_text") {
    const version = present(motif.composition_version) ? " · v" + motif.composition_version : "";
    draw.push(["本次正文", "组合正文" + version]);
  } else if (motif.body_field) draw.push(["本次正文", "原始正文"]);
  if (actors?.length && cast.clothing_mode !== "off") {
    const policy = cast.wardrobe_mode ?? (typeof cast.strip_character_clothing === "boolean"
      ? (cast.strip_character_clothing ? "replace" : "overlay") : undefined);
    if (policy === "partial") draw.push(["换装方式", "局部换装"]);
    if (policy === "replace") draw.push(["换装方式", "整套替换"]);
    if (policy === "overlay") draw.push(["换装方式", "叠加"]);
  }
  actors?.forEach((entry, index) => {
    const actor = fields(entry), written = fields(actor.written);
    const character = fields(actor.character), outfit = fields(actor.outfit);
    const name = text(written.character) ?? text(character.text) ?? text(character.title);
    const clothes = written.clothing == null ? text(outfit.text) ?? text(outfit.title)
      : Object.values(fields(written.clothing)).map(text).filter(Boolean).join(" / ");
    const value = [name, clothes].filter(Boolean).join(" · ");
    if (value) draw.push(["第 " + (index + 1) + " 位", value]);
    if (fields(actor.wardrobe).used_clothing === false && cast.clothing_mode !== "off" && !outfit.original) {
      draw.push(["第 " + (index + 1) + " 位服装卡", "本次构图未使用"]);
    }
  });
  if (Array.isArray(cast.trigger_sources)) for (const row of cast.trigger_sources) {
    const word = fields(row), raw = text(word.raw), value = text(word.text);
    if (!raw || !value) continue;
    const who = number(word.actor) != null ? "第 " + word.actor + " 位" : "";
    const label = word.source === "character" ? who + "人物触发词"
      : word.source === "clothing" ? who + "服装触发词"
      : word.source === "lora" ? "LoRA 触发词" : word.source === "manual" ? "手写附加词" : "";
    if (label) draw.push([label, raw === value ? value : raw + " → " + value]);
  }
  if (Array.isArray(cast.warnings)) for (const message of cast.warnings) {
    if (typeof message === "string" && message) draw.push(["装配提示", message]);
  }
  if (!actors) {
    const pools = { character: "角色", clothing: "服装", pose: "姿势", background: "背景", expression: "表情", krea_prompt_pool: "旧提示词池" };
    if (Array.isArray(settings.custom_pools)) for (const raw of settings.custom_pools) {
      const id = text(fields(raw).id), name = text(fields(raw).name);
      if (id && name && /^pool-[a-f0-9]{32}$/.test(id)) Object.assign(pools, { [id]: name });
    }
    for (const [key, label] of Object.entries(pools)) {
      const entries = selection[key];
      if (key.startsWith("pool-") || key === "expression") {
        const fixed = text(settings["fixed_" + key]);
        if (!settings["random_" + key] && fixed) { draw.push([label + "（固定）", fixed]); continue; }
      }
      if (!Array.isArray(entries)) continue;
      const names = entries.map(entry => {
        const item = fields(entry);
        return text(item.title) || text(item.title_zh) || text(item.text) || text(item.prompt) || text(item.id);
      }).filter(Boolean);
      if (names.length || !entries.length) draw.push([label, names.join("、") || "未使用"]);
    }
  }
  return { draw, people, motifBody: text(motif.effective_text) ?? text(motif.text) };
}

/** @param {unknown} value */
function layoutAreas(value) {
  const items = fields(value).items;
  if (!Array.isArray(items)) return undefined;
  return items.map((entry, index) => {
    const item = fields(entry);
    const kind = item.label === "character" ? "人物" : item.label === "object" ? "物体" : item.label === "text" ? "文字" : "";
    /** @type {Row[]} */
    const rows = [];
    if (typeof item.caption === "string") rows.push(["外观描述", item.caption]);
    if (item.label === "text" && typeof item.text === "string") rows.push(["画面原文", item.text]);
    if (Array.isArray(item.bbox) && item.bbox.length === 4 && item.bbox.every(n => number(n) != null)) {
      rows.push(["上、左、下、右", item.bbox.join(", ")]);
    }
    return { title: "第 " + (index + 1) + " 区 " + kind, rows };
  });
}

/**
 * @param {unknown} value
 * @param {unknown} [profiles] Display labels only. No values from editor defaults.
 */
export function artworkFacts(value, profiles) {
  const record = fields(value), settings = fields(record.settings), bound = fields(record.bound_resources);
  const source = settings.workbench ?? record.workbench;
  const isSingle = source === "single";
  const profile = text(bound.model_profile) ?? text(settings.model_profile);
  const label = profile && (text(fields(fields(profiles)[profile]).label) || profile);
  const { draw, people, motifBody } = source === "random" ? randomDraw(fields(record.resolved_selection), settings)
    : { draw: [], people: undefined, motifBody: undefined };
  const single = isSingle ? fields(settings.single) : {};
  const runtime = isSingle ? fields(record.single_runtime) : {};
  const dual = fields(isSingle ? single.dual : settings.dual);
  const basePipeline = isSingle ? text(settings.base_mode === "dual_sampler" ? dual.second_pipeline : single.normal_pipeline) : "primary";
  const encoders = fields(record.prompt_assembly).encoder_inputs;
  /** @param {string | undefined} pipeline @param {"positive" | "negative"} slot */
  const encoded = (pipeline, slot) => {
    if (!pipeline || !Array.isArray(encoders)) return undefined;
    return text(fields(encoders.find(entry => fields(entry).pipeline === pipeline && fields(entry).slot === slot)).text);
  };
  /** @param {string | undefined} name */
  const pipelinePrompt = name => name ? encoded(name, "positive") ?? text(fields(runtime.effective_positive)[name]) : undefined;
  /** @param {string | undefined} name */
  const pipelineNegative = name => encoded(name, "negative") ?? text(runtime.negative) ?? text(record.negative_prompt) ?? text(settings.negative_prompt);
  /** @param {string | undefined} name */
  const zeroFor = name => {
    const value = !isSingle ? settings.zero_negative : name === "primary" ? single.zero_negative : name === "secondary" ? single.secondary_zero_negative : undefined;
    return typeof value === "boolean" ? value : undefined;
  };
  const positive = pipelinePrompt(basePipeline) ?? text(record.positive_prompt) ?? text(record.resolved_prompt) ?? text(runtime.positive);
  const negative = pipelineNegative(basePipeline), zeroNegative = zeroFor(basePipeline);
  const layout = isSingle && profile === "moss_image" ? layoutAreas(settings.moss_layout) : undefined;
  /** @type {Row[]} */
  const basic = [];
  /** @param {string} name @param {unknown} value */
  const add = (name, value) => { if (present(value)) basic.push([name, value]); };
  add("来源", isSingle ? "单图工作台" : source === "random" ? "随机工作台" : text(source));
  add("模型档案", label);
  add("主模型", text(bound.unet) || text(settings.model_name));
  const proof = fields(record.model_load);
  if (proof.status === "verified") {
    add("加载凭据", "已核实本次采样的主模型 · v" + proof.version);
    add("模型 SHA-256", text(proof.sha256));
  } else if (proof.status === "unverified") {
    add("加载凭据", "未核实主模型，无法直接重生成");
  }
  if (present(settings.pipeline_version)) add("工作流版本", "v" + settings.pipeline_version);
  add("生成方式", settings.generation_mode === "img2img" ? "图生图" : settings.generation_mode === "txt2img" ? "文生图" : undefined);
  add("底图模式", settings.base_mode === "dual_sampler" ? "双采样" : settings.base_mode === "normal" ? "普通采样" : undefined);
  add("图像种子", record.sample_seed);
  add("提示词种子", record.prompt_seed);
  if (present(settings.width) && present(settings.height)) add("底图尺寸", settings.width + " × " + settings.height);
  add("最终图片尺寸", "读取中…");
  add("CLIP", text(bound.clip) || text(settings.clip_name));
  add("VAE", text(bound.vae) || text(settings.vae_name));
  add("人物", people);
  if (zeroNegative != null) add("负向条件", zeroNegative ? "置零" : "使用负面提示词");
  const inputId = text(runtime.input_image_id) || text(single.input_image_id);
  if (settings.generation_mode === "img2img" || (profile === "moss_image" && inputId)) {
    add("参考图", inputId);
    add("尺寸适配", new Map([["crop", "填满并裁切"], ["pad", "适应并留边"], ["stretch", "拉伸"]]).get(text(single.resize_mode) || "") ?? single.resize_mode);
  }
  if (profile === "moss_image") {
    add("权重版本", (text(bound.moss_variant) || text(settings.moss_variant))?.toUpperCase());
    add("Spectrum", bound.spectrum_enabled ?? settings.spectrum_enabled);
    add("布局区域", layout?.length);
    if (!isSingle) add("提示词来源", settings.prompt_source === "krea_cards" ? "Krea 三卡" : settings.prompt_source === "anima_tags" ? "Anima 标签池" : text(settings.prompt_source));
  }
  const cards = !isSingle && (profile === "krea2" || profile === "moss_image" && settings.prompt_source === "krea_cards");
  return { basic, isSingle, cards, basePipeline, pipelinePrompt, pipelineNegative, zeroFor, positive, negative, zeroNegative, layout, draw, motifBody };
}
