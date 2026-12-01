// The script that makes a placed plot, and Claude working on it.
//
// A picture's asset keeps its script: asset.source = {path, rel, by: "you" | "claude", set}
// (mosaic/sources.py). It's asked for when linked plots are placed (if the ask_source_script
// setting is on), shown and changed in the Picture section, and filled in by Claude when Claude
// finds it while working ("Found by Claude" until confirmed).
//
// The Claude panel floats at the bottom right, beside the page, not over it: it isn't a dialog, so
// the figure can be used while Claude works. Claude edits the script and runs it again; the
// plot's file changes, and the editor reads it again as for any linked file (main.js
// refreshLinks). A follow-up in the same panel continues the conversation (mosaic/app/claude.py).

import { rpc } from "./api.js";
import { button } from "./inspector.js";
import { panels } from "./panels.js";
import { findItem, store } from "./store.js";
import { announce, h } from "./util.js";

const POLL_MS = 100;
const base = (p) => String(p || "").split(/[\\/]/).pop();
let info = null;   // agent_info: {available, program}

export async function agentInfo(fresh = false) {
  if (!info || fresh) info = await rpc("agent_info").catch(() => ({ available: false }));
  return info;
}

export function setSource(assetId, path, by = "you", label = "Set script") {
  store.update(label, (doc) => {
    const a = doc.assets[assetId];
    if (!a) return;
    if (path) a.source = { path, by, set: Date.now() / 1000 };
    else delete a.source;
  });
}

// A script chosen in the system's file window (in a browser: its path typed)
export async function chooseScript(app, assetId) {
  let path = null;
  if (app.info.native) {
    const got = await rpc("open_dialog", "scripts");
    path = got?.[0] || null;
  } else {
    path = await panels.pathDialog("The script that makes this plot", "/path/to/make_plots.R");
  }
  if (path) {
    setSource(assetId, path, "you");
    announce(`Script: ${base(path)}`);
  }
  return path;
}

// The Picture section's script lines: the script and who set it, its buttons, and Edit with Claude
export function scriptBlock(app, it) {
  const a = store.doc.assets[it.asset], src = a?.source;
  const wrap = h("div", { class: "script-info" });
  const rows = [];
  if (src?.path) {
    const status = h("span", { class: "script-status" });
    rows.push(h("p", { class: "script-line" }, h("span", { class: "script-label" }, "Script "),
      h("span", { class: "file-name", title: src.path }, base(src.path)), " ",
      src.by === "claude" ? h("span", { class: "script-badge claude", title: "Claude named this script while working on the plot. "
        + "Confirm it if it's right." }, "Found by Claude") : h("span", { class: "script-badge" }, "Set by you"), status));
    rpc("source_status", a, store.path).then((st) => {
      if (!st.exists) { status.textContent = " ⚠ not found"; status.className = "script-status warn"; status.title = src.path; }
    }).catch(() => {});
    rows.push(h("div", { class: "button-row" },
      button("Open the script in its app", () => rpc("open_file", src.path), "Open"),
      src.by === "claude" ? button("Confirm: this is the script that makes the plot", () => setSource(it.asset, src.path, "you",
        "Confirm script"), "Confirm") : null,
      button("Choose another script", () => chooseScript(app, it.asset), "Change…"),
      button("Forget the script", () => setSource(it.asset, null, null, "Clear script"), "Clear")));
  } else {
    rows.push(h("p", { class: "script-line hint" }, "Script: not set. Which script makes this plot? Claude finds it if it isn't set."));
    rows.push(h("div", { class: "button-row" },
      button("Choose the script that makes this plot", () => chooseScript(app, it.asset), "Choose…"),
      button("Look for scripts that name this plot's file", () => askScripts(app, [{ asset_id: it.asset, asset: a }], true), "Suggest")));
  }
  const claude = h("div", { class: "button-row script-claude" });
  rows.push(claude);
  agentInfo().then((ai) => {
    if (!ai.available) {
      claude.replaceChildren(h("p", { class: "hint" }, "With Claude Code installed, Claude can edit the script and run it again from here."));
      return;
    }
    claude.replaceChildren(
      button("Ask Claude to change this plot: it edits the script and runs it again", () => openPanel(app, it.id), "Edit with Claude…", "primary"),
      src?.path ? null : button("Ask Claude to find the script that makes this plot (it changes nothing)",
        () => openPanel(app, it.id, { mode: "find" }), "Find with Claude"));
  });
  wrap.append(...rows);
  return wrap;
}

