import {cleanAxes} from "./pool-directory.mjs";
/**
 * Numeric editor values are separate from the settings sent to the workflow.
 * Only paths supplied by the application can be projected into a settings object.
 * @typedef {Record<string, any>} Fields
 * @typedef {Record<string,string>} Inputs
 * @typedef {{min:number,max:number,integer:boolean}} Rule
 * @typedef {{fields:Record<string,Rule>,defaults:Record<string,Record<string,number>>,alignment:Record<string,number>, baseModes?:Record<string,string>}} Schema
 */

/** @param {Fields} object @param {string} path @returns {any} */
function get(object, path) {
  return path.split(".").reduce((value, key) => value?.[key], object);
}

/** @param {Fields} object @param {string} path @param {unknown} value */
function put(object, path, value) {
  const keys = path.split(".");
  const field = /** @type {string} */ (keys.pop());
  const parent = keys.reduce((obj, key) => obj?.[key], object);
  if (parent && typeof parent === "object") parent[field] = value;
}

const numberText = /^-?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$/;
const customCount = /^random_pool-[0-9a-f]{32}_count$/;
const loraKey = /^loras\.(0|[1-9][0-9]{0,3})\.strength$/;
const samplingFields = new Set(["steps", "cfg", "base_denoise", "seed", "dual.switch_step", "dual.scale", "dual.second_cfg"]);

