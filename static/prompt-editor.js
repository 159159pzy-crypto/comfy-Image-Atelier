/* Offset-based editing of the original input. The dictionary is queried only for
 * the text at the caret. Returned offsets always use DOM UTF-16 coordinates. */
(() => {
  "use strict";
  const pairs = { "(": ")", "[": "]", "{": "}" };
  const quotes = { '"': '"', "'": "'", "“": "”", "‘": "’", "「": "」", "『": "』" };
  const chinese = /\p{Script=Han}/u;
  const segmenter = typeof Intl.Segmenter === "function" ? new Intl.Segmenter("zh", { granularity: "word" }) : null;

  function formatTagCount(result) {
    const value = BigInt(result.count_exact ?? result.count);
    const full = value.toLocaleString("zh-CN");
    if (value < 1000n) return { compact: String(value), full };
    // 999,950 rounds up to 1M at one decimal place.
    const millions = value >= 999_950n;
    const unit = millions ? 1_000_000n : 1000n;
    const tenths = (value * 10n + unit / 2n) / unit;
    const decimal = tenths % 10n;
    const compact = String(tenths / 10n) + (decimal ? "." + decimal : "") + (millions ? "M" : "K");
    return { compact, full };
  }

  function trimSpan(text, start, end) {
    while (start < end && /\s/u.test(text[start])) start++;
    while (end > start && /\s/u.test(text[end - 1])) end--;
    return { start, end };
  }

  function findLeaf(text, caret, selectionEnd = caret, includeWeight = false, quoted = false) {
    // A MOSS layout can arrive in a normal text field through image metadata.
    if (/^\s*\\?\{\s*"[^"\n]*"\s*:/u.test(text)) return null;
    const stack = [];
    let start = 0, found = null, afterGroup = null;
    function finish(end) {
      if (caret < start || selectionEnd > end) return null;
      const span = trimSpan(text, start, end);
      if (span.start === span.end || caret < span.start || selectionEnd > span.end) return null;
      return { ...span, group: stack.at(-1) };
    }
    for (let i = 0; i < text.length; i++) {
      const char = text[i];
      if (char === "\\") { i++; continue; }
      let protectedEnd = -1;
      const closeQuote = quotes[char];
      if (closeQuote && !(char === "'" && /[\p{L}\p{N}_]/u.test(text[i - 1] || ""))) {
        let j = i + 1;
        for (; j < text.length; j++) {
          if (text[j] === "\\") j++;
          else if (text[j] === closeQuote && !(closeQuote === "'" && /[\p{L}\p{N}]/u.test(text[j + 1] || "") && /[\p{L}\p{N}]/u.test(text[j - 1]))) break;
        }
        if (caret >= i + 1 && selectionEnd <= j) {
          const offset = i + 1;
          const inner = findLeaf(text.slice(offset, j), caret - offset, selectionEnd - offset, false, true);
          return inner ? { start: offset + inner.start, end: offset + inner.end, quoted: true } : null;
        }
        protectedEnd = Math.min(j + 1, text.length);
      }
      if (text.startsWith("{{", i)) {
        const end = text.indexOf("}}", i + 2);
        protectedEnd = end < 0 ? text.length : end + 2;
      }
      if (char === "<" && /^<[\w-]+:/u.test(text.slice(i, i + 32))) {
        const end = text.indexOf(">", i + 1);
        protectedEnd = end < 0 ? text.length : end + 1;
      }
      if (protectedEnd > i) {
        found ??= finish(i);
        start = protectedEnd; i = protectedEnd - 1; continue;
      }
      const group = stack.at(-1);
      const weight = char === ":" && group?.type === "("
        && text.slice(i + 1).match(/^([+-]?(?:\d+(?:\.\d*)?|\.\d+))(?=\))/u);
      if (weight) {
        found ??= finish(i);
        group.colon = i; group.weight = Number(weight[1]);
        if (includeWeight && caret === selectionEnd && caret >= i && caret <= i + 1 + weight[1].length) afterGroup = group;
        i += weight[1].length;
        start = i + 1; continue;
      }
      if (pairs[char]) {
        found ??= finish(i);
        stack.push({ type: char, open: i, close: -1, colon: -1 });
      } else if (group && pairs[group.type] === char) {
        found ??= finish(i);
        group.close = i; stack.pop();
        if (char === ")" && i + 1 === caret && caret === selectionEnd) afterGroup = group;
      } else if (!quoted && ",，､、\n\r|".includes(char)) {
        found ??= finish(i);
      } else continue;
      start = i + 1;
    }
    found ??= finish(text.length);
    if (found || !afterGroup) return found;
    // Ctrl+Arrow can be repeated with the caret just after an explicitly weighted tag.
    const end = afterGroup.colon < 0 ? afterGroup.close : afterGroup.colon;
    const span = trimSpan(text, afterGroup.open + 1, end);
    if (span.end <= span.start || /(?<!\\)[,，､、\r\n|()[\]{}]/u.test(text.slice(span.start, span.end))) return null;
    return { ...span, group: afterGroup };
  }

  function querySpans(text, caret, end = caret) {
    if (end > caret) {
      const selected = trimSpan(text, caret, end);
      if (selected.start === selected.end) return [];
      caret = selected.start; end = selected.end;
    }
    const leaf = findLeaf(text, caret, end);
    if (!leaf || caret < leaf.start || caret > leaf.end || end > leaf.end) return [];
    const ranges = [];
    function add(start, stop, queryEnd = stop) {
      const query = text.slice(start, queryEnd).trim().replace(/\\([()[\]{},\\])/gu, "$1");
      if (query && query.length <= 128 && !ranges.some(r => r.query === query)) ranges.push({ start, end: stop, query });
    }
    if (caret !== end) {
      const selected = trimSpan(text, caret, end);
      add(selected.start, selected.end); return ranges;
    }
    const leafText = text.slice(leaf.start, leaf.end);
    // Do not absorb neighbouring prose, even when it shares a line or has no spaces.
    const words = [...leafText.matchAll(/[\p{Script=Han}]+|(?:rating:|(?<![\p{L}\p{N}_])[:;])?(?:\\.|(?!\p{Script=Han})[\p{L}\p{N}@_+/\-])+/giu)];
    const index = words.findIndex(word => {
      const start = leaf.start + word.index;
      return caret >= start && caret <= start + word[0].length;
    });
    if (index < 0) return [];
    const word = words[index], wordStart = leaf.start + word.index, wordEnd = wordStart + word[0].length;
    const isChinese = chinese.test(word[0]);
    let queryEnd = caret === wordStart ? wordEnd : caret;
    if (isChinese) {
      if (caret === wordStart) {
        const first = segmenter?.segment(word[0].slice(0, 32)).containing(0)?.segment || Array.from(word[0])[0];
        queryEnd = wordStart + first.length;
      }
      // Large unbroken paragraphs need only a few nearby words. Bound the
      // segmenter input independently of the length of the textarea.
      const offset = Math.max(0, queryEnd - wordStart - 32);
      const local = word[0].slice(offset, queryEnd - wordStart + 16);
      const base = wordStart + offset;
      const pieces = segmenter ? [...segmenter.segment(local)] : [...local.matchAll(/./gu)].map(m => ({segment: m[0], index: m.index}));
      const current = pieces.findLastIndex(piece => base + piece.index < queryEnd);
      if (current < 0) return [];
      for (let item = Math.max(0, current - 2); item <= current; item++)
        add(base + pieces[item].index, queryEnd);
      // Segmentation dictionaries occasionally group an unknown prefix with the actual tag.
      const chars = [...text.slice(base + pieces[current].index, queryEnd)];
      for (let length = Math.min(chars.length - 1, 4); length >= 2; length--)
        add(queryEnd - chars.slice(-length).join("").length, queryEnd);
    } else {
      let first = index;
      while (first > 0 && index - first < 3) {
        const previous = words[first - 1];
        if (chinese.test(previous[0]) || !/^[ \t]+$/u.test(leafText.slice(previous.index + previous[0].length, words[first].index))) break;
        first--;
      }
      for (let item = first; item <= index; item++) add(leaf.start + words[item].index, wordEnd, queryEnd);
    }
    return ranges;
  }

  function weightEdit(text, caret, selectionEnd, direction, step, matchedRange, tagField = false) {
    const leaf = findLeaf(text, caret, selectionEnd, true);
    if (!leaf || leaf.quoted || !(step > 0) || !Number.isFinite(step)) return null;
    const group = leaf.group;
    const body = group && trimSpan(text, group.open + 1, group.colon < 0 ? group.close : group.colon);
    const wrapped = group?.type === "(" && group.close >= 0 && leaf.start === body.start && leaf.end === body.end;
    let target = { start: leaf.start, end: leaf.end };
    if (caret !== selectionEnd) {
      target = trimSpan(text, caret, selectionEnd);
      if (target.end <= target.start) return null;
    }
    else if (!wrapped) {
      const content = text.slice(leaf.start, leaf.end);
      // Unpunctuated compound tags are common even in the hybrid body. For a
      // sentence, restrict a shortcut to a known dictionary span at the caret.
      const shortTag = /^[\p{L}\p{N}@_+-]+(?:[ \t]+[\p{L}\p{N}@_+-]+){0,2}$/u.test(content)
        && !/\p{Script=Han}.{4}/u.test(content);
      if (matchedRange) target = matchedRange;
      else if (!shortTag && !(tagField && !/[.!?。！？]/u.test(content) && !/\s/u.test(content))) return null;
    }
    const adjust = wrapped && target.start === leaf.start && target.end === leaf.end;
    const old = adjust ? group.weight ?? 1.1 : 1;
    const next = Number((old + direction * step).toFixed(6));
    if (!Number.isFinite(next) || next === old) return null;
    const word = text.slice(target.start, target.end);
    const replacement = next === 1 ? word : "(" + word + ":" + next + ")";
    return { start: adjust ? group.open : target.start, end: adjust ? group.close + 1 : target.end, replacement,
      caret: (adjust ? group.open : target.start) + (next === 1 ? 0 : 1) + word.length };
  }

  function matchingRange(text, span, result) {
    const normalize = value => value.toLowerCase().replace(/\\([()[\]{},\\])/gu, "$1").replace(/[_\s]+/gu, " ").trim();
    const names = [result.name, result.matched, result.alias, result.insert_text, result.zh]
      .filter(value => typeof value === "string" && value).map(normalize);
    let end = span.end;
    if (chinese.test(span.query)) {
      // A Chinese segmenter can put neighbouring prose in the same word. Only
      // extend right when those characters are present in this actual match.
      for (const char of text.slice(end, end + 32)) {
        if (!chinese.test(char) || !names.some(name => name.includes(text.slice(span.start, end) + char))) break;
        end += char.length;
      }
      return { ...span, end };
    }
    const nextWords = text.slice(end, end + 128).matchAll(/[ \t]+[\p{L}\p{N}_\-]+/gu);
    for (const next of nextWords) {
      if (span.end + next.index !== end) break;
      const nextEnd = end + next[0].length;
      const phrase = normalize(text.slice(span.start, nextEnd));
      if (!names.some(name => name === phrase || name.startsWith(phrase + " "))) break;
      end = nextEnd;
    }
    return { ...span, end };
  }

  function tagLeafAt(context) {
    if (context.start !== context.end || context.mode === "prose") return null;
    const leaf = findLeaf(context.value, context.start);
    if (!leaf) return null;
    let {start, end} = leaf;
    if (context.mode === "mixed") {
      const group = leaf.group;
      if (group?.type !== "(" || group.colon < 0 || group.close < 0) return null;
      const body = trimSpan(context.value, group.open + 1, group.colon);
      if (body.start !== start || body.end !== end) return null;
    }
    // A quoted comma is part of the authored text. Keep it when choosing a
    // suggestion for one word within the quotation.
    if (leaf.quoted && /[,，､、\r\n|]/u.test(context.value.slice(start, end))) return null;
    if (context.artist) {
      // The artist input also accepts adjacent @names without a comma.
      for (const marker of context.value.slice(start, end).matchAll(/(?<!\\)@/gu)) {
        const at = leaf.start + marker.index;
        if (at <= context.start) start = at;
        else { end = at; break; }
      }
      return trimSpan(context.value, start, end);
    }
    return {start, end};
  }

  function completionRange(context, span, result, leaf) {
    if (context.start !== context.end) return span;
    return leaf || matchingRange(context.value, span, result);
  }

  function compatibleEncoder(settings, catalog) {
    if (settings.model_profile !== "anima" || settings.clip_type !== "stable_diffusion") return false;
    const path = name => String(name || "").replaceAll("\\", "/").toLowerCase();
    const selected = path(settings.clip_name);
    const encoder = catalog?.find(entry => entry.kind === "clips" && path(entry.name) === selected);
    return encoder ? encoder.status === "recognized" && encoder.roles?.includes("anima.clip") === true
      : selected.split("/").at(-1) === "qwen_3_06b_base.safetensors";
  }

  const publicApi = { findLeaf, querySpans, weightEdit, matchingRange, compatibleEncoder, tagLeafAt, completionRange, formatTagCount };
  if (typeof module !== "undefined" && module.exports) module.exports = publicApi;
  if (typeof document === "undefined") return;
  const fieldIds = new Set([
    "single_positive_prompt", "singleNegative", "single_prefix", "single_suffix", "mossCaption", "manual_artist",
    "quality_prompt", "extra_prompt", "negative_prompt", "face_positive_prompt", "face_negative_prompt",
    "customPrompt", "kreaMotifText", "sharedFavoriteText",
    "rewriteSource", "rewriteResult", "reverseResult", "reverseNegative",
  ]);
  // The face processor's separate text path keeps only cond/pooled, dropping
  // Anima's fresh t5xxl_weights. Only the base encoder paths consume weights.
  const weightFields = new Set(["single_positive_prompt", "singleNegative", "single_prefix", "single_suffix",
    "manual_artist", "quality_prompt", "extra_prompt", "negative_prompt"]);
  const byId = id => document.getElementById(id);
  function isField(field) {
    return (field instanceof HTMLTextAreaElement || field instanceof HTMLInputElement)
      && !field.disabled && !field.readOnly && (fieldIds.has(field.id) || Boolean(field.dataset.fixed));
  }
  function contextFor(field) {
    if (!isField(field)) return null;
    const profile = currentProfile();
    const single = singleWorkbenchActive();
    if (profile === "moss_image" && single && (field.id === "single_positive_prompt" || field.id === "mossCaption")) {
      // Regions share one textarea. Equal text and caret positions alone do not identify its owner.
      const region = field.id === "mossCaption" ? mossEditor.items[mossEditor.selected] : null;
      if (field.id === "mossCaption" && !region) return null;
      return { profile, mode: "prose", negative: false, artist: false, mossDescription: true, region };
    }
    if (field.id === "mossCaption") return null;
    const tagResult = field.id === "reverseResult" && promptReverseDraft(profile).source === "tagger";
    const tagPool = !single && (profile === "anima" || profile === "moss_image" && byId("mossPromptSource")?.value === "anima_tags");
    const libraryTag = field.id === "customPrompt" && currentProfile(activeSection) === "anima"
      || field.id === "sharedFavoriteText" && sharedFavoritesState.editor?.profile === "anima";
    if (profile === "moss_image") {
      if (!tagResult && !tagPool) return null;
      if (field.id === "kreaMotifText" || field.dataset.fixed?.startsWith("krea-")) return null;
      if (field.id === "sharedFavoriteText" && sharedFavoritesState.editor?.profile !== "anima") return null;
    }
    let mode = profile === "anima" ? "mixed" : "prose";
    if (tagResult || libraryTag) mode = "tags";
    if (tagPool && (["quality_prompt", "manual_artist"].includes(field.id) || profile === "anima" && field.id === "negative_prompt"
      || field.dataset.fixed && !(profile === "moss_image" && field.dataset.fixed === "character"))) mode = "tags";
    if (tagPool && field.id === "extra_prompt") mode = "mixed";
    return { profile, mode, negative: ["negative_prompt", "singleNegative", "reverseNegative", "face_negative_prompt"].includes(field.id),
      artist: field.id === "manual_artist" };
  }
  function canWeight(field, context) {
    if (!prefs?.weight_shortcuts || context.profile !== "anima" || !(weightFields.has(field.id) || field.dataset.fixed)) return false;
    const settings = readSettings();
    const supported = compatibleEncoder(settings, resources.resource_catalog);
    if (!supported || !context.negative) return Boolean(supported);
    if (settings.workbench !== "single") return !settings.zero_negative;
    return [...singleWorkbenchActivePipelines(settings)].some(pipe =>
      !settings.single[pipe === "secondary" ? "secondary_zero_negative" : "zero_negative"]);
  }

  let active = null, prefs = null, revision = null, pendingSettings = null;
  let timer = 0, sequence = 0, searchController = null, composing = false, editing = false;
  let list = null, mirror = null, rows = [], selected = 0, last = null, shown = null;
  function hide() {
    if (list && !list.hidden) {
      if (list.hidePopover && list.matches(":popover-open")) list.hidePopover();
      list.hidden = true;
    }
    active?.removeAttribute("aria-controls");
    active?.removeAttribute("aria-activedescendant");
    active?.removeAttribute("aria-autocomplete");
    shown = null; rows = []; selected = 0;
  }
  function cancel() {
    sequence++; clearTimeout(timer); searchController?.abort(); searchController = null;
    hide();
  }
  function settings() {
    if (!pendingSettings) pendingSettings = request("/api/prompt-editor/settings", {cache: "no-store"}).then(payload => {
      prefs = payload.settings; revision = payload.revision;
      return prefs;
    }).catch(() => { prefs = null; return null; }).finally(() => { pendingSettings = null; });
    return pendingSettings;
  }
  function same(a, b) {
    return a && b && a.field === b.field && a.value === b.value && a.start === b.start && a.end === b.end
      && a.profile === b.profile && a.mode === b.mode && a.artist === b.artist && a.negative === b.negative
      && a.mossDescription === b.mossDescription && a.region === b.region;
  }
  function snapshot() {
    if (!active || document.activeElement !== active || !active.isConnected || !active.getClientRects().length) return null;
    const context = contextFor(active);
    if (!context) return null;
    return { field: active, value: active.value, start: active.selectionStart, end: active.selectionEnd, ...context };
  }
  function enabled(context) { return context && prefs?.enabled && prefs.models?.[context.profile]; }
  function schedule(force = false) {
    if (editing || composing) return;
    const next = snapshot();
    if (!force && same(next, last)) return;
    cancel(); last = next;
    if (next) timer = setTimeout(() => search(next, sequence), 18);
  }
  async function search(context, token) {
    if (pendingSettings || !prefs) await (pendingSettings || settings());
    if (token !== sequence || !enabled(context)) return;
    const controller = new AbortController(); searchController = controller;
    try {
      const spans = querySpans(context.value, context.start, context.end);
      const leaf = tagLeafAt(context);
      // A phrase and its local suffixes can overlap in prose. Start the bounded
      // lookups together, then prefer the longest span that actually matched.
      const lookups = spans.map(async span => {
        const params = new URLSearchParams({q: span.query, profile: context.profile, negative: context.negative ? "1" : "0", artist: context.artist ? "1" : "0"});
        return request("/api/prompt-editor/search?" + params, { signal: controller.signal, cache: "no-store" }).catch(() => null);
      });
      for (const [index, lookup] of lookups.entries()) {
        const data = await lookup, span = spans[index];
        if (!data) continue;
        if (token !== sequence || !same(context, snapshot())) return;
        if (data.revision !== undefined && revision !== data.revision) {
          await settings();
          if (token === sequence && prefs && revision !== data.revision) { schedule(true); return; }
        }
        if (token !== sequence || !enabled(context) || !same(context, snapshot())) return;
        if (data.results?.length) {
          rows = data.results.slice(0, prefs.max_results).map(result => ({
            result, span: completionRange(context, span, result, leaf),
          }));
          if (rows.length) { shown = context; render(); return; }
        }
      }
    } finally {
      controller.abort();
      if (searchController === controller) searchController = null;
    }
  }

  function position() {
    if (!shown || list.hidden) return;
    if (!same(shown, snapshot())) { cancel(); return; }
    if (!mirror) {
      mirror = document.createElement("div");
      mirror.setAttribute("aria-hidden", "true");
      mirror.style.cssText = "position:fixed;left:-99999px;top:0;visibility:hidden;pointer-events:none;overflow:hidden;box-sizing:border-box";
      document.body.append(mirror);
    }
    const style = getComputedStyle(active);
    for (const prop of ["font", "lineHeight", "letterSpacing", "textIndent", "textTransform", "textAlign", "direction", "tabSize",
      "wordSpacing", "wordBreak", "overflowWrap", "paddingTop", "paddingBottom", "paddingLeft", "paddingRight"]) mirror.style[prop] = style[prop];
    mirror.style.width = active.clientWidth + "px";
    mirror.style.whiteSpace = active.tagName === "INPUT" ? "pre" : "pre-wrap";
    const mark = document.createElement("span");
    mark.textContent = active.value.slice(active.selectionEnd) || "\u200b";
    mirror.replaceChildren(document.createTextNode(active.value.slice(0, active.selectionEnd)), mark);
    const caret = mark.getClientRects()[0] || mark.getBoundingClientRect();
    const origin = mirror.getBoundingClientRect(), field = active.getBoundingClientRect();
    const left = field.left + active.clientLeft + caret.left - origin.left - active.scrollLeft;
    const top = field.top + active.clientTop + caret.top - origin.top - active.scrollTop;
    const below = Math.min(field.bottom, top + (parseFloat(style.lineHeight) || caret.height)) + 4;
    let popupTop = 6, popupBottom = window.innerHeight - 6;
    const actions = active.closest("dialog[open]")?.querySelector(".dialog-actions")?.getBoundingClientRect();
    // The popover sits above the dialog in the top layer, so leave its action row clear.
    if (actions?.height && actions.bottom > popupTop && actions.top < popupBottom) {
      if (field.top >= actions.bottom || actions.top <= popupTop + 4) popupTop = actions.bottom + 4;
      else popupBottom = actions.top - 4;
    }
    list.style.setProperty("--prompt-editor-available-height", Math.max(0, popupBottom - popupTop) + "px");
    const height = list.offsetHeight;
    list.style.left = Math.max(6, Math.min(left, window.innerWidth - list.offsetWidth - 6)) + "px";
    list.style.top = Math.max(popupTop, below + height <= popupBottom ? below : Math.min(top - height - 4, popupBottom - height)) + "px";
  }
  function choose(index, scroll = true) {
    selected = index;
    for (const [i, option] of [...list.children].entries()) option.setAttribute("aria-selected", String(i === selected));
    const option = list.children[selected];
    active.setAttribute("aria-activedescendant", option.id);
    if (scroll) {
      if (option.offsetTop < list.scrollTop) list.scrollTop = option.offsetTop;
      else if (option.offsetTop + option.offsetHeight > list.scrollTop + list.clientHeight) list.scrollTop = option.offsetTop + option.offsetHeight - list.clientHeight;
    }
  }
  function render() {
    if (!list) {
      list = document.createElement("div");
      list.id = "promptEditorSuggestions"; list.className = "prompt-editor-list"; list.hidden = true;
      list.setAttribute("role", "listbox"); list.setAttribute("aria-label", "标签候选");
      if (list.showPopover) list.popover = "manual";
      list.addEventListener("pointerdown", event => event.preventDefault());
      list.addEventListener("click", event => {
        const option = event.target.closest("[role=option]");
        if (option) accept(Number(option.dataset.index));
      });
    }
    const host = active.closest("dialog[open]") || document.body;
    if (list.parentElement !== host) host.append(list);
    list.replaceChildren(...rows.map(({result}, index) => {
      const option = document.createElement("div"), name = document.createElement("span");
      option.id = "promptEditorOption-" + index; option.dataset.index = index; option.className = "prompt-editor-option";
      option.setAttribute("role", "option"); name.textContent = result.name; option.append(name);
      const count = document.createElement("small");
      const { compact, full } = formatTagCount(result);
      count.className = "prompt-editor-count";
      count.textContent = compact;
      count.title = "词典记录使用 " + full + " 次";
      count.setAttribute("aria-hidden", "true");
      option.setAttribute("aria-description", count.title);
      option.append(count);
      if (result.alias) {
        const alias = document.createElement("small"); alias.textContent = "别名 " + result.alias; option.append(alias);
      }
      if (prefs.show_chinese && result.zh) {
        const meaning = document.createElement("small"); meaning.textContent = result.zh; option.append(meaning);
      }
      return option;
    }));
    list.hidden = false;
    if (list.showPopover && !list.matches(":popover-open")) list.showPopover();
    list.scrollTop = 0;
    active.setAttribute("aria-autocomplete", "list"); active.setAttribute("aria-controls", list.id);
    choose(0, false); position();
  }
  function replace(field, start, end, replacement, caret) {
    const expected = field.value.slice(0, start) + replacement + field.value.slice(end);
    if (field.maxLength >= 0 && expected.length > field.maxLength) return false;
    editing = true;
    try {
      cancel(); field.setSelectionRange(start, end);
      // Native text insertion gives Chromium one undo transaction and one bubbling
      // input event. Fall back to the native range setter for other renderers.
      if (!document.execCommand?.("insertText", false, replacement)) {
        field.setRangeText(replacement, start, end, "end");
        field.dispatchEvent(new Event("input", { bubbles: true }));
      }
      if (caret !== undefined) field.setSelectionRange(caret, caret);
      last = snapshot();
      return field.value === expected;
    } finally { editing = false; }
  }
  function accept(index) {
    const row = rows[index], context = shown;
    if (!row || !same(context, snapshot()) || !enabled(context)) { cancel(); return; }
    const {result, span} = row;
    let start = span.start;
    if (context.start === context.end && context.artist && result.insert_text.startsWith("@")) {
      const prefix = context.value.slice(0, start).match(/(?:^|[,，､\r\n])[ \t]*(by[ \t]+)$/iu);
      if (prefix) start -= prefix[1].length;
    }
    const insertion = context.mossDescription ? result.insert_text.replaceAll("_", " ") : result.insert_text;
    if (replace(context.field, start, span.end, insertion)) {
      void request("/api/prompt-editor/accept", {method: "POST", body: JSON.stringify({
        name: result.name, profile: context.profile, negative: context.negative,
      })}).catch(() => {});
    }
  }
  function keyboard(event) {
    if (event.target !== active || !active || composing || event.isComposing || event.keyCode === 229) return;
    if (event.key === "Escape" && !shown) {
      // An in-flight lookup must not reopen a dismissed list. Native Escape
      // still reaches the input and its enclosing dialog.
      cancel(); last = snapshot(); return;
    }
    if (event.ctrlKey && !event.altKey && !event.metaKey && !event.shiftKey && ["ArrowUp", "ArrowDown"].includes(event.key)) {
      const context = snapshot();
      if (!enabled(context) || !canWeight(active, context)) return;
      const range = same(shown, context) ? rows[selected]?.span : tagLeafAt(context);
      const edit = weightEdit(active.value, context.start, context.end, event.key === "ArrowUp" ? 1 : -1,
        prefs.weight_step, range, context.mode === "tags");
      if (!edit) return;
      event.preventDefault(); event.stopImmediatePropagation();
      replace(active, edit.start, edit.end, edit.replacement, edit.caret);
      return;
    }
    if (event.altKey || event.metaKey || event.ctrlKey || event.shiftKey || !same(shown, snapshot())) return;
    if (shown.mossDescription && event.key === "Enter") {
      cancel();
      return; // Let the textarea insert a native line break.
    }
    if (!["ArrowUp", "ArrowDown", "Escape", "Enter", "Tab"].includes(event.key)) return;
    event.preventDefault(); event.stopImmediatePropagation();
    if (event.key === "Escape") { cancel(); last = snapshot(); }
    else if (event.key === "ArrowUp" || event.key === "ArrowDown")
      choose((selected + (event.key === "ArrowUp" ? -1 : 1) + rows.length) % rows.length);
    else accept(selected);
  }
  document.addEventListener("focusin", event => {
    if (!isField(event.target)) return;
    active = event.target; composing = false;
    void settings(); schedule(true);
  });
  document.addEventListener("focusout", event => {
    if (active === event.target) { cancel(); active = null; last = null; composing = false; }
  });
  document.addEventListener("compositionstart", event => {
    if (active === event.target) { composing = true; cancel(); }
  });
  document.addEventListener("compositionend", event => {
    if (active === event.target) { composing = false; schedule(true); }
  });
  document.addEventListener("input", event => { if (active === event.target && !event.isComposing) schedule(); });
  document.addEventListener("selectionchange", () => { if (active) schedule(); });
  document.addEventListener("keyup", event => { if (event.target === active) schedule(); });
  document.addEventListener("click", event => { if (event.target === active) schedule(); });
  document.addEventListener("keydown", keyboard, true);
  document.addEventListener("scroll", event => { if (shown && !list.contains(event.target)) position(); }, true);
  window.addEventListener("resize", () => { if (shown) position(); });
  window.addEventListener("blur", () => { cancel(); last = null; });
  window.addEventListener("focus", () => {
    if (active) { void settings(); schedule(true); }
  });
})();