// Which script made each newly placed plot (or one picture's, from Suggest): scripts that name
// its file, offered in a list, the best already chosen. force: asked from the Picture section
export async function askScripts(app, results, force = false) {
  const p = new URLSearchParams(location.search);
  if (!force && (app.prefs.ask_source_script === false || p.get("selftest") || p.get("docshot"))) return;
  const placed = results.filter((r) => !r.error && r.asset && Object.values(r.asset.variants).some((v) => v.src));
  if (!placed.length) {
    if (force) announce("This picture isn't linked to a file, so there's no file name to look for; choose the script instead");
    return;
  }
  announce("Looking for the scripts that make them…");
  let guesses = {};
  try {
    guesses = await rpc("guess_scripts", Object.fromEntries(placed.map((r) => [r.asset_id, r.asset])), store.path);
  } catch { /* nothing offered */ }
  if (force && !(guesses[placed[0].asset_id] || []).length) {
    announce("No script nearby names this plot's file; choose it, or ask Claude to find it");
    return;
  }
  const CHOOSE = "\u0000choose";
  const fields = placed.map((r, i) => {
    const g = guesses[r.asset_id] || [];
    const sel = h("select", { id: `src-${i}` },
      h("option", { value: "" }, "Not set (Claude can find it later)"),
      ...g.map((x) => h("option", { value: x.path, title: x.path }, `${base(x.path)} (${x.why})`)),
      h("option", { value: CHOOSE }, "Choose a file…"));
    sel.value = g[0]?.score >= 3 ? g[0].path : "";
    sel.addEventListener("change", async () => {
      if (sel.value !== CHOOSE) return;
      const got = app.info.native ? (await rpc("open_dialog", "scripts"))?.[0]
        : await panels.pathDialog("The script that makes this plot", "/path/to/make_plots.R");
      if (got) {
        sel.insertBefore(h("option", { value: got, title: got }, base(got)), sel.lastChild);
        sel.value = got;
      } else sel.value = "";
    });
    return { r, sel, row: h("div", { class: "field" }, h("label", { for: `src-${i}` }, r.asset.name), sel) };
  });
  const quiet = h("input", { type: "checkbox", id: "src-quiet" });
  const ok = h("button", { type: "button", class: "btn primary" }, "Keep");
  const dlg = panels.dialog(placed.length === 1 ? "Which script made this plot?" : "Which scripts made these plots?", h("div", {},
    h("p", { class: "hint" }, "Kept with the picture (see it in the Picture section), so you and Claude know what to edit."),
    ...fields.map((f) => f.row),
    force ? null : h("label", { class: "check-line", for: "src-quiet" }, quiet,
      h("span", {}, "Don't ask when placing pictures (Settings ▸ Claude)"))), [ok], "Skip");
  ok.addEventListener("click", () => {
    const chosen = fields.filter((f) => f.sel.value && f.sel.value !== CHOOSE && store.doc.assets[f.r.asset_id]);
    if (chosen.length) {
      store.update(chosen.length === 1 ? "Set script" : "Set scripts", (doc) => {
        for (const f of chosen) doc.assets[f.r.asset_id].source = { path: f.sel.value, by: "you", set: Date.now() / 1000 };
      });
      announce(`Script${chosen.length === 1 ? "" : "s"} kept: ${chosen.map((f) => base(f.sel.value)).join(", ")}`);
    }
    dlg.close();
  });
  dlg.addEventListener("close", () => { if (quiet.checked) app.savePrefs({ ask_source_script: false }); });
}

// The Claude panel ------------------------------------------------------------------------

let panel = null;   // {el, itemId, pageIndex, assetId, run, session, ...}

function where(id, pageIndex) {
  const page = store.doc?.pages[pageIndex];
  return page ? findItem(page.items, id) : null;
}

