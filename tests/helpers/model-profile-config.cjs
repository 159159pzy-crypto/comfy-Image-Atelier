const exported = require("../../launcher/manifests/model-profiles.json");

module.exports = function config() {
  return {
    model_profile_version: exported.schemaVersion, default_model_profile: exported.defaultProfile,
    model_profiles: Object.fromEntries(exported.profiles.map(({ id, label }) =>
      [id, { id, label, capabilities: structuredClone(exported.capabilities[id]) }])),
  };
};
