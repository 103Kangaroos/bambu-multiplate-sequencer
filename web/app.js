"use strict";
// Browser UI for multiplate.py. All state lives here; the server only loads files and builds.

const S = {
  plates: {},        // uid -> plate info from the server
  files: [],         // {key, name, uids:[...]} in the order added
  entries: [],       // print order: {id, uid, included, gap_after:{mode,seconds}, obj_gaps:[{mode,seconds}]}
  selected: null,    // entry id shown in the preview
  options: null,
  preview: null,     // last /api/preview result
  error: null,
  built: null,
  filaments: {},     // filament slot -> chosen profile name (missing = as sliced)
  profiles: {},      // printer + nozzle -> profiles Bambu Studio offers for it
};
let nextId = 1;
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtMin = (m) => { m = Math.round(m); const h = Math.floor(m / 60); return h ? `${h} h ${m % 60} min` : `${m} min`; };
const COLORS = ["#2f80ed", "#eb5757", "#9b51e0", "#27ae60", "#f2994a", "#56ccf2", "#bb6bd9", "#219653", "#f2c94c", "#6fcf97"];

// ------------------------------------------------------------------ server calls
async function api(path, body, extraHeaders) {
  const init = { method: body === undefined ? "GET" : "POST", headers: { "X-Token": window.TOKEN, ...(extraHeaders || {}) } };
  if (body !== undefined) init.body = body instanceof Blob || body instanceof ArrayBuffer ? body : JSON.stringify(body);
  const r = await fetch(path, init);
  const j = await r.json().catch(() => ({ ok: false, error: `Server answered ${r.status}` }));
  return j;
}
function busy(text) { $("busy").hidden = !text; if (text) $("busy-text").textContent = text; }

// ------------------------------------------------------------------ entries
function copyNo(entry) {
  let n = 0;
  for (const e of S.entries) { if (e.uid === entry.uid) n++; if (e === entry) return n; }
  return 1;
}
function newEntry(uid, like) {
  const p = S.plates[uid];
  const w = S.options ? S.options.default_wait : 60;
  return {
    id: nextId++, uid, included: true,
    gap_after: like ? { ...like.gap_after } : { mode: "pause", seconds: w },
    rib: like ? like.rib : p.rib_overlap ?? "",   // rib overlap %, "" = off
    obj_gaps: like ? like.obj_gaps.map((g) => ({ ...g })) : p.gaps.map(() => ({ mode: "pause", seconds: w })),
  };
}
function fileOf(uid) { return S.files.find((f) => f.uids.includes(uid)); }
function runs(file) { return Math.max(0, ...file.uids.map((u) => S.entries.filter((e) => e.uid === u).length)); }

function setRuns(file, n) {
  n = Math.max(1, Math.min(200, n));
  const firsts = file.uids.map((u) => S.entries.find((e) => e.uid === u)).filter(Boolean);
  const lastIdx = Math.max(...S.entries.map((e, i) => (file.uids.includes(e.uid) ? i : -1)));
  const before = S.entries.slice(0, lastIdx + 1).filter((e) => !file.uids.includes(e.uid) || firsts.includes(e));
  const after = S.entries.slice(lastIdx + 1);
  const extra = [];
  for (let r = 2; r <= n; r++) for (const f of firsts) extra.push(newEntry(f.uid, f));
  S.entries = [...before, ...extra, ...after];
  changed();
}
function duplicate(entry) {
  const i = S.entries.indexOf(entry);
  let j = i;
  while (j + 1 < S.entries.length && S.entries[j + 1].uid === entry.uid) j++;
  S.entries.splice(j + 1, 0, newEntry(entry.uid, entry));
  changed();
}
function removeEntry(entry) {
  S.entries = S.entries.filter((e) => e !== entry);
  for (const f of [...S.files]) if (!S.entries.some((e) => f.uids.includes(e.uid))) S.files = S.files.filter((x) => x !== f);
  if (S.selected === entry.id) S.selected = S.entries[0]?.id ?? null;
  changed();
}
function removeFile(file) {
  S.entries = S.entries.filter((e) => !file.uids.includes(e.uid));
  S.files = S.files.filter((f) => f !== file);
  if (!S.entries.some((e) => e.id === S.selected)) S.selected = S.entries[0]?.id ?? null;
  changed();
}
function move(entry, d) {
  const i = S.entries.indexOf(entry), j = i + d;
  if (j < 0 || j >= S.entries.length) return;
  [S.entries[i], S.entries[j]] = [S.entries[j], S.entries[i]];
  changed();
}

