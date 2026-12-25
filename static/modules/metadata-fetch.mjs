import {createMetadataDialog} from "./metadata-dialog.mjs";
import {environmentChanged} from "./resource-scans.mjs";

/** @typedef {import("./metadata-dialog.mjs").View} View */
/** @typedef {import("./metadata-dialog.mjs").Result} Result */
/** @typedef {import("./resource-scans.mjs").ScanSession} Session */
/** @typedef {import("./resource-scans.mjs").Kind} Kind */
/** @typedef {ReturnType<typeof import("./resource-scans.mjs").createResourceScans>} Scans */
/** @typedef {(path:string, options:RequestInit)=>Promise<any>} Request */

const kinds = /** @type {const} */ (["loras", "models"]);
const changed = "工作台或生成环境已变化，已停止后续获取。";

/** @param {unknown} error */
function code(error) {
  return error && typeof error === "object" && "code" in error ? error.code : "";
}

/**
 * Keep one POST open per category. Poll only that POST's transient counters.
 * No result or work is carried over to a different page or connection.
 * @param {{scans:Scans, request:Request, dialogFactory?:typeof createMetadataDialog}} host
 */
export function createMetadataFetch({scans, request, dialogFactory = createMetadataDialog}) {
  /** @type {View} */
  let view;
  /** @type {null | (()=>Promise<void>)} */
  let cancelCurrent = null;
  let running = false;
  const dialog = dialogFactory({onCancel() {
    if (!running || view.cancelling) return;
    view.cancelling = true;
    view.note = cancelCurrent ? "正在等待插件确认取消…" : "当前扫描结束后将停止获取。";
    dialog.render(view);
    if (cancelCurrent) void cancelCurrent();
  }});

  /** @param {Kind} kind @param {Session} session @returns {Promise<Result>} */
  async function fetchKind(kind, {owner, signal, invalidate}) {
    const request_id = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2,"0")).join("");
    const body = JSON.stringify({kind, request_id, environment_id:owner.environment_id,
      instance_id:owner.instance_id, switch_epoch:owner.switch_epoch ?? 0});
    let live = true;
    /** @param {"fetch"|"progress"|"cancel"} action */
    async function send(action) {
      try {
        const reply = await request("/api/resources/metadata/" + action, {method:"POST", body, signal});
        if (reply?.environment_id && !scans.matches(reply)) {
          throw Object.assign(new Error(changed), {code:"scan_environment_changed"});
        }
        if (reply?.request_id !== request_id || reply.kind !== kind || !scans.matches(reply) ||
            reply.instance_id !== owner.instance_id || !reply.result) throw new Error("没有收到本次获取的有效回执");
        return reply.result;
      } catch (error) {
        if (live && environmentChanged(error)) invalidate();
        throw error;
      }
    }
    let timer = 0;
    async function poll() {
      if (!live || signal.aborted || view.cancelling) return;
      try {
        const data = await send("progress");
        if (!live || signal.aborted || view.cancelling) return;
        if (data.status === "unavailable") {
          view.progress = null;
          dialog.render(view);
          return;
        }
        if (data.status === "processing" || data.status === "started") {
          view.progress = data;
          dialog.render(view);
        }
      } catch {
        if (!live || signal.aborted || view.cancelling) return;
        view.progress = null;
        dialog.render(view);
      }
      timer = setTimeout(poll, 400);
    }
    cancelCurrent = async () => {
      try {
        await send("cancel");
      } catch {
        if (live && !signal.aborted) {
          view.note = "尚未确认取消，正在等待本次获取结束。后续获取已停止。";
          dialog.render(view);
        }
      }
    };
    try {
      view.stage = kind;
      view.progress = null;
      dialog.render(view);
      timer = setTimeout(poll, 150);
      const result = await send("fetch");
      if (!["completed", "failed", "rate_limited", "cancelled"].includes(result.status)) {
        throw new Error("未收到插件的有效获取结果");
      }
      return result;
    } finally {
      live = false;
      clearTimeout(timer);
      cancelCurrent = null;
    }
  }

  /** @param {Session} session */
  async function afterScan(session) {
    const {signal} = session;
    const {results} = view;
    if (signal.aborted) throw new Error(changed);
    for (const kind of kinds) {
      const problem = scans.result(kind).error;
      results[kind] = {status:"skipped", message:problem};
    }
    /** @type {Kind[]} */
    const attempted = [];
    for (const kind of kinds) {
      if (signal.aborted) throw new Error(changed);
      if (scans.result(kind).error) continue;
      if (view.cancelling) break;
      attempted.push(kind);
      /** @type {Result} */
      let row;
      try {
        row = await fetchKind(kind, session);
        if (signal.aborted) throw new Error(changed);
      } catch (error) {
        const reason = code(error);
        if (signal.aborted) {
          results[kind] = {status:"failed", message:"无法确认原环境的获取结果。"};
          throw new Error(changed);
        }
        row = {status: reason === "fetch_rate_limited" ? "rate_limited" :
          reason === "fetch_cancelled" ? "cancelled" : "failed",
          message:error instanceof Error ? error.message : "无法确认获取结果"};
        if (reason === "scan_busy" || reason === "fetch_timeout") {
          results[kind] = row;
          break;
        }
      }
      results[kind] = row;
      if (view.cancelling || row.status === "cancelled" || row.status === "rate_limited") break;
    }
    view.note = view.cancelling ? "已停止后续获取，已写入的资料会保留。" : "";
    if (!attempted.length) return;
    view.stage = "refresh";
    view.progress = null;
    dialog.render(view);
    // A partial failure or cancellation can still have changed the index.
    await Promise.all(attempted.map(async kind => {
      await session.refresh(kind);
      if (signal.aborted) throw new Error(changed);
      const error = scans.result(kind).error;
      const row = results[kind];
      if (row && error) {
        row.refreshFailed = true;
        row.message = [row.message, "更新工作台资源失败，" + error].filter(Boolean).join("。");
      }
    }));
  }

  /** @param {string} profile */
  return async function start(profile) {
    if (running || scans.busy || !scans.connected) return;
    running = true;
    view = {stage:"scan", results:{}, progress:null, cancelling:false, note:""};
    try {
      dialog.open();
      await scans.scan(profile, afterScan);
    } catch (error) {
      view.note = error instanceof Error ? error.message : "获取资料中断";
    } finally {
      running = false;
      for (const kind of kinds) view.results[kind] ??= {status:"skipped"};
      dialog.finish(view);
    }
  };
}
