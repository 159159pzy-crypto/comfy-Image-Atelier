/** @typedef {{id:string, name:string, kind?:string}} Definition */
const builtins = ["character", "clothing", "pose", "background"];
const custom = /^pool-[0-9a-f]{32}$/;
export const axes = [...builtins];
/** @type {Definition[]} */
let directory = [];

/** @param {Definition[]} definitions */
export function configureRandomPools(definitions) {
  directory = definitions.filter(row => row.kind === "custom" && custom.test(row.id))
    .map(({id, name}) => ({id, name}));
  axes.splice(builtins.length, Infinity, ...directory.map(row => row.id));
}

/** @param {string} axis */
export function retiredAxis(axis) {
  return axis === "expression" || custom.test(axis) && !axes.includes(axis);
}

/** @param {Record<string,any>} data */
export function cleanAxes(data) {
  for (const key of Object.keys(data)) {
    const match = /^(?:fixed|random)_(expression|pool-[0-9a-f]{32})(?:_count)?$/.exec(key);
    if (match && retiredAxis(match[1])) delete data[key];
  }
  for (const name of ["five", "modes", "pools", "fixed", "counts"]) {
    for (const key of Object.keys(data[name] ?? {})) if (retiredAxis(key)) delete data[name][key];
  }
}

/** @template {Record<string,any>} T
 * @param {T} source
 * @param {boolean} [inPlace]
 * @returns {T}
 */
export function sanitizeRandomSettings(source, inPlace = false) {
  const copy = inPlace ? source : structuredClone(source);
  /** @type {Record<string,any>} */
  const result = copy;
  cleanAxes(result);
  delete result.custom_pools;
  if (result.workbench === "single" || result.model_profile === "krea2" || result.prompt_source === "krea_cards") {
    for (const {id} of directory) {
      delete result["random_" + id];
      delete result["fixed_" + id];
      delete result["random_" + id + "_count"];
      if (result.pools) delete result.pools[id];
    }
    return copy;
  }
  result.custom_pools = structuredClone(directory);
  if (directory.length && result.pools === undefined) {
    const all = builtins.some(id => result["random_" + id] === true);
    result.pools = Object.fromEntries(builtins.map(id => [id, {mode:all ? "all" : "include", ids:[], excluded_ids:[]}]));
  }
  for (const {id} of directory) {
    result["random_" + id] ??= false;
    result["random_" + id + "_count"] ??= 1;
    result["fixed_" + id] ??= "";
    if (result.pools && typeof result.pools === "object") result.pools[id] ??= {mode:"include", ids:[], excluded_ids:[]};
  }
  return copy;
}