// ------------------------------------------------------------------ uploads
function addLoaded(name, plates) {
  const file = { key: nextId++, name, uids: [] };
  for (const p of plates) {
    S.plates[p.uid] = p;
    file.uids.push(p.uid);
    S.entries.push(newEntry(p.uid));
  }
  S.files.push(file);
  if (!$("out-name").value) $("out-name").value = name.replace(/(\.gcode)?\.3mf$/i, "") + "_multiplate";
  if (S.selected == null) S.selected = S.entries[0]?.id;
}

async function addFiles(fileList) {
  for (const f of fileList) {
    if (!/\.3mf$/i.test(f.name)) { message("err", `${f.name} is not a 3MF file.`); continue; }
    busy(`Reading ${f.name}… (a project file is sliced first, that can take a minute)`);
    try {
      const r = await api("/api/upload", await f.arrayBuffer(), { "X-Filename": encodeURIComponent(f.name) });
      if (r.ok) addLoaded(f.name, r.plates); else message("err", `${f.name}: ${r.error}`);
    } catch (e) {
      message("err", `${f.name}: ${e}`);
    }
  }
  busy(null);
  changed();
}

async function addPath(path) {
  path = path.trim().replace(/^"|"$/g, "");
  if (!path) return;
  busy(`Reading ${path}… (a project file is sliced first, that can take a minute)`);
  const r = await api("/api/load_path", { path });
  busy(null);
  if (r.ok) { addLoaded(r.name, r.plates); $("path-input").value = ""; } else message("err", r.error);
  changed();
}

// Files the program found in Downloads (saved by Make a 3MF) and sliced by itself
// The number of the last file this tab took, kept with the token: a restarted program counts from 1 again
function inboxSeen(n) {
  if (n) sessionStorage.setItem("multiplate-inbox", JSON.stringify([window.TOKEN, n]));
  const [token, seen] = JSON.parse(sessionStorage.getItem("multiplate-inbox") || "[]");
  return token === window.TOKEN ? seen : 0;
}
async function inbox() {
  const r = await api(`/api/inbox?after=${inboxSeen()}`).catch(() => null);
  if (r && !r.ok) return;                         // an older program is still running: no inbox
  if (r) {
    $("inbox").hidden = false;
    $("watch").checked = r.on;
    $("inbox-state").textContent = r.working ? `Slicing ${r.working}…` : "";
    for (const f of r.items) {
      inboxSeen(f.n);
      if (f.error) { message("err", `${f.name}: ${f.error}`); continue; }
      S.files.filter((x) => x.inbox && x.name === f.name).forEach(removeFile);   // saved again: the new one replaces it
      addLoaded(f.name, f.plates);
      S.files[S.files.length - 1].inbox = true;
      for (const w of f.warnings) message("warn", `${f.name}: ${w}`);
    }
    if (r.items.some((f) => !f.error)) changed();
  }
  setTimeout(inbox, 1500);
}

// ------------------------------------------------------------------ rendering: queue
function render() {
  renderFiles();
  renderQueue();
  renderPreview();
  renderFilaments();
  renderMessages();
  renderTotals();
}

