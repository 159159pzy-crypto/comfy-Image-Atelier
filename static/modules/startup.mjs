export { openDraftSource, restoreDrafts, restoreEditorProfiles } from "./draft-recovery.mjs";
export { createProfileDirectory } from "./model-profiles.mjs";
export { artworkFacts } from "./artwork-details.mjs";
export * as artworkLinks from "./artwork-links.mjs";
export * as artworkEdits from "./artwork-edit.mjs";
export { attachPreviewView } from "./artwork-preview-view.mjs";
export { createSingleDraft } from "./single-drafts.mjs";
export { createRandomDraft } from "./random-drafts.mjs";
export * as layoutVersions from "./layout-versions.mjs";
export { createResourceScans } from "./resource-scans.mjs";

/**
 * Start each part once. A synchronous setup error must not prevent the other
 * reads from starting, and their responses have independent lifetimes.
 * @typedef {"history" | "tasks" | "environment" | "drafts"} Part
 * @param {Record<Part, () => unknown>} parts
 * @param {(part: Part, error: unknown) => void} failed
 */
export async function startWorkbench(parts, failed) {
  /** @type {Part[]} */
  const order = ["history", "tasks", "environment", "drafts"];
  await Promise.all(order.map(async part => {
    try {
      await parts[part]();
    } catch (error) {
      failed(part, error);
    }
  }));
}