/** @param {unknown} value */
function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** @param {Schema} schema */
export function createNumericDrafts(schema) {
  // Check parent values before their dependants even when a JSON serializer
  // sorts the schema alphabetically.
  const dependent = /(?:\.switch_step|\.overlap|\.temporal_overlap|^male_count)$/;
  const paths = Object.keys(schema.fields).filter(key => !key.includes("*"))
    .sort((a, b) => Number(dependent.test(a)) - Number(dependent.test(b)));

  /** @param {Fields} entry */
  function check(entry) {
    if (entry.settings) cleanAxes(entry.settings);
    cleanAxes(entry);
    if (!Object.hasOwn(entry, "numericEdits")) return;
    if (isObject(entry.numericEdits)) cleanAxes(entry.numericEdits);
    const edits = entry.numericEdits;
    if (!edits || typeof edits !== "object" || Array.isArray(edits)
        || Object.entries(edits).some(([key, value]) =>
          !(paths.includes(key) || loraKey.test(key) || customCount.test(key)) || typeof value !== "string" || value.length > 128
          || value && (!numberText.test(value) || !Number.isFinite(Number(value))))) {
      throw new Error("草稿数值编辑格式无效");
    }
  }

  /**
   * Mutate only an owned snapshot. Missing paths on an older pipeline must
   * stay missing so the normal migration still knows which defaults to use.
   * @param {Fields} entry @param {string} profile @param {Inputs} [raw]
   * @param {Fields} [previous]
   */
  function prepare(entry, profile, raw = {}, previous = {}) {
    check(entry);
    const s = entry.settings, version = s.pipeline_version ?? (profile === "moss_image" ? 5 : 2);
    const mode = s.base_mode ?? (s.workbench === "single" ? "normal"
      : s.second_sampler?.enabled ? "dual_sampler" : schema.baseModes?.[profile]);
    const modern = schema.defaults[profile] ?? schema.defaults.anima;
    const inherited = schema.defaults[profile + ":legacy"] ?? modern;
    const defaults = version < 5 ? inherited : modern;
    const resizeMethod = profile === "moss_image" ? "bicubic" : "sesqui";
    /** @type {Inputs} */
    const edits = {...entry.numericEdits};
    /** @type {Inputs} */
    const issues = {};
    /** @type {Record<string,number>} */
    const good = {};
    const keys = Array.isArray(s.loras) && s.loras.length
      ? paths.concat(s.loras.map((/** @type {unknown} */ _, /** @type {number} */ i) => "loras." + i + ".strength")) : paths;
    for (const key of keys.concat(Object.keys(s).filter(key => customCount.test(key)))) {
      const seed = key === "seed", lora = key.startsWith("loras.");
      const base = seed ? entry.seed : get(s, key);
      if (base === undefined) continue;
      if (seed && (typeof base === "string" ? base && !numberText.test(base) : typeof base !== "number"))
        throw new Error("草稿种子格式无效");
      if (!seed && typeof base !== "number") continue; // structural errors belong to normalize
      const name = lora ? "loras.*.strength" : customCount.test(key) ? "random_pool-*_count" : key;
      const rule = schema.fields[name];
      let {min, max} = rule;
      const input = raw[key] ?? edits[key] ?? String(base);
      const n = Number(input);
      const alignment = key === "width" || key === "height" ? schema.alignment[profile] ?? 8 : 1;
      // Partial older settings may supply only the size or total steps.
      // Preserve absent keys for migration and check the supplied half of
      // the pair against the value that migration will actually insert.
      if (key === "steps" && mode === "dual_sampler") {
        const single = s.workbench === "single";
        const start = single ? "single.dual.switch_step" : "dual.switch_step";
        if ((single || s.dual != null || profile === "moss_image") && get(s, start) === undefined)
          min = Math.max(min, (inherited[start] ?? 0) + 1);
      }
      if (key.endsWith(".tile_size") || key.endsWith(".temporal_size")) {
        const overlap = key.replace(/tile_size$/, "overlap").replace(/temporal_size$/, "temporal_overlap");
        if (get(s, overlap) === undefined)
          min = Math.max(min, ((defaults[overlap] ?? 0) + 1) * (key.endsWith("encode.tile_size") ? 2 : 1));
      }
      if (key === "upscalers.latent.scale_by") {
        if (version >= 4) max = 8;
        const latent = s.upscalers.latent;
        const method = (s.workbench === "single" ? s.single?.latent?.upscale_method : latent.upscale_method) ?? resizeMethod;
        if ((latent.enabled || s.workbench !== "single" && mode === "dual_sampler" && s.dual == null)
            && method === "sesqui") { min = 1; max = 2; }
      }
      if ((key === "single.dual.scale" || key === "dual.scale" && mode === "dual_sampler" && s.workbench !== "single")
          && (get(s, key.slice(0, -5) + "upscale_method") ?? resizeMethod) === "sesqui") max = 2;
      let reason = "";
      if (input === "") reason = "请补填数值";
      else if (!Number.isFinite(n) || rule.integer && !Number.isSafeInteger(n) || n < min || n > max
          || seed && !/^\d{1,16}$/.test(input)) {
        reason = "请输入 " + min + "–" + max + (rule.integer ? " 的整数" : " 的数值");
      } else if (alignment > 1 && n % alignment) reason = "请输入 " + alignment + " 的整数倍";
      if (key === "male_count" && n + (good.female_count ?? 0) > 5) {
        max = 5 - good.female_count;
        reason = "手填总人数不能超过 5";
      }
      if (key.endsWith(".switch_step") && mode === "dual_sampler"
          && (s.workbench === "single") === key.startsWith("single.")) {
        max = Math.min(max, (good.steps ?? defaults.steps) - 1);
        if (n > max) reason = "第二采样起始步必须小于总步数";
      }
      if (key.endsWith(".overlap") || key.endsWith(".temporal_overlap")) {
        const size = key.replace(/temporal_overlap$/, "temporal_size").replace(/\.overlap$/, ".tile_size");
        const half = key.endsWith("encode.overlap");
        max = Math.min(max, Math.floor((good[size] ?? defaults[size]) / (half ? 2 : 1)) - 1);
        if (n > max) reason = "重叠必须小于" + (half ? "分块大小的一半" : "分块大小");
      }
      let value = n;
      if (reason) {
        edits[key] = input;
        issues[key] = reason;
        const fallback = key === "count" && s.workbench === "single" ? 1 : defaults[name];
        // LoRAs can be reordered. Their own stored strength is authoritative,
        // while the previous occupant of their array index is unrelated.
        value = [lora ? undefined : previous[key], base === "" ? undefined : Number(base), fallback, modern[name], min]
          .find(v => Number.isFinite(v) && v >= min && v <= max && (!rule.integer || Number.isSafeInteger(v))
            && (alignment === 1 || v % alignment === 0)) ?? min;
      } else delete edits[key];
      good[key] = value;
      if (seed) entry.seed = reason ? String(value) : input === String(base) ? base : input;
      else if (value !== base) put(s, key, value);
    }
    if (Object.keys(edits).length) entry.numericEdits = edits;
    else delete entry.numericEdits;
    return {issues, edits, good};
  }

  /** A sampling mode has its own seed and may contain a legacy display-only dual.
   * @param {Fields} value @param {string} profile @param {string} mode
   * @param {Inputs} [raw] @param {Fields} [previous] */
  function sampling(value, profile, mode, raw = {}, previous = {}, version = 5) {
    /** @type {Fields} */
    const settings = {...value, pipeline_version:version, base_mode:mode, dual:value.dual ?? value.dualDisplay};
    /** @type {Fields} */
    const copy = {...value, settings};
    prepare(copy, profile, raw, previous);
    for (const key of ["steps", "cfg", "base_denoise"]) if (key in value) value[key] = settings[key];
    if (value.dualDisplay && value.dual) Object.assign(value.dualDisplay, value.dual);
    if ("seed" in value) value.seed = copy.seed;
    if (copy.numericEdits) value.numericEdits = copy.numericEdits;
    else delete value.numericEdits;
    return value;
  }

  /** Keep the legacy, independently editable profile copies consistent.
   * @param {Fields} entry @param {string} profile */
  function recover(entry, profile) {
    check(entry);
    // Legacy migration fills absent stages from defaults. Check explicit
    // containers first, so a damaged copy cannot be silently replaced.
    const stages = entry.settings.upscalers;
    if (stages !== undefined && (!isObject(stages) || Object.values(stages).some(stage => !isObject(stage))))
      throw new Error("草稿放大参数格式无效");
    for (const [mode, values] of Object.entries(entry.samplingModes ?? {})) {
      if (!isObject(values) || Object.keys(values.numericEdits ?? {}).some(key => !samplingFields.has(key)))
        throw new Error("采样草稿格式无效");
      sampling(values, profile, mode, {}, {}, entry.settings.pipeline_version);
    }
    const editors = entry.profileDrafts;
    for (const [owner, peer] of Object.entries(editors ?? {})) {
      if (!peer || typeof peer !== "object" || !Object.hasOwn(schema.alignment, owner)) continue;
      check(peer);
      const copy = {settings:peer, ...(peer.numericEdits ? {numericEdits:peer.numericEdits} : {})};
      for (const [axis, value] of Object.entries(peer.counts ?? {})) {
        const key = "random_" + axis + "_count";
        if (typeof value !== "number" || !Object.hasOwn(schema.fields, key) && !customCount.test(key)) continue;
        const count = {settings:{[key]:value}};
        const {edits, good} = prepare(count, owner);
        peer.counts[axis] = good[key];
        if (key in edits) (peer.numericEdits ??= {})[key] = edits[key];
      }
      if (peer.sourceSettings && typeof peer.sourceSettings === "object") {
        const nested = prepare({settings:peer.sourceSettings}, owner);
        for (const [key, raw] of Object.entries(nested.edits)) {
          if (get(peer, key) === undefined && (owner !== profile || get(entry.settings, key) === undefined))
            (peer.numericEdits ??= {})[key] ??= raw;
        }
      }
      const {edits} = prepare(copy, owner);
      if (Object.keys(edits).length) peer.numericEdits = {...peer.numericEdits, ...edits};
    }
    const active = editors?.[profile];
    if (active?.numericEdits && entry.settings.workbench !== "single")
      entry.numericEdits = {...active.numericEdits, ...entry.numericEdits};
    return prepare(entry, profile);
  }

  /** Recover only commands whose receipt is still missing. Leave the operation
   * identity, base revision and authored field clocks to the transport.
   * @param {Fields} entry @param {string} profile */
  function recoverPending(entry, profile) {
    if (profile !== "@random") return recover(entry, profile);
    const doc = entry.settings;
    for (const [owner, model] of Object.entries(doc.profiles ?? {})) recover(model, owner);
    for (const [axis, choice] of Object.entries(doc.five ?? {})) {
      const key = "random_" + axis + "_count";
      if (typeof choice.count !== "number" || !Object.hasOwn(schema.fields, key) && !customCount.test(key)) continue;
      const {good, edits} = prepare({settings:{[key]:choice.count}}, "anima");
      choice.count = good[key];
      if (key in edits) choice.numericEdits = {count:edits[key]};
    }
    if (doc.cards) {
      const {edits} = prepare({settings:{krea_cast:doc.cards}}, "krea2");
      if ("krea_cast.people_count" in edits) doc.cards.numericEdits = {people_count:edits["krea_cast.people_count"]};
    }
  }

  /** Apply an explicit correction to an older field without a mounted control.
   * @param {Fields} settings @param {string} key @param {number} value */
  function correct(settings, key, value) {
    if ((paths.includes(key) || customCount.test(key)) && typeof get(settings, key) === "number") put(settings, key, value);
  }
  return {prepare, recover, sampling, recoverPending, correct};
}