function renderFiles() {
  $("files").innerHTML = S.files.map((f) => `
    <div class="chip" data-file="${f.key}">
      <span class="nm" title="${esc(f.name)}">${esc(f.name)}</span>
      <span class="muted">${f.uids.length} plate${f.uids.length > 1 ? "s" : ""} · print</span>
      <span class="stepper"><button data-act="runs-" title="fewer">−</button><span>${runs(f)}×</span><button data-act="runs+" title="more">+</button></span>
      <button class="icon" data-act="rmfile" title="Remove this file">✕</button>
    </div>`).join("");
}

function gapControl(g, allowNone, kind) {
  return `<select data-g="${kind}">
      <option value="pause" ${g.mode === "pause" ? "selected" : ""}>Pause</option>
      <option value="wait" ${g.mode === "wait" ? "selected" : ""}>Timed wait</option>
      ${allowNone ? `<option value="none" ${g.mode === "none" ? "selected" : ""}>No pause</option>` : ""}
    </select>
    <input type="number" min="1" data-s="${kind}" value="${g.seconds}" ${g.mode === "wait" ? "" : "hidden"}>
    <span ${g.mode === "wait" ? "" : "hidden"}>s</span>`;
}

function renderQueue() {
  const included = S.entries.filter((e) => e.included);
  let pos = 0;
  $("queue").innerHTML = S.entries.map((e, i) => {
    const p = S.plates[e.uid];
    const c = copyNo(e);
    if (e.included) pos++;
    const isLastIncluded = e.included && included[included.length - 1] === e;
    const fil = p.filaments.map((f) => `<span class="swatch" style="background:${esc(f.color)}"></span>${esc(f.type)}`).join(" ");
    const meta = [
      p.by_object ? `by object · ${p.objects.length} objects` : `by layer · ${p.objects.length} object${p.objects.length === 1 ? "" : "s"}`,
      fmtMin(p.minutes), `${p.weight} g`, esc(p.bed_type), `${p.nozzle_temp ?? "?"}° / ${p.bed_temp ?? "?"}°`,
    ].join(" · ");
    const img = p.has_thumb ? `<img src="/api/thumb/${p.uid}?t=${window.TOKEN}" alt="">` : `<div class="noimg"></div>`;
    const objGaps = e.included && p.by_object && p.gaps.length ? `<div class="objgaps">${p.gaps.map((g, k) => `
        <div class="gap obj" data-entry="${e.id}" data-k="${k}">
          <span class="lbl">⏸ after <b>${esc(g.from)}</b> → before <b>${esc(g.to)}</b></span>
          ${gapControl(e.obj_gaps[k], true, "obj")}
        </div>`).join("")}</div>` : "";
    const plateGap = e.included && !isLastIncluded ? `
        <div class="gap plate" data-entry="${e.id}">
          <span class="lbl">⏏ Plate ${pos} done — clear the bed, then plate ${pos + 1}</span>
          ${gapControl(e.gap_after, false, "plate")}
        </div>` : `<div class="slot"></div>`;
    return `
      <div class="card ${e.included ? "" : "off"} ${S.selected === e.id ? "sel" : ""}" data-entry="${e.id}">
        <div class="no">${e.included ? pos : "–"}</div>
        ${img}
        <div>
          <div class="title">${esc(p.file)} · plate ${p.index}${p.name ? " · " + esc(p.name) : ""}${c > 1 ? `<span class="copy">copy ${c}</span>` : ""}</div>
          <div class="meta">${meta}</div>
          <div class="meta">${fil}</div>
          ${p.ribs ? `<div class="meta rib"><label title="Vase prints: how far the lines of a rib run into each other. 0 = they just touch, empty = leave as sliced.">Rib overlap
            <input type="number" min="0" max="80" data-act="rib" value="${esc(e.rib ?? "")}" placeholder="off"> %</label>${p.rib_overlap != null ? ` · file asks for ${p.rib_overlap} %` : ""}</div>` : ""}
        </div>
        <div class="acts">
          <label class="icon" title="Print this plate"><input type="checkbox" data-act="inc" ${e.included ? "checked" : ""}></label>
          <button class="icon" data-act="up" title="Move up" ${i === 0 ? "disabled" : ""}>▲</button>
          <button class="icon" data-act="down" title="Move down" ${i === S.entries.length - 1 ? "disabled" : ""}>▼</button>
          <button class="icon" data-act="dup" title="Print this plate once more">⧉</button>
          <button class="icon" data-act="rm" title="Remove from the list">✕</button>
        </div>
      </div>${objGaps}${plateGap}`;
  }).join("");
}

