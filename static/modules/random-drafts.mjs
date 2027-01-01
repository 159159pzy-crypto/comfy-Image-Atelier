import { createDraftSession } from "./single-drafts.mjs";

/**
 * Store each set of choices once. The old browser and the DOM still consume
 * per-profile projections, but never choose the owner of a shared field.
 * @typedef {Record<string, unknown>} Fields
 * @typedef {import("./single-drafts.mjs").Entry} Entry
 * @typedef {import("./single-drafts.mjs").Origin} Origin
 * @typedef {{mode: string, fixed: string, count: number, pool: Fields, numericEdits?:Fields}} Choice
 * @typedef {Record<string,Choice>} Five
 * @typedef {Entry & {settings: {workbench:"random",version:1, profiles?:Record<string,Entry>, five?:Five, cards?:Fields}}} Document
 * @typedef {Record<string,Entry>} Slots
 */

import {axes, cleanAxes, retiredAxis, sanitizeRandomSettings} from "./pool-directory.mjs";
export {configureRandomPools, sanitizeRandomSettings} from "./pool-directory.mjs";

/** @type {(()=>Promise<boolean>)|undefined} */
let pendingNotice;
export async function consumePoolNotice() {
  return pendingNotice ? pendingNotice() : false;
}
const profiles = ["anima", "krea2", "moss_image"];

/** @param {unknown} value @returns {value is Fields} */
function fields(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** @param {unknown} value @returns {Fields} */
function object(value) {
  return fields(value) ? value : {};
}

/** @param {unknown} value */
function canonical(value) {
  return JSON.stringify(value, (_, part) => fields(part)
    ? Object.fromEntries(Object.entries(part).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0)) : part);
}

/** @returns {Document} */
function blank() {
  return {settings: {version: 1, workbench: "random"}};
}

/** @param {Fields} settings @param {Fields} editor @returns {Five|undefined} */
function fiveOf(settings, editor) {
  const modes = object(editor.modes), fixed = object(editor.fixed), counts = object(editor.counts);
  const pools = object(editor.pools ?? settings.pools);
  // Before pools were stored explicitly, an enabled random axis meant the
  // entire catalog. An authored empty list has always meant an empty list.
  const implicitAll = !editor.pools && !settings.pools && axes.some(axis => settings["random_" + axis] === true);
  const previews = object(editor.promptPreviews);
  /** @type {Five} */
  const result = {};
  for (const axis of axes) {
    const random = "random_" + axis, key = "fixed_" + axis;
    if (![modes, fixed, counts, pools].some(values => Object.hasOwn(values, axis))
      && ![random, key, random + "_count"].some(name => Object.hasOwn(settings, name))) continue;
    const mode = modes[axis] ?? (settings[random] ? "pool" : settings[key] ? "fixed" : "off");
    const shown = fixed[axis] ?? settings[key] ?? "";
    const preview = object(previews[key]);
    const text = shown === preview.display && typeof preview.source === "string" ? preview.source : shown;
    const pool = object(pools[axis]);
    if (typeof text !== "string" || typeof mode !== "string") throw new Error("标签池编辑内容格式无效");
    result[axis] = {mode, fixed: text, count: Number(counts[axis] ?? settings[random + "_count"] ?? 1),
      pool: {mode:implicitAll ? "all" : "include", ids:[], excluded_ids:[], ...structuredClone(pool)}};
  }
  return Object.keys(result).length ? result : undefined;
}