// opts: request (put in the box), mode ("find": only find the script), go (send it at once)
export async function openPanel(app, itemId, opts = {}) {
  const ai = await agentInfo();
  if (!ai.available) {
    panels.reportDialog("Claude Code isn't installed", ["mosaic uses Claude Code, with your own Claude account, to edit the "
      + "scripts that make your plots.", "Install it from claude.com/code, sign in once in a terminal (claude), then open this again."]);
    return;
  }
  const it = store.item(itemId);
  if (!it || it.type !== "picture") { announce("Select a placed plot first"); return; }
  if (panel?.run) {
    if (panel.itemId !== itemId) announce("Claude is still working on another plot; stop it first");
    panel.input.focus();
    return;
  }
  panel?.el.remove();
  const asset = store.doc.assets[it.asset];
  const log = h("div", { class: "claude-log", role: "log", "aria-live": "polite", "aria-label": "What Claude did" });
  const input = h("textarea", { id: "claude-input", rows: 3, placeholder: "What should change? Such as: make the axis text 7 pt, "
    + "or use the viridis colours" });
  const sendBtn = h("button", { type: "button", class: "btn primary" }, "Send");
  const stopBtn = h("button", { type: "button", class: "btn", hidden: true }, "Stop");
  const closeBtn = h("button", { type: "button", class: "btn icon-close", "aria-label": "Close the Claude panel", title: "Close" }, "×");
  const status = h("p", { class: "claude-status hint" });
  const script = h("p", { class: "claude-script hint" });
  const el = h("section", { class: "claude-panel", role: "dialog", "aria-modal": "false", "aria-labelledby": "claude-title" },
    h("div", { class: "claude-head" }, h("h2", { id: "claude-title" }, `Claude · ${asset.name}`), closeBtn),
    script, log, status,
    h("label", { for: "claude-input", class: "visually-hidden" }, "Your request to Claude"), input,
    h("div", { class: "claude-actions" }, h("span", { class: "hint" }, `${app.mod}Enter sends`), stopBtn, sendBtn));
  el.addEventListener("keydown", (e) => {
    e.stopPropagation();   // (typing here isn't the editor's shortcuts)
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); send(); }
    if (e.key === "Escape") { e.preventDefault(); close(); }
  });
  document.body.append(el);
  panel = { el, itemId, pageIndex: store.pageIndex, assetId: it.asset, run: null, session: null, input };
  const me = panel;

  const showScript = () => {
    const src = store.doc.assets[me.assetId]?.source;
    script.textContent = src?.path ? `Script: ${base(src.path)}${src.by === "claude" ? " (found by Claude)" : ""}`
      : "Script: not set yet. Claude will look for it.";
    script.title = src?.path || "";
  };
  showScript();
  const add = (kind, text) => {
    const row = h("div", { class: `claude-ev ${kind}` }, text);
    log.append(row);
    log.scrollTop = log.scrollHeight;
  };
  const busy = (on) => {
    sendBtn.disabled = on;
    stopBtn.hidden = !on;
    input.disabled = false;
  };
  const versionOf = () => JSON.stringify(Object.values(store.doc.assets[me.assetId]?.variants || {}).map((v) => v.sha256));

  async function send(mode = "edit") {
    if (me.run) return;
    const text = input.value.trim();
    if (mode === "edit" && !text) { input.focus(); return; }
    const target = where(me.itemId, me.pageIndex);
    if (!target) { add("error", "That picture isn't in the figure any more."); return; }
    add("you", mode === "find" ? "Find the script that makes this plot." : text);
    input.value = "";
    busy(true);
    const started = Date.now(), before = versionOf();
    status.textContent = "Starting Claude…";
    let res;
    try {
      res = await rpc("agent_start", store.doc, me.pageIndex, me.itemId, text, store.path, mode, me.session);
    } catch (err) {
      add("error", String(err.message || err));
      status.textContent = "";
      busy(false);
      return;
    }
    me.run = res.run;
    let since = 0, st = null;
    const tick = setInterval(() => {
      const s = Math.round((Date.now() - started) / 1000);
      status.textContent = `Working… ${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
    }, 1000);
    while (me.run) {
      await new Promise((r) => setTimeout(r, POLL_MS));   // (a moment between looks, for the page)
      let got;
      try { got = await rpc("agent_poll", me.run, since); } catch { got = null; }   // (waits up to 2 s for news)
      if (!got) break;
      st = got;
      for (const ev of got.events) add(ev.kind, ev.text);
      since = got.next;
      if (got.status !== "running") break;
    }
    clearInterval(tick);
    me.run = null;
    busy(false);
    if (st?.session_id) me.session = st.session_id;
    if (st?.script) takeScript(st.script);
    // The plot read again now, not at the next look
    await app.refreshLinks().catch(() => {});
    const changed = versionOf() !== before;
    const how = { done: "Done", stopped: "Stopped", error: "Stopped with an error" }[st?.status] || "Finished";
    const cost = st?.cost ? ` · $${st.cost.toFixed(2)}` : "";
    status.textContent = `${how}${cost}`;
    if (mode !== "find") add("note", changed ? "✓ The plot in the figure was updated." : "The plot's file didn't change.");
    if (panel === me) input.focus();
  }
  // The script Claude named: kept as found by Claude, unless the person set one (then only said)
  function takeScript(path) {
    const a = store.doc.assets[me.assetId];
    if (!a) return;
    if (a.source?.path === path) return;
    if (a.source?.by === "you") { add("note", `Claude says the script is ${base(path)}; the one you set (${base(a.source.path)}) is kept.`); return; }
    setSource(me.assetId, path, "claude", "Script found by Claude");
    add("note", `Script kept with the picture: ${base(path)} (found by Claude; confirm it in the Picture section).`);
    showScript();
  }
  async function close() {
    if (me.run) {
      if (!await panels.confirm("Stop Claude?", "Claude is still working on this plot. Stop it and close?", "Stop and close")) return;
      rpc("agent_stop", me.run).catch(() => {});
      me.run = null;
    }
    el.remove();
    if (panel === me) panel = null;
  }
  sendBtn.addEventListener("click", () => send());
  stopBtn.addEventListener("click", () => { if (me.run) rpc("agent_stop", me.run).catch(() => {}); });
  closeBtn.addEventListener("click", () => close());
  if (opts.request) input.value = opts.request;
  if (opts.mode === "find" || opts.go) send(opts.mode || "edit");
  else input.focus();
}