// ------------------------------------------------------------------ rendering: preview
function positionOf(entry) {
  let pos = -1;
  for (const e of S.entries) { if (e.included) pos++; if (e === entry) return e.included ? pos : -1; }
  return -1;
}

function bedSvg(p, marks) {
  const [x0, y0, x1, y1] = p.bed;
  const pad = 14, W = 420, scale = (W - 2 * pad) / (x1 - x0), H = (y1 - y0) * scale + 2 * pad + 16;
  const X = (x) => pad + (x - x0) * scale;
  const Y = (y) => pad + (y1 - y) * scale;      // printer Y=0 is the front: draw it at the bottom
  let s = `<svg class="bed" viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg">`;
  s += `<rect x="${X(x0)}" y="${Y(y1)}" width="${(x1 - x0) * scale}" height="${(y1 - y0) * scale}" fill="#fff" stroke="#c9cdd3" rx="4"/>`;
  for (let g = Math.ceil(x0 / 50) * 50; g < x1; g += 50) s += `<line x1="${X(g)}" x2="${X(g)}" y1="${Y(y1)}" y2="${Y(y0)}" stroke="#f0f1f3"/>`;
  for (let g = Math.ceil(y0 / 50) * 50; g < y1; g += 50) s += `<line x1="${X(x0)}" x2="${X(x1)}" y1="${Y(g)}" y2="${Y(g)}" stroke="#f0f1f3"/>`;
  s += `<text x="${W / 2}" y="${H - 4}" text-anchor="middle" font-size="11" fill="#9aa0a6">front</text>`;
  p.objects.forEach((o, k) => {
    const [ox0, oy0, ox1, oy1] = o.bbox, col = COLORS[k % COLORS.length];
    const w = Math.max(2, (ox1 - ox0) * scale), h = Math.max(2, (oy1 - oy0) * scale);
    s += `<rect x="${X(ox0)}" y="${Y(oy1)}" width="${w}" height="${h}" fill="${col}" fill-opacity=".22" stroke="${col}" rx="3"><title>${esc(o.name)}</title></rect>`;
    const cx = X((ox0 + ox1) / 2), cy = Y((oy0 + oy1) / 2);
    if (p.by_object) s += `<circle cx="${cx}" cy="${cy}" r="10" fill="${col}"/><text x="${cx}" y="${cy + 4}" text-anchor="middle" font-size="11" font-weight="700" fill="#fff">${k + 1}</text>`;
    s += `<text x="${cx}" y="${Y(oy0) + 13}" text-anchor="middle" font-size="10" fill="#333">${esc(o.name)}</text>`;
  });
  const parks = {};  // one cross per spot, labels joined
  for (const m of marks.filter((x) => x.kind === "park")) {
    const k = `${m.x},${m.y}`;
    parks[k] = parks[k] ? { ...parks[k], label: `${parks[k].label}, ${m.label}` } : { ...m };
  }
  for (const m of [...marks.filter((x) => x.kind !== "park"), ...Object.values(parks)]) {
    if (m.kind === "purge") {
      s += `<line x1="${X(m.x0)}" x2="${X(m.x1)}" y1="${Y(m.y)}" y2="${Y(m.y)}" stroke="#e67e22" stroke-width="3" stroke-linecap="round"/>`;
      s += `<text x="${X(m.x0) - 4}" y="${Y(m.y) + 4}" text-anchor="end" font-size="10" fill="#c0611a">${esc(m.label)}</text>`;
    } else if (m.kind === "park") {
      const px = X(Math.min(Math.max(m.x, x0), x1)), py = Y(Math.min(Math.max(m.y, y0), y1));
      s += `<path d="M${px - 5} ${py - 5} L${px + 5} ${py + 5} M${px + 5} ${py - 5} L${px - 5} ${py + 5}" stroke="#555" stroke-width="2"/>`;
      s += `<text x="${px + 8}" y="${py + 12}" font-size="10" fill="#555">${esc(m.label)}</text>`;
    }
  }
  return s + "</svg>";
}