/** @param {Entry} entry @param {string} profile */
function project(entry, profile) {
  const editor = object(object(entry.profileDrafts)[profile]);
  const settings = entry.settings;
  const five = profile !== "krea2" ? fiveOf(settings, editor) : undefined;
  const body = editor.krea_cast ?? settings.krea_cast;
  const cards = profile !== "anima" && fields(body) ? structuredClone(body) : undefined;
  const own = structuredClone(settings);
  cleanAxes(own);
  delete own.custom_pools;
  delete own.pools;
  delete own.krea_cast;
  delete own.single;
  for (const axis of axes) {
    delete own["random_" + axis];
    delete own["random_" + axis + "_count"];
    delete own["fixed_" + axis];
  }
  /** @type {Entry} */
  const model = {settings: {...own, model_profile:profile, workbench:"random"}};
  const edits = {...object(editor.numericEdits), ...object(entry.numericEdits)};
  cleanAxes(edits);
  for (const axis of axes) {
    const key = "random_" + axis + "_count";
    if (five?.[axis] && key in edits) five[axis].numericEdits = {count:edits[key]};
    delete edits[key];
  }
  if (cards && "krea_cast.people_count" in edits) cards.numericEdits = {people_count:edits["krea_cast.people_count"]};
  delete edits["krea_cast.people_count"];
  if (Object.keys(edits).length) model.numericEdits = edits;
  for (const key of ["seedMode", "seed", "promptSeed", "samplingModes"]) {
    if (Object.hasOwn(entry, key)) model[key] = structuredClone(entry[key]);
  }
  return {model, five, cards};
}

/**
 * Primary slots, inactive snapshots and MOSS represent different editor
 * evidence. Absence is ignored, an explicit empty range is a real choice.
 * @param {Slots} slots @param {Origin} origin @param {Record<string,Fields>} [sources]
 */
export function collectRandomLegacy(slots, origin, sources = {}) {
  const doc = blank();
  /** @type {{draft:Document, origin:Origin}[]} */
  const alternatives = [];
  /** @type {Set<string>} */
  const seen = new Set();
  for (const profile of profiles) {
    if (!Object.hasOwn(slots, profile)) continue;
    (doc.settings.profiles ??= {})[profile] = project(slots[profile], profile).model;
  }
  for (const mode of /** @type {const} */ (["five", "cards"])) {
    const label = mode === "five" ? "标签池" : "三卡";
    for (const owner of [mode === "five" ? "anima" : "krea2", "moss_image"]) {
      for (const profile of [owner, ...profiles.filter(id => id !== owner)]) {
        const slot = slots[profile];
        if (!slot) continue;
        const choices = object(slot.profileDrafts)[owner];
        if (owner !== profile && !fields(choices)) continue;
        const source = owner === profile ? {...slot, settings:sources[profile] ?? slot.settings}
          : {settings:object(object(choices).sourceSettings), profileDrafts:{[owner]:choices}};
        const candidate = project(source, owner);
        const value = candidate[mode];
        if (!value) continue;
        const signature = mode + canonical(value);
        if (seen.has(signature)) continue;
        seen.add(signature);
        const alternative = blank();
        const target = doc.settings[mode] ? alternative : doc;
        if (mode === "five") target.settings.five = candidate.five;
        else target.settings.cards = candidate.cards;
        if (target === alternative) {
          const labelSource = owner === profile ? owner : owner + "（" + profile + " 内保存）";
          alternatives.push({draft:alternative, origin:{...origin, source:labelSource + " · " + label}});
        }
      }
    }
  }
  return {primary: doc.settings.profiles ? doc : undefined, alternatives};
}

/**
 * @param {Document} doc @param {string} profile @param {Entry} fallback
 * @param {string} [activeSource] Only explicit profile changes select a MOSS mode.
 * @returns {Entry}
 */
