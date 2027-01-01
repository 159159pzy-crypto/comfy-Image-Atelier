/* A single-workbench draft owns exact textarea ranges for the pool cards it used. */
globalThis.SinglePoolText = (() => {
  const fieldIds = ["single_positive_prompt", "singleNegative", "single_prefix", "single_suffix"];
  const fields = new Map();
  const pending = new Map();
  let cursor = null;
  let writing = null;

  function synchronize(field) {
    const state = fields.get(field.id);
    if (state && state.value !== field.value) {
      // A whole-field replacement without an observed edit has no trustworthy offsets.
      fields.delete(field.id);
      return null;
    }
    return state;
  }

  function readyFields() {
    for (const fieldId of fields.keys()) {
      const field = document.getElementById(fieldId);
      if (field) synchronize(field);
      else fields.delete(fieldId);
    }
    return fields;
  }

  function sameItem(piece, source, section, id) {
    return piece.source === source && piece.section === section && piece.id === String(id);
  }

  function findItem(source, section, id) {
    for (const [fieldId, state] of readyFields()) {
      const piece = state.pieces.find(item => sameItem(item, source, section, id));
      if (piece) return { field: document.getElementById(fieldId), state, piece };
    }
    return null;
  }

  function ids(source, section) {
    const result = [];
    for (const state of readyFields().values()) {
      for (const piece of state.pieces) {
        if (piece.source === source && piece.section === section) result.push(piece.id);
      }
    }
    return result;
  }

  function captureTarget() {
    const recent = singleWorkbenchState.promptTarget;
    const field = recent && fieldIds.includes(recent.id) ? recent : document.getElementById(fieldIds[0]);
    if (!field) return;
    readyFields();
    cursor = { field, position: recent === field ? field.selectionEnd : field.value.length };
  }

  function endOf(piece) { return piece.start + piece.text.length; }

  function keepNeighbourSeparators(pieces, matches) {
    for (const [index, piece] of pieces.entries()) {
      if (!piece.id || !matches(piece)) continue;
      const left = pieces[index - 1], right = pieces[index + 1];
      if (left && !left.id && endOf(left) === piece.start) left.nextToEditedText = true;
      if (right && !right.id && endOf(piece) === right.start) right.nextToEditedText = true;
    }
  }

  // Ranges outside a verified edit move with it. Any overlap gives that text back to the user.
  function applyEdit(field, state, start, end, size) {
    const delta = size - (end - start);
    state.pieces = state.pieces.filter(piece => {
      if (endOf(piece) <= start) return true;
      if (piece.start < end) return false;
      piece.start += delta;
      return true;
    });
    state.value = field.value;
    if (cursor?.field === field && cursor.position > start) {
      cursor.position = cursor.position <= end ? start + size : cursor.position + delta;
    }
  }

  function editFromInput(event, oldValue, field, selection) {
    if (!selection) return null;
    let { start, end } = selection;
    const type = event.inputType;
    if (!type || type !== selection.type) return null;
    const delta = field.value.length - oldValue.length;
    if (!/^(insert|delete)/.test(type)) return null;
    if (start === end && delta < 0) {
      if (/Backward$/.test(type)) start = end + delta;
      else if (/Forward$/.test(type)) end = start - delta;
      else return null;
    }
    const size = end - start + delta;
    if (start < 0 || end > oldValue.length || size < 0 || (size === 0 && start === end)) return null;
    if (field.value.slice(0, start) !== oldValue.slice(0, start)
      || field.value.slice(start + size) !== oldValue.slice(end)) return null;
    return { start, end, size };
  }

  function bind(field) {
    field.addEventListener("beforeinput", event => {
      if (synchronize(field)) pending.set(field.id, {
        start: field.selectionStart, end: field.selectionEnd, type: event.inputType,
      });
    });
    field.addEventListener("input", event => {
      const selection = pending.get(field.id);
      pending.delete(field.id);
      const state = fields.get(field.id);
      if (!state || writing === field) return;
      const edit = editFromInput(event, state.value, field, selection);
      if (!edit) { fields.delete(field.id); return; }
      keepNeighbourSeparators(state.pieces, piece => endOf(piece) > edit.start && piece.start < edit.end);
      applyEdit(field, state, edit.start, edit.end, edit.size);
      if (!state.pieces.some(piece => piece.id)) fields.delete(field.id);
    });
  }

  function replace(field, state, start, end, text) {
    field.setRangeText(text, start, end, "preserve");
    applyEdit(field, state, start, end, text.length);
  }

  function notify(field) {
    writing = field;
    try { field.dispatchEvent(new Event("input", { bubbles: true })); }
    finally { writing = null; }
    schedulePersist();
  }

  function remove({ field, state, piece }) {
    let start = piece.start, end = endOf(piece);
    const index = state.pieces.indexOf(piece);
    const left = state.pieces[index - 1], right = state.pieces[index + 1];
    const leftGlue = left && !left.id && endOf(left) === start;
    const rightGlue = right && !right.id && right.start === end;
    if (leftGlue) start = left.start;
    if (rightGlue) end = endOf(right);
    // Two consecutive cards share a separator. Keep one when a neighbouring card still needs it.
    if (leftGlue && rightGlue && start > 0 && end < field.value.length) {
      const next = state.pieces[index + 2], previous = state.pieces[index - 2];
      if ((next?.id && next.start === end) || right.nextToEditedText) end = right.start;
      else if ((previous?.id && endOf(previous) === start) || left.nextToEditedText) start = endOf(left);
    }
    replace(field, state, start, end, "");
    if (!state.pieces.some(part => part.id)) fields.delete(field.id);
    notify(field);
  }

  function toggle({ source, section, id, text, separator }) {
    const found = findItem(source, section, id);
    if (found) { remove(found); return false; }
    if (!source || !section || id == null || id === "" || typeof text !== "string" || !text.trim()) return false;
    if (!cursor) captureTarget();
    if (!cursor) return false;
    text = text.replace(/\r\n?/g, "\n");
    separator ??= source === "krea2" ? "\n" : ", ";
    const field = cursor.field, start = Math.min(field.value.length, cursor.position);
    const left = start > 0 && !/[\s,，]/.test(field.value[start - 1]) ? separator : "";
    const right = start < field.value.length && !/[\s,，]/.test(field.value[start]) ? separator : "";
    const state = synchronize(field) || { value: field.value, pieces: [] };
    replace(field, state, start, start, left + text + right);
    const bodyStart = start + left.length;
    if (left) state.pieces.push({ start, text: left });
    state.pieces.push({ start: bodyStart, text, source, section, id: String(id) });
    const bodyEnd = bodyStart + text.length;
    if (right) state.pieces.push({ start: bodyEnd, text: right });
    state.pieces.sort((a, b) => a.start - b.start);
    fields.set(field.id, state);
    cursor.position = bodyEnd;
    field.setSelectionRange(bodyEnd, bodyEnd);
    notify(field);
    return true;
  }

  function reset() { fields.clear(); pending.clear(); cursor = null; }

  function snapshot() {
    const saved = {};
    for (const [fieldId, state] of readyFields()) {
      if (state.pieces.some(piece => piece.id)) saved[fieldId] = state.pieces.map(piece => ({ ...piece }));
    }
    return saved;
  }

  // Text from deleted pools becomes ordinary authored text.
  // Relinquish its adjacent separators too, so removing a surviving neighbour
  // cannot consume punctuation or a line break around the old passage.
  function migrateSaved(saved) {
    if (!saved || typeof saved !== "object" || Array.isArray(saved)) return {};
    const migrated = {};
    for (const [fieldId, pieces] of Object.entries(saved)) {
      if (!fieldIds.includes(fieldId) || !Array.isArray(pieces)) continue;
      const retired = piece => piece?.source === "krea2" && piece.section === "prompt"
        || piece?.source === "anima" && (piece.section === "expression" || globalThis.CustomPools?.retired(piece.section));
      const kept = pieces.filter((piece, index) => {
        if (retired(piece)) return false;
        if (!piece || piece.id !== undefined || typeof piece.text !== "string") return true;
        const left = pieces[index - 1], right = pieces[index + 1];
        return !(retired(left) && typeof left.text === "string" && endOf(left) === piece.start) &&
          !(retired(right) && endOf(piece) === right.start);
      });
      if (kept.some(piece => piece?.id)) migrated[fieldId] = kept;
    }
    return migrated;
  }

  function restore(saved) {
    reset();
    saved = migrateSaved(saved);
    const restoredKeys = new Set();
    for (const fieldId of fieldIds) {
      const field = document.getElementById(fieldId), pieces = saved?.[fieldId];
      if (!field || !Array.isArray(pieces) || !pieces.length) continue;
      const restored = [], localKeys = new Set();
      let previousEnd = 0;
      for (const piece of pieces) {
        if (!Number.isSafeInteger(piece?.start) || piece.start < previousEnd
          || typeof piece.text !== "string" || !piece.text
          || field.value.slice(piece.start, endOf(piece)) !== piece.text) break;
        const item = { start: piece.start, text: piece.text };
        if (piece.id === undefined) {
          if (![", ", "\n"].includes(piece.text)) break;
          if (piece.nextToEditedText === true) item.nextToEditedText = true;
        } else {
          const key = JSON.stringify([piece.source, piece.section, piece.id]);
          if (![piece.source, piece.section, piece.id].every(value => typeof value === "string" && value.length)
            || localKeys.has(key) || restoredKeys.has(key)) break;
          localKeys.add(key);
          Object.assign(item, { source: piece.source, section: piece.section, id: piece.id });
        }
        restored.push(item);
        previousEnd = endOf(piece);
      }
      if (restored.length === pieces.length && restored.some(piece => piece.id)) {
        fields.set(fieldId, { value: field.value, pieces: restored });
        for (const key of localKeys) restoredKeys.add(key);
      }
    }
  }

  function relinquish(pieces, matches) {
    if (!Array.isArray(pieces) || !pieces.every(piece => piece && typeof piece.text === "string")) return [];
    const copy = pieces.map(piece => ({...piece}));
    keepNeighbourSeparators(copy, matches);
    return copy.filter(piece => !matches(piece));
  }

  function forget(source, section, deleted) {
    const removed = new Set((deleted || []).map(String));
    const matches = piece => piece.source === source && piece.section === section && (deleted === null || removed.has(piece.id));
    for (const [fieldId, state] of readyFields()) {
      state.pieces = relinquish(state.pieces, matches);
      if (!state.pieces.some(piece => piece.id)) fields.delete(fieldId);
    }
    // Shared resource IDs may also be present in an inactive model's saved single draft.
    for (const draft of Object.values(singleWorkbenchState.drafts?.single || {})) {
      for (const [fieldId, pieces] of Object.entries(draft?.poolText || {})) {
        const kept = relinquish(pieces, matches);
        if (kept.some(piece => piece.id)) draft.poolText[fieldId] = kept;
        else delete draft.poolText[fieldId];
      }
    }
    const saved = singleWorkbenchState.drafts?.single?.moss_image;
    const active = typeof mossEditor === "undefined" ? null : mossEditor;
    for (const version of [saved?.previousLayout, active?.previous, saved?.layoutUndo, active?.layoutUndo]) {
      if (!version?.pieces) continue;
      const kept = relinquish(version.pieces, matches);
      if (kept.some(piece => piece.id)) version.pieces = kept;
      else delete version.pieces;
    }
  }

  // A layout owns the ranges of its caption, never those of the shared
  // affixes. A card moved into another field stays owned by that field.
  function restoreCaption(pieces) {
    const saved = snapshot();
    delete saved.single_positive_prompt;
    const occupied = Object.values(saved).flat().filter(piece => piece.id);
    saved.single_positive_prompt = relinquish(pieces, piece => piece.id && occupied.some(other =>
      sameItem(other, piece.source, piece.section, piece.id)));
    restore(saved);
  }

  return { captureTarget, toggle, has: (source, section, id) => Boolean(findItem(source, section, id)), restoreCaption,
    ids, bind, changed: synchronize, reset, snapshot, restore, forget, migrateSaved };
})();