function renderPreview() {
  const e = S.entries.find((x) => x.id === S.selected);
  if (!e) {
    $("pv-title").textContent = "Preview"; $("pv-sub").textContent = "";
    $("pv-body").className = "pv-empty";
    $("pv-body").textContent = "Select a plate to see where its parts, purge lines and park position are.";
    return;
  }
  const p = S.plates[e.uid], pos = positionOf(e);
  const marks = (S.preview?.marks || []).filter((m) => m.plate === pos);
  $("pv-title").textContent = pos >= 0 ? `Plate ${pos + 1} of the job` : "Skipped plate";
  $("pv-sub").textContent = `${p.printer} · ${p.bed_type}`;
  $("pv-body").className = "";
  const order = p.by_object ? `<ol class="objlist">${p.objects.map((o) => `<li>${esc(o.name)}</li>`).join("")}</ol>` : "";
  $("pv-body").innerHTML = `
    ${bedSvg(p, marks)}
    <div class="legend"><span><span class="swatch" style="background:#e67e22"></span>purge line</span>
      <span>✕ park position</span>${p.by_object ? "<span>①② print order</span>" : ""}
      ${!p.has_purge ? "<span>no purge line in this file's start G-code</span>" : ""}</div>
    <div class="pv-imgs" style="margin-top:10px">
      ${p.has_thumb ? `<img src="/api/thumb/${p.uid}?t=${window.TOKEN}" alt="">` : ""}
      <div><div class="title"><b>${esc(p.file)}</b> · plate ${p.index}${p.name ? " · " + esc(p.name) : ""}</div>
        <div class="muted">${p.by_object ? "Printed object by object:" : "Printed layer by layer"}</div>${order}</div>
    </div>`;
}

// one picker per filament slot used by the job; the choice applies to every plate
const printerKey = (p) => `${p.printer}|${p.nozzle}`;
async function loadProfiles(p) {
  const key = printerKey(p);
  if (S.profiles[key]) return;
  S.profiles[key] = { loading: true, list: [] };
  const r = await api(`/api/filaments?uid=${p.uid}`).catch((e) => ({ ok: false, error: String(e) }));
  S.profiles[key] = { list: r.filaments || [] };
  if (!r.ok) message("err", `Could not read the filament profiles: ${r.error}`);
  renderFilaments();
}
function renderFilaments() {
  const plates = S.entries.filter((e) => e.included).map((e) => S.plates[e.uid]);
  const slots = {};
  for (const p of plates) for (const f of p.filaments) (slots[f.slot] ||= []).push(f);
  const ids = Object.keys(slots).filter((s) => s !== "undefined").sort((a, b) => a - b);
  $("filament-panel").hidden = !ids.length;
  if (!ids.length) return;
  loadProfiles(plates[0]);
  const prof = S.profiles[printerKey(plates[0])];
  const opt = (f, sel) => `<option value="${esc(f.name)}" ${f.name === sel ? "selected" : ""}>${esc(f.name)} (${esc(f.type)})</option>`;
  const html = ids.map((s) => {
    const sliced = [...new Set(slots[s].map((f) => f.profile || f.type))], sel = S.filaments[s] || "";
    const missing = sel && !prof.loading && !prof.list.some((f) => f.name === sel);
    return `<div class="filrow"><span class="swatch" style="background:${esc(slots[s][0].color)}"></span><b>Filament ${esc(s)}</b>
      <span class="muted">sliced with ${esc(sliced.join(", "))}</span>
      <select data-slot="${esc(s)}" aria-label="Profile for filament ${esc(s)}">
        <option value="">${prof.loading ? "Reading profiles…" : "Keep as sliced"}</option>
        ${missing ? `<option value="${esc(sel)}" selected>${esc(sel)} (not found)</option>` : ""}
        <optgroup label="Your profiles">${prof.list.filter((f) => f.user).map((f) => opt(f, sel)).join("")}</optgroup>
        <optgroup label="Bambu Studio profiles">${prof.list.filter((f) => !f.user).map((f) => opt(f, sel)).join("")}</optgroup>
      </select></div>`;
  }).join("");
  if ($("filaments").dataset.html !== html) { $("filaments").innerHTML = html; $("filaments").dataset.html = html; }
}

