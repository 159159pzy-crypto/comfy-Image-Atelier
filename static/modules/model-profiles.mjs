/**
 * @typedef {{aliases: string[], random: string[], single: string[]}} Capabilities
 * @typedef {{id: string, label: string, capabilities: Capabilities}} Profile
 * @typedef {{model_profile_version: number, default_model_profile: string, model_profiles: Record<string, Profile>}} ProfileConfig
 * @typedef {{model_profile?: unknown, [key: string]: unknown}} Settings
 */

/** @param {string} message */
function invalidProfile(message) {
  return Object.assign(new Error(message), { code: "unknown_model_profile" });
}

/** @param {unknown} values */
function validModes(values) {
  return Array.isArray(values) && values.length > 0 && values.length === new Set(values).size
    && values.every(value => typeof value === "string" && value.trim() === value && value.length > 0);
}

/** The v1 vocabulary comes from /api/config, even if ComfyUI is offline.
 * @param {ProfileConfig} config
 */
export function createProfileDirectory(config) {
  if (config.model_profile_version !== 1) throw invalidProfile("模型档案版本不兼容，请更新工作台。");
  /** @type {Map<string, string>} */
  const aliases = new Map();
  /** @type {Map<string, {random: readonly string[], single: readonly string[]}>} */
  const byId = new Map();
  const choices = [];
  for (const [id, entry] of Object.entries(config.model_profiles)) {
    const capabilities = entry?.capabilities;
    if (entry?.id !== id || !entry.label || !Array.isArray(capabilities?.aliases)
        || !validModes(capabilities.random) || !validModes(capabilities.single)) {
      throw invalidProfile("工作台返回的模型档案缺少必要的创作能力。");
    }
    for (const alias of [id, ...capabilities.aliases]) {
      if (typeof alias !== "string" || !alias || alias.trim().toLowerCase() !== alias || aliases.has(alias)) {
        throw invalidProfile("模型档案标识无效或不唯一。");
      }
      aliases.set(alias, id);
    }
    byId.set(id, { random: Object.freeze([...capabilities.random]), single: Object.freeze([...capabilities.single]) });
    choices.push(Object.freeze({ id, label: entry.label }));
  }
  const fallback = config.default_model_profile;
  if (!byId.has(fallback)) throw invalidProfile("工作台没有提供有效的默认模型档案。");

  /** Only absence of the legacy field allows the default.
   * @param {unknown} [value]
   */
  function resolve(value) {
    if (value === undefined) return fallback;
    const id = typeof value === "string" && aliases.get(value.trim().toLowerCase());
    if (!id) throw invalidProfile("无法识别 model_profile，请检查模型档案或使用与资料匹配的版本。");
    return id;
  }

  /** @param {unknown} profile @param {"random" | "single"} workbench */
  function modes(profile, workbench) {
    const supported = byId.get(resolve(profile))?.[workbench];
    if (!supported) throw invalidProfile("当前档案不支持此工作台。");
    return supported;
  }

  /** A profile with one source ignores the inactive editor's selector.
   * @param {unknown} profile @param {string} [choice]
   */
  function randomMode(profile, choice) {
    const available = modes(profile, "random");
    if (available.length === 1 || choice === undefined) return available[0];
    if (!available.includes(choice)) throw invalidProfile("此模型档案不支持当前随机提示词来源。");
    return choice;
  }

  /** Preserve the original record, including missing fields.
   * @param {{settings?: Settings, bound_resources?: Settings}} record
   * @returns {Settings}
   */
  function historySettings(record) {
    const settings = { ...record.settings };
    const bound = record.bound_resources || {};
    if (Object.hasOwn(settings, "model_profile")) settings.model_profile = resolve(settings.model_profile);
    if (Object.hasOwn(bound, "model_profile")) {
      const profile = resolve(bound.model_profile);
      if (settings.model_profile !== undefined && settings.model_profile !== profile) {
        throw invalidProfile("历史设置与绑定资源的 model_profile 不一致，请检查原始记录。");
      }
      settings.model_profile = profile;
    }
    return settings;
  }
  return { resolve, modes, randomMode, historySettings, choices: Object.freeze(choices) };
}
