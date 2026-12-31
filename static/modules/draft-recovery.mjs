/**
 * The browser's original bytes are the last confirmed local revision. Neither
 * validation responses nor rendering a fallback confirm a new revision.
 * @typedef {"random" | "single"} Workbench
 * @typedef {Record<string, unknown>} Fields
 * @typedef {Fields & {settings: Fields}} Draft
 * @typedef {Record<Workbench, Record<string, Draft>>} Drafts
 * @typedef {{mode: Workbench, profile: string, drafts: Fields, savedAt?: string, singleDatabase?: string, randomDatabase?: string}} Saved
 * @typedef {{read: () => string|null, write: (value: string) => void, remove: () => void}} DraftIO
 */

/** @param {unknown} value @returns {value is Fields} */
function fields(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** @param {unknown} error */
function reason(error) {
  return fields(error) && typeof error.message === "string" ? error.message : String(error);
}

/**
 * Reading the current key precedes reading any legacy key. A corrupt current
 * envelope is distinguishable from a missing one even when both need fallback.
 * @param {DraftIO} io
 */
export function openDraftSource(io) {
  /** @type {string|null} */
  let revision = null;
  /** @type {Saved|null} */
  let saved = null;
  let issue = "";
  try {
    revision = io.read();
    if (revision !== null) {
      /** @type {unknown} */
      const data = JSON.parse(revision);
      if (!fields(data) || data.version !== 1 || !fields(data.drafts)) {
        throw new Error("工作台草稿格式无效");
      }
      if ((data.mode !== "single" && data.mode !== "random") || typeof data.profile !== "string") {
        issue = "草稿的工作台或档案无法识别";
      }
      saved = {
        mode: data.mode === "single" ? "single" : "random",
        profile: typeof data.profile === "string" ? data.profile : "",
        drafts: data.drafts,
        savedAt: typeof data.savedAt === "string" ? data.savedAt : undefined,
        ...(typeof data.singleDatabase === "string" ? {singleDatabase: data.singleDatabase} : {}),
        ...(typeof data.randomDatabase === "string" ? {randomDatabase: data.randomDatabase} : {}),
      };
    }
  } catch (error) {
    issue = reason(error);
  }

  function checkRevision() {
    if (io.read() !== revision) throw new Error("其他窗口已修改草稿，本窗口的编辑尚未保存");
  }

  return {
    saved, issue,
    /** @param {string} value */
    save(value) {
      if (issue) throw new Error(issue);
      checkRevision();
      io.write(value);
      revision = value;
    },
    clear() {
      checkRevision();
      io.remove();
      revision = null;
    },
  };
}

/**
 * Resolve all keys before consuming any values. Two aliases for one profile
 * leave no unambiguous winner, regardless of insertion or response order.
 * @param {Fields} group
 * @param {(name: string) => string} profileId
 * @param {string[]} issues
 * @param {string} label
 */
function profileSlots(group, profileId, issues, label) {
  /** @type {Map<string, {name: string, value: unknown}>} */
  const slots = new Map();
  const seen = new Set();
  for (const [name, value] of Object.entries(group)) {
    try {
      const profile = profileId(name);
      if (!profile || Object.hasOwn(Object.prototype, profile)) throw new Error("档案标识无效");
      if (seen.has(profile)) {
        slots.delete(profile);
        throw new Error("档案标识重复");
      }
      seen.add(profile);
      slots.set(profile, { name, value });
    } catch (error) {
      issues.push(`${label} ${name} · ${reason(error)}`);
    }
  }
  return slots;
}

/**
 * Legacy v4 and current workbench drafts both carry editor-only profile
 * snapshots. Verify their explicit identities before a slot key can replace
 * them or feed foreign fixed text into an otherwise valid draft.
 * @param {unknown} group
 * @param {(name: string) => string} profileId
 * @param {string[]} issues
 * @param {string} [label]
 */
export function restoreEditorProfiles(group, profileId, issues, label = "旧版档案") {
  /** @type {Record<string, Fields>} */
  const profiles = {};
  if (group === undefined) return profiles;
  if (!fields(group)) {
    issues.push(`${label}格式无效`);
    return profiles;
  }
  for (const [profile, { name, value }] of profileSlots(group, profileId, issues, label)) {
    try {
      if (!fields(value)) throw new Error("档案编辑状态无效");
      for (const source of [value, value.sourceSettings]) {
        if (source == null) continue;
        if (!fields(source)) throw new Error("档案参数格式无效");
        if (Object.hasOwn(source, "model_profile") &&
            (typeof source.model_profile !== "string" || profileId(source.model_profile) !== profile)) {
          throw new Error("model_profile 与保存位置不符");
        }
      }
      profiles[profile] = value;
    } catch (error) {
      issues.push(`${label} ${name} · ${reason(error)}`);
    }
  }
  return profiles;
}

/**
 * Recover each slot independently into a new map. Do not let an unavailable
 * profile or an invalid inactive draft invalidate all the other settings.
 * @param {Fields} source
 * @param {{profileId: (name: string) => string, migrate: (value: Fields) => Fields,
 *   recoverNumbers?: (entry:Fields, profile:string) => void,
 *   normalize: (settings: Fields) => Promise<Fields>}} operations
 */
export async function restoreDrafts(source, { profileId, migrate, normalize, recoverNumbers }) {
  /** @type {Drafts} */
  const drafts = { random: {}, single: {} };
  // Normalization fills in empty pools. Only an explicitly authored empty
  // selection is evidence of a clear during the first shared import.
  /** @type {Record<string,Fields>} */
  const randomSources = {};
  /** @type {string[]} */
  const issues = [];
  /** @type {Promise<void>[]} */
  const pending = [];
  if (Object.keys(source).some(name => name !== "random" && name !== "single")) {
    issues.push("存在无法识别的工作台草稿");
  }
  for (const mode of /** @type {const} */ (["random", "single"])) {
    const group = source[mode];
    const label = mode === "random" ? "随机" : "单图";
    if (!fields(group)) {
      issues.push(`${label}草稿格式无效`);
      continue;
    }
    for (const [profile, { name, value }] of profileSlots(group, profileId, issues, label)) {
      pending.push((async () => {
        try {
          if (!fields(value) || !fields(value.settings)) throw new Error("工作台参数缺失");
          const entry = { ...migrate(value) };
          if (!fields(entry.settings)) throw new Error("草稿迁移失败");
          if (fields(entry.profileDrafts)) {
            entry.profileDrafts = restoreEditorProfiles(entry.profileDrafts, profileId, issues, `${label} ${name} 编辑档案`);
          }
          recoverNumbers?.(entry, profile);
          if (fields(entry.profileDrafts)) {
            const editors = entry.profileDrafts;
            for (const peer of Object.keys(editors)) {
              if (peer === profile) continue;
              try {
                validateEditorFields({profileDrafts: editors}, peer);
              } catch (error) {
                issues.push(`${label} ${name} 编辑档案 ${peer} · ${reason(error)}`);
                delete editors[peer];
              }
            }
            entry.profileDrafts = editors;
          }
          validateEditorFields(entry, profile);
          const settings = await normalize({ model_profile: profile, workbench: mode, ...entry.settings });
          if ((settings.model_profile !== undefined && settings.model_profile !== profile)
            || (settings.workbench !== undefined && settings.workbench !== mode)) {
            throw new Error("草稿与保存位置的档案或工作台不符");
          }
          drafts[mode][profile] = { ...entry, settings };
          if (mode === "random") randomSources[profile] = entry.settings;
        } catch (error) {
          issues.push(`${label} ${name} · ${reason(error)}`);
        }
      })());
    }
  }
  await Promise.all(pending);
  return { drafts, randomSources, issues };
}

/**
 * Inactive fixed text, pool selections and sampler drafts are not sent to the
 * normalization endpoint. Invalid editor-only fields must not break a later
 * switch or be replaced on pagehide.
 * @param {Fields} entry
 * @param {string} profile
 */
function validateEditorFields(entry, profile) {
  for (const key of ["profileDrafts", "samplingModes", "manualPromptPreviews"]) {
    if (entry[key] != null && !fields(entry[key])) throw new Error("编辑状态格式无效");
  }
  if (entry.seedMode !== undefined && entry.seedMode !== "random" && entry.seedMode !== "fixed"
    || entry.seed !== undefined && !/^\d{0,16}$/.test(String(entry.seed))
    || entry.promptSeed !== undefined && !/^\d{1,10}$/.test(String(entry.promptSeed))) {
    throw new Error("草稿种子格式无效");
  }
  if (!fields(entry.profileDrafts)) return;
  const editor = entry.profileDrafts[profile];
  if (editor == null) return;
  if (!fields(editor)) throw new Error("档案编辑状态无效");
  for (const key of ["modes", "counts", "fixed", "pools", "krea_cast"]) {
    if (editor[key] != null && !fields(editor[key])) throw new Error("搭配格式无效");
  }
  /** @param {unknown} value */
  const badMode = value => value !== "pool" && value !== "fixed" && value !== "off";
  if (fields(editor.fixed) && Object.values(editor.fixed).some(text => typeof text !== "string")
    || fields(editor.modes) && Object.values(editor.modes).some(badMode)
    || fields(editor.counts) && Object.values(editor.counts).some(count => !Number.isInteger(Number(count)))) {
    throw new Error("搭配档位、抽取数或固定词无效");
  }
  const cast = editor.krea_cast;
  if (fields(cast)) {
    if (cast.version !== undefined && cast.version !== 1 && cast.version !== 2
      || cast.outfit_mode !== undefined && cast.outfit_mode !== "pool" && cast.outfit_mode !== "original"
      || cast.wardrobe_mode !== undefined && (cast.strip_character_clothing !== undefined
          || !["partial", "replace", "overlay"].some(mode => mode === cast.wardrobe_mode))
      || cast.strip_character_clothing !== undefined && typeof cast.strip_character_clothing !== "boolean"
      || cast.motif_composition_fixed !== undefined && typeof cast.motif_composition_fixed !== "string")
      throw new Error("三卡换装或母题组合正文格式无效");
    for (const name of ["character", "clothing", "motif"]) {
      const mode = cast[name + "_mode"], fixed = cast[name + "_fixed"];
      if (mode !== undefined && badMode(mode) || fixed !== undefined && typeof fixed !== "string")
        throw new Error("三卡模式或固定词无效");
    }
  }
  const selections = [
    ...Object.values(fields(editor.pools) ? editor.pools : {}),
    ...Object.entries(fields(editor.krea_cast) ? editor.krea_cast : {})
      .filter(([key]) => key.endsWith("_pool")).map(([, value]) => value),
  ];
  for (const selection of selections) {
    if (selection == null) continue;
    if (!fields(selection) || selection.mode != null && selection.mode !== "include" && selection.mode !== "all"
      || [selection.ids, selection.excluded_ids].some(ids => ids != null &&
        (!Array.isArray(ids) || ids.some(id => typeof id !== "string" || !id)))) {
      throw new Error("词池选择格式无效");
    }
  }
}