function message(kind, text) {
  const m = document.createElement("div");
  m.className = `msg ${kind}`; m.textContent = text;
  $("messages").prepend(m);
  setTimeout(() => m.remove(), 15000);
}

function renderMessages() {
  const box = $("messages");
  [...box.querySelectorAll(".live")].forEach((n) => n.remove());
  const add = (kind, html) => { const d = document.createElement("div"); d.className = `msg ${kind} live`; d.innerHTML = html; box.appendChild(d); };
  if (S.error) add("err", esc(S.error));
  for (const w of S.preview?.warnings || []) add("warn", esc(w));
  if (S.preview?.summary?.length && !S.error) add("ok", `<b>What happens</b><ul class="summary">${S.preview.summary.map((s) => `<li>${esc(s)}</li>`).join("")}</ul>`);
}

function renderTotals() {
  const n = S.entries.filter((e) => e.included).length;
  $("build-btn").disabled = !n || !!S.error || !S.preview;
  if (!S.entries.length) { $("totals").textContent = "Add Bambu Studio 3MF files to start"; return; }
  if (S.error) { $("totals").innerHTML = `<b style="color:var(--err)">Cannot build</b> — see the message on the right`; return; }
  const r = S.preview;
  $("totals").innerHTML = r ? `<b>${r.plates}</b> plate${r.plates > 1 ? "s" : ""} · <b>${r.pauses}</b> pause${r.pauses === 1 ? "" : "s"} · <b>${r.waits}</b> timed wait${r.waits === 1 ? "" : "s"} · about <b>${fmtMin(r.minutes)}</b> of printing` : "Checking…";
}

// ------------------------------------------------------------------ live check
let timer = null;
function changed() {
  try {  // survive a page reload (the server keeps the files while it runs)
    sessionStorage.setItem("multiplate", JSON.stringify({ plates: S.plates, files: S.files, entries: S.entries,
      selected: S.selected, filaments: S.filaments, nextId, outName: $("out-name").value }));
  } catch (e) { /* storage full or blocked: nothing to do */ }
  render();
  clearTimeout(timer);
  timer = setTimeout(check, 250);
}
function job() {
  const counts = {};
  return {
    entries: S.entries.map((e) => ({ uid: e.uid, copy: (counts[e.uid] = (counts[e.uid] || 0) + 1),
      included: e.included, gap_after: e.gap_after, obj_gaps: e.obj_gaps, rib: e.rib })),
    options: S.options, filaments: S.filaments,
  };
}
async function check() {
  if (!S.entries.some((e) => e.included)) { S.preview = null; S.error = null; render(); return; }
  const r = await api("/api/preview", job());
  if (r.ok) { S.preview = r; S.error = null; } else { S.error = r.error; S.preview = null; }
  render();
}