export function randomEntry(doc, profile, fallback, activeSource) {
  const saved = doc.settings.profiles?.[profile];
  const entry = structuredClone(saved ?? fallback);
  const settings = entry.settings = sanitizeRandomSettings(entry.settings);
  if (profile === "moss_image" && activeSource) settings.prompt_source = activeSource;
  const editor = structuredClone(object(object(entry.profileDrafts)[profile]));
  cleanAxes(editor);
  const edits = {...object(entry.numericEdits)};
  cleanAxes(edits);
  const five = profile !== "krea2" && doc.settings.five;
  if (five) {
    const modes = object(editor.modes), counts = object(editor.counts), fixed = object(editor.fixed);
    const pools = object(settings.pools);
    for (const [axis, choice] of Object.entries(five)) {
      if (retiredAxis(axis)) continue;
      modes[axis] = choice.mode;
      counts[axis] = choice.count;
      const keyCount = "random_" + axis + "_count";
      if (choice.numericEdits) edits[keyCount] = choice.numericEdits.count;
      else delete edits[keyCount];
      fixed[axis] = choice.fixed;
      pools[axis] = structuredClone(choice.pool);
      const key = "fixed_" + axis;
      settings["random_" + axis] = choice.mode === "pool";
      settings["random_" + axis + "_count"] = choice.count;
      settings[key] = choice.mode === "fixed" ? choice.fixed : "";
    }
    settings.pools = pools;
    Object.assign(editor, {modes, counts, fixed, pools:structuredClone(pools)});
  }
  if (profile !== "anima" && doc.settings.cards) {
    const {numericEdits, ...cards} = doc.settings.cards;
    if (fields(numericEdits)) edits["krea_cast.people_count"] = numericEdits.people_count;
    else delete edits["krea_cast.people_count"];
    editor.krea_cast = structuredClone(cards);
    if (profile === "krea2" || settings.prompt_source === "krea_cards") settings.krea_cast = structuredClone(cards);
    else delete settings.krea_cast;
  }
  // Rule previews are render state, not revisions. Reuse this browser's
  // display only while the authored source still matches the library.
  const cache = object(object(fallback.profileDrafts)[profile]).promptPreviews;
  const previews = Object.entries(object(cache)).filter(([key, preview]) => {
    const authored = key.startsWith("fixed_") ? object(editor.fixed)[key.slice(6)] : settings[key];
    return fields(preview) && typeof preview.source === "string" && preview.source === authored;
  });
  delete editor.promptPreviews;
  if (previews.length) editor.promptPreviews = structuredClone(Object.fromEntries(previews));
  if (Object.keys(edits).length) entry.numericEdits = edits;
  else delete entry.numericEdits;
  entry.profileDrafts = {[profile]:editor};
  return entry;
}

/** @param {Slots} slots @param {Record<string,Fields>} [sources] */
function slotsOwner(slots, sources = {}) {
  for (const owner of ["anima", "moss_image"]) {
    for (const profile of [owner, ...profiles.filter(id => id !== owner)]) {
      const slot = slots[profile];
      if (!slot) continue;
      const editor = object(object(slot.profileDrafts)[owner]);
      const settings = owner === profile ? sources[profile] ?? slot.settings : object(editor.sourceSettings);
      const mode = object(editor.modes).expression;
      if (mode !== undefined) return mode === "pool" || mode === "fixed";
      if (settings.random_expression || settings.fixed_expression) return true;
      if (fiveOf(settings, editor)) return false;
    }
  }
  return false;
}

/**
 * Keep controls rendered by a switch or resource refresh out of the edit
 * stream. Only scopes the user actually changes join the next command.
 * @param {Omit<import("./single-drafts.mjs").Dependencies,"profile">} dependencies
 */
