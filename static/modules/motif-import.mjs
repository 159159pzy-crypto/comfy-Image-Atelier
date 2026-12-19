/** @typedef {{key: string, action: "change"|"clear", before: unknown, after: unknown}} Field */
/** @typedef {{id: string, row: number, title: string, fields: Field[]}} Change */
/** @typedef {{title: string, text: string, composition_text: string, groups: string[], author: string, weight: number, favorite: boolean}} Added */
/** @typedef {{row: number, title: string, reason: string}} Skipped */

/** @type {Record<string, string>} */
const labels = {
  title: "标题", text: "原文", author: "作者", adapted: "改编标记", composition_text: "组合正文",
  composition_version: "组合正文版本", people_min: "最少人数", people_max: "最多人数", aspects: "适用画幅", required_zones: "可用部位",
};

/** @param {unknown} value */
function display(value) {
  if (value === null || value === "") return "（空）";
  if (typeof value === "boolean") return value ? "是" : "否";
  if (Array.isArray(value)) return value.length ? value.join("、") : "不限";
  return String(value);
}

/** @param {string} heading @param {string[]} lines */
function details(heading, lines) {
  const record = document.createElement("details");
  const summary = document.createElement("summary");
  summary.textContent = heading;
  record.append(summary);
  for (const line of lines) {
    const text = document.createElement("p");
    text.textContent = line;
    record.append(text);
  }
  return record;
}

/**
 * Every preview starts with no changes selected. New entries are additive.
 * @param {HTMLElement} host
 * @param {{changes: Change[], items: Added[], skipped: Skipped[]}} preview
 * @returns {() => string[]}
 */
export function showMotifPreview(host, preview) {
  const fragment = document.createDocumentFragment();
  /** @type {HTMLInputElement[]} */
  const checks = [];
  if (preview.changes.length) {
    for (const select of [true, false]) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "button ghost compact";
      button.textContent = select ? "全选新版" : "全部保留本地";
      button.addEventListener("click", () => { for (const check of checks) check.checked = select; });
      fragment.append(button);
    }
  }
  for (const change of preview.changes) {
    const label = document.createElement("label");
    const check = document.createElement("input");
    check.type = "checkbox";
    check.value = change.id;
    checks.push(check);
    label.append(check, " 第 " + change.row + " 行，采用新版「" + change.title + "」");
    const fields = change.fields.map(field => (labels[field.key] || field.key)
      + "　" + display(field.before) + " → " + (field.action === "clear" ? "清空" : display(field.after)));
    const record = details("查看差异 · " + change.id, fields);
    record.open = preview.changes.length < 6;
    fragment.append(label, record);
  }
  for (const added of preview.items) {
    fragment.append(details("新增「" + added.title + "」", [
      "原文　" + added.text, "组合正文　" + display(added.composition_text),
      "作者　" + display(added.author), "分组　" + (added.groups.join("、") || "无"),
      "权重　" + added.weight + "　收藏　" + display(added.favorite),
    ]));
  }
  for (const skipped of preview.skipped) {
    const row = document.createElement("p");
    row.textContent = "跳过第 " + skipped.row + " 行「" + skipped.title + "」　" + skipped.reason;
    fragment.append(row);
  }
  host.replaceChildren(fragment);
  return () => checks.filter(input => input.checked).map(input => input.value);
}