async function build() {
  busy("Building the print file…");
  const body = { ...job(), name: $("out-name").value || "multiplate", plain_gcode: $("plain").checked };
  const r = await api("/api/build", body);
  busy(null);
  if (!r.ok) { S.error = r.error; render(); return; }
  S.preview = r;
  $("built").innerHTML = `<div class="msg ok">Built ${r.plates} plates with ${r.pauses} pauses and ${r.waits} timed waits.
      Open the .gcode.3mf in Bambu Studio and print <b>plate 1</b>. The plain .gcode is only for the SD card: Bambu Studio cannot send it (it shows 0 g of filament).</div>` +
    r.files.map((f) => `<div class="file"><span class="path">${esc(f)}</span>
      <a class="btn small" href="/api/download?f=${encodeURIComponent(f)}&t=${window.TOKEN}">Download</a>
      ${/\.3mf$/i.test(f) ? `<button class="btn small" data-open="${esc(f)}">Open in Bambu Studio</button>` : ""}
      <button class="btn small" data-folder="${esc(f)}">Show in folder</button>
      <span class="openmsg" role="status"></span></div>`).join("");
  render();
}

// ------------------------------------------------------------------ options
// Bambu Studio needs up to a minute to start: say so, until its window has the file
async function openStudio(file, say) {
  say("Starting Bambu Studio…");
  const r = await api("/api/open", { file });
  if (!r.ok) return say(r.error, true);
  const start = Date.now(), secs = () => Math.round((Date.now() - start) / 1000);
  while (secs() < 180) {
    const s = await api(`/api/open_state?pid=${r.pid}`);
    if (!s.ok) return say(s.error, true);
    if (s.state === "ready") return say("Open in Bambu Studio.");
    if (s.state === "question") return say("Bambu Studio asks about your custom filament profile: click OK there to load the file.");
    if (s.state === "closed") return say("Bambu Studio closed before the file was loaded. Try again.", true);
    say(`Starting Bambu Studio… ${secs()} s (this can take a minute)`);
    await new Promise((res) => setTimeout(res, 1000));
  }
  say("Bambu Studio is still starting. Look for it in the taskbar.", true);
}

let optTimer = null;
function readOptions() {
  for (const el of document.querySelectorAll("[data-o]")) {
    const k = el.dataset.o;
    S.options[k] = el.type === "checkbox" ? el.checked : el.value;
  }
  S.options.out_dir = $("out-dir").value;
  S.options.default_wait = parseInt($("default-wait").value || "60", 10);
  clearTimeout(optTimer);
  optTimer = setTimeout(() => api("/api/options", S.options), 400);
  changed();
}
function fillOptions() {
  for (const el of document.querySelectorAll("[data-o]")) {
    const v = S.options[el.dataset.o];
    if (el.type === "checkbox") el.checked = !!v; else el.value = v ?? "";
  }
  $("out-dir").value = S.options.out_dir || "";
  $("default-wait").value = S.options.default_wait ?? 60;
}

// ------------------------------------------------------------------ events
function entryOf(el) { const c = el.closest("[data-entry]"); return c && S.entries.find((e) => e.id === +c.dataset.entry); }