export function createRandomDraft(dependencies) {
  const transport = createDraftSession({...dependencies, profile:"@random"});
  let doc = blank();
  /** @type {{profile:string, state:ReturnType<typeof project>}|undefined} */
  let visible;
  /** @param {Slots} legacy @param {Origin} origin @param {Record<string,Fields>} [sources] */
  async function open(legacy, origin, sources) {
    const {primary, alternatives} = collectRandomLegacy(legacy, origin, sources);
    doc = primary ?? blank();
    const owner = slotsOwner(legacy, sources);
    const remote = await transport.open(primary, owner ? {...origin, retiredExpression:true} : origin, alternatives);
    pendingNotice = async () => {
      const head = transport.head;
      if (!head?.pool_notice) return false;
      const response = await dependencies.request("/api/drafts/random/pool-notice", {
        method:"POST", body:JSON.stringify({database_id:head.database_id}), signal:AbortSignal.timeout(8000),
      });
      return object(response).show === true;
    };
    doc = /** @type {Document} */ (remote ?? blank());
    return doc;
  }
  /** @param {string} profile @param {Entry} entry */
  function baseline(profile, entry) {
    visible = {profile, state:project(entry, profile)};
    transport.baseline(doc);
  }
  /** @param {string} profile @param {Entry} entry @param {boolean} [replace] @param {import("./single-drafts.mjs").EditTime} [time] */
  function edit(profile, entry, replace = false, time) {
    if (!visible || visible.profile !== profile) return;
    const current = project(entry, profile);
    const prior = visible.state;
    cleanAxes(doc.settings);
    cleanAxes(prior);
    // Newly displayed empty controls are defaults, not an edit in this tab.
    for (const [axis, choice] of Object.entries(current.five ?? {})) {
      if (prior.five && !prior.five[axis] && axis.startsWith("pool-"))
        prior.five[axis] = {mode:"off", fixed:"", count:1, pool:{mode:"include",ids:[],excluded_ids:[]}};
    }
    const before = structuredClone(doc), next = structuredClone(doc);
    const mode = profile === "krea2" || profile === "moss_image" && entry.settings.prompt_source === "krea_cards"
      ? "cards" : "five";
    let changed = false;
    if (replace || canonical(prior.model) !== canonical(current.model)) {
      (before.settings.profiles ??= {})[profile] = prior.model;
      (next.settings.profiles ??= {})[profile] = current.model;
      changed = true;
    }
    if (current.five && (replace ? mode === "five" : canonical(prior.five) !== canonical(current.five))) {
      if (prior.five) before.settings.five = prior.five;
      next.settings.five = current.five;
      changed = true;
    }
    if (current.cards && (replace ? mode === "cards" : canonical(prior.cards) !== canonical(current.cards))) {
      if (prior.cards) before.settings.cards = prior.cards;
      next.settings.cards = current.cards;
      changed = true;
    }
    visible = {profile, state:current};
    if (!changed) return;
    submit(before, next, replace ? profile : undefined, time);
  }
  /** @param {Document} before @param {Document} next @param {string} [target] @param {import("./single-drafts.mjs").EditTime} [time] */
  function submit(before, next, target, time) {
    doc = next;
    transport.baseline(before);
    transport.edit(doc, Boolean(target), target, time);
  }
  /**
   * Only an explicit deletion, never an incomplete catalog or filter, removes
   * an ID from both ranges. Other open tabs mirror it without re-submitting.
   * @param {string} section @param {string[]} ids @param {boolean} authored
   */
  function removeCandidates(section, ids, authored) {
    if (!ids.length) return;
    const removed = new Set(ids);
    /** @param {{five?:Five, cards?:Fields}} state */
    function prune(state) {
      for (const selection of [state.five?.[section]?.pool, state.cards?.[section + "_pool"]]) {
        if (!fields(selection)) continue;
        for (const key of ["ids", "excluded_ids"]) {
          const values = selection[key];
          if (Array.isArray(values)) selection[key] = values.filter(id => !removed.has(id));
        }
      }
    }
    if (visible) {
      visible.state = structuredClone(visible.state);
      prune(visible.state);
    }
    const next = structuredClone(doc);
    prune(next.settings);
    if (canonical(next) === canonical(doc)) return;
    if (authored) submit(doc, next);
    else doc = next;
  }
  function adopt() {
    doc = /** @type {Document} */ (transport.adopt() ?? blank());
    visible = undefined;
    return doc;
  }
  return {open, baseline, edit, removeCandidates, adopt, retry: transport.retry, transport,
    /** @param {string} profile @param {Entry} entry */
    differs(profile, entry) { return visible?.profile === profile && canonical(visible.state) !== canonical(project(entry, profile)); },
    /** @param {string} profile @param {Entry} fallback @param {string} [source] */
    entry(profile, fallback, source) { return randomEntry(doc, profile, fallback, source); },
    /** @param {string} profile */
    hasProfile(profile) { return Boolean(doc.settings.profiles?.[profile]); },
    get document() { cleanAxes(doc.settings); return doc; }};
}