$("queue").addEventListener("click", (ev) => {
  const e = entryOf(ev.target);
  if (!e) return;
  const act = ev.target.closest("[data-act]")?.dataset.act;
  if (act === "up") return move(e, -1);
  if (act === "down") return move(e, 1);
  if (act === "dup") return duplicate(e);
  if (act === "rm") return removeEntry(e);
  if (act === "inc") return;
  if (ev.target.closest("select,input")) return;
  if (S.selected !== e.id) { S.selected = e.id; render(); }
});
$("queue").addEventListener("change", (ev) => {
  const e = entryOf(ev.target);
  if (!e) return;
  const t = ev.target;
  if (t.dataset.act === "inc") { e.included = t.checked; return changed(); }
  if (t.dataset.act === "rib") { e.rib = t.value === "" ? "" : Math.max(0, Math.min(80, +t.value)); return changed(); }
  const gapEl = t.closest(".gap");
  const g = gapEl.classList.contains("obj") ? e.obj_gaps[+gapEl.dataset.k] : e.gap_after;
  if (t.dataset.g) g.mode = t.value;
  if (t.dataset.s) g.seconds = Math.max(1, parseInt(t.value || "1", 10));
  changed();
});
$("filaments").addEventListener("change", (ev) => {
  const slot = ev.target.dataset.slot;
  if (!slot) return;
  if (ev.target.value) S.filaments[slot] = ev.target.value; else delete S.filaments[slot];
  changed();
});
$("files").addEventListener("click", (ev) => {
  const chip = ev.target.closest("[data-file]");
  const f = chip && S.files.find((x) => x.key === +chip.dataset.file);
  const act = ev.target.closest("[data-act]")?.dataset.act;
  if (!f || !act) return;
  if (act === "runs+") setRuns(f, runs(f) + 1);
  if (act === "runs-") setRuns(f, runs(f) - 1);
  if (act === "rmfile") removeFile(f);
});
$("built").addEventListener("click", async (ev) => {
  const t = ev.target;
  if (!t.dataset.open && !t.dataset.folder) return;
  const out = t.closest(".file").querySelector(".openmsg");
  const say = (text, err) => { out.textContent = text; out.classList.toggle("err", !!err); };
  t.disabled = true;
  try {
    if (t.dataset.open) await openStudio(t.dataset.open, say);
    else {
      const r = await api("/api/open", { file: t.dataset.folder, how: "folder" });
      say(r.ok ? "Folder opened (it may be behind this window)." : r.error, !r.ok);
    }
  } catch (e) {
    say("No answer from the program. Is its window still open? Start it again, then reload this page.", true);
  }
  t.disabled = false;
});
$("file-input").addEventListener("change", (ev) => { addFiles([...ev.target.files]); ev.target.value = ""; });
$("build-btn").addEventListener("click", build);
$("path-form").addEventListener("submit", (ev) => { ev.preventDefault(); addPath($("path-input").value); });
document.querySelectorAll("[data-o]").forEach((el) => el.addEventListener("input", readOptions));
$("out-dir").addEventListener("input", readOptions);
$("default-wait").addEventListener("input", readOptions);
$("reset-tpl").addEventListener("click", () => {
  S.options.plate_gap_template = S.options.defaults.plate_gap_template;
  S.options.object_gap_template = S.options.defaults.object_gap_template;
  S.options.purge_gcode = "";
  fillOptions(); readOptions();
});
$("watch").addEventListener("change", (ev) => api("/api/watch", { on: ev.target.checked }));
const drop = $("drop");
["dragenter", "dragover"].forEach((t) => document.addEventListener(t, (ev) => { ev.preventDefault(); drop.classList.add("over"); }));
["dragleave", "drop"].forEach((t) => document.addEventListener(t, (ev) => { ev.preventDefault(); if (t === "drop" || ev.target === document.documentElement) drop.classList.remove("over"); }));
document.addEventListener("drop", (ev) => { if (ev.dataTransfer?.files?.length) addFiles([...ev.dataTransfer.files]); });

(async function init() {
  S.options = await api("/api/options");
  fillOptions();
  try {
    const saved = JSON.parse(sessionStorage.getItem("multiplate") || "null");
    if (saved && saved.entries?.length) {
      Object.assign(S, { plates: saved.plates, files: saved.files, entries: saved.entries, selected: saved.selected,
        filaments: saved.filaments || {} });
      nextId = saved.nextId || nextId;
      $("out-name").value = saved.outName || "";
      const r = await api("/api/preview", job());
      if (!r.ok && /no longer loaded/.test(r.error)) {   // the server was restarted: start clean
        Object.assign(S, { plates: {}, files: [], entries: [], selected: null, filaments: {} });
        sessionStorage.removeItem("multiplate");
        message("warn", "The program was restarted, so the list was cleared. Add the files again.");
      }
    }
  } catch (e) { sessionStorage.removeItem("multiplate"); }
  changed();
  inbox();
})();
