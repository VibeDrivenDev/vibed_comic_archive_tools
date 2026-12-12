"use strict";

const $ = (sel) => document.querySelector(sel);
const state = {
  config: null,
  dir: "",
  listing: null,
  comic: null,          // response of /api/comic
  removed: new Set(),
  comicinfo: null,      // pending ComicInfo edits (object) or null = leave as is
  lastClicked: null,
  viewerIndex: null,
  thumbSize: 240,
  busy: false,
};

// ---------------------------------------------------------------- utilities
function fmtBytes(n) {
  if (n == null) return "";
  const units = ["B", "KB", "MB", "GB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i && n < 10 ? 1 : 0)} ${units[i]}`;
}

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  if (!res.ok) {
    let msg = `${res.status} ${res.statusText}`;
    try { msg = (await res.json()).error || msg; } catch (_) { /* ignore */ }
    throw new Error(msg);
  }
  return res;
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null) node.setAttribute(k, v);
  }
  for (const c of children) if (c != null) node.append(c);
  return node;
}

const q = (params) => new URLSearchParams(params).toString();

// ---------------------------------------------------------------- browsing
async function browse(path) {
  try {
    const data = await (await api(`/api/browse?${q({ path })}`)).json();
    state.dir = data.path;
    state.listing = data;
    $("#filter").value = "";
    renderBreadcrumbs();
    renderListing();
    history.replaceState(null, "", `#${encodeURIComponent(data.path)}`);
  } catch (e) {
    $("#listing").replaceChildren(el("li", { class: "empty" }, `Error: ${e.message}`));
  }
}

function renderBreadcrumbs() {
  const nav = $("#breadcrumbs");
  nav.replaceChildren();
  const parts = state.dir ? state.dir.split("/") : [];
  nav.append(el("a", { onclick: () => browse("") }, "Comics"));
  parts.forEach((p, i) => {
    const target = parts.slice(0, i + 1).join("/");
    nav.append(el("span", { class: "sep" }, "/"), el("a", { onclick: () => browse(target) }, p));
  });
}

function renderListing() {
  const ul = $("#listing");
  const filter = $("#filter").value.toLowerCase();
  const { dirs, files, parent } = state.listing;
  const items = [];
  if (parent !== null && !filter) {
    items.push(el("li", { onclick: () => browse(parent) },
      el("span", { class: "icon" }, "↩"), el("span", { class: "name" }, "..")));
  }
  for (const d of dirs) {
    if (filter && !d.name.toLowerCase().includes(filter)) continue;
    items.push(el("li", { onclick: () => browse(d.path), title: d.name },
      el("span", { class: "icon" }, "📁"), el("span", { class: "name" }, d.name)));
  }
  for (const f of files) {
    if (filter && !f.name.toLowerCase().includes(filter)) continue;
    const li = el("li", { onclick: () => openComic(f.path), title: f.name, "data-path": f.path },
      el("span", { class: "icon" }, "📖"), el("span", { class: "name" }, f.name),
      el("span", { class: "meta" }, fmtBytes(f.size)));
    if (state.comic && state.comic.file === f.path) li.classList.add("active");
    items.push(li);
  }
  if (!items.length) items.push(el("li", { class: "empty" }, "No comics or folders here"));
  ul.replaceChildren(...items);
}

// ---------------------------------------------------------------- comic view
async function openComic(path) {
  if (state.busy) return;
  if ((state.removed.size || state.comicinfo) && state.comic && state.comic.file !== path &&
      !confirm("Discard the current page selection and comic info edits?")) return;
  $("#loading").hidden = false;
  $("#save-msg").textContent = "";
  $("#save-msg").className = "msg";
  $("#preview-info").replaceChildren();
  try {
    const data = await (await api(`/api/comic?${q({ file: path })}`)).json();
    state.comic = data;
    state.removed = new Set();
    state.comicinfo = null;
    adsMessage("");
    state.lastClicked = null;
    $("#current-file").textContent =
      `${data.name} · ${data.pages.length} pages · ${fmtBytes(data.size)} · ${data.kind.toUpperCase()}`;
    $("#current-file").title = data.file;
    $("#hint").hidden = true;
    $("#toolbar").hidden = false;
    renderGrid();
    renderListing();
    updateControls();
  } catch (e) {
    alert(`Could not open ${path}:\n${e.message}`);
  } finally {
    $("#loading").hidden = true;
  }
}

function thumbUrl(i) {
  return `/api/thumb?${q({ file: state.comic.file, page: i, size: state.thumbSize, v: state.comic.version })}`;
}

function renderGrid() {
  const grid = $("#grid");
  grid.style.setProperty("--thumb", `${state.thumbSize}px`);
  const cards = state.comic.pages.map((p) => {
    const card = el("div", {
      class: "card", tabindex: "0", "data-index": p.index,
      title: `${p.name}\n${p.width ?? "?"}×${p.height ?? "?"} · ${fmtBytes(p.size)}`,
    },
      el("div", { class: "img-wrap" }, el("img", { loading: "lazy", src: thumbUrl(p.index), alt: p.name })),
      el("div", { class: "label" },
        el("span", { class: "num" }, String(p.index + 1)),
        el("span", { class: "pname" }, p.name.split("/").pop())),
      el("button", { class: "zoom", type: "button", title: "View page" }, "🔍"));
    if (state.removed.has(p.index)) card.classList.add("removed");
    return card;
  });
  grid.replaceChildren(...cards);
}

function refreshCards() {
  for (const card of $("#grid").children) {
    card.classList.toggle("removed", state.removed.has(Number(card.dataset.index)));
  }
  updateControls();
}

function toggle(index, shift) {
  if (shift && state.lastClicked !== null) {
    const [a, b] = [Math.min(state.lastClicked, index), Math.max(state.lastClicked, index)];
    const mark = !state.removed.has(index) || state.removed.has(state.lastClicked);
    for (let i = a; i <= b; i++) mark ? state.removed.add(i) : state.removed.delete(i);
  } else {
    state.removed.has(index) ? state.removed.delete(index) : state.removed.add(index);
  }
  state.lastClicked = index;
  refreshCards();
}

$("#grid").addEventListener("click", (ev) => {
  const card = ev.target.closest(".card");
  if (!card) return;
  const index = Number(card.dataset.index);
  if (ev.target.closest(".zoom")) { openViewer(index); return; }
  if (ev.shiftKey) document.getSelection().removeAllRanges();
  toggle(index, ev.shiftKey);
});
$("#grid").addEventListener("dblclick", (ev) => {
  const card = ev.target.closest(".card");
  if (!card || ev.target.closest(".zoom")) return;
  // the two clicks of a double-click already toggled twice, i.e. no change
  openViewer(Number(card.dataset.index));
});
$("#grid").addEventListener("keydown", (ev) => {
  const card = ev.target.closest(".card");
  if (!card) return;
  const index = Number(card.dataset.index);
  if (ev.key === " " || ev.key === "Delete") { ev.preventDefault(); toggle(index, ev.shiftKey); }
  else if (ev.key === "Enter") { ev.preventDefault(); openViewer(index); }
});

document.querySelectorAll("#toolbar [data-action]").forEach((btn) =>
  btn.addEventListener("click", () => {
    const n = state.comic.pages.length;
    const action = btn.dataset.action;
    if (action === "none") state.removed.clear();
    if (action === "all") for (let i = 0; i < n; i++) state.removed.add(i);
    if (action === "invert") for (let i = 0; i < n; i++)
      state.removed.has(i) ? state.removed.delete(i) : state.removed.add(i);
    refreshCards();
  }));

// ---------------------------------------------------------------- ad memory
function adsMessage(text, cls = "") {
  const m = $("#ads-msg");
  m.hidden = !text;
  m.className = `msg ${cls}`;
  m.textContent = text;
}

$("#ads-select").addEventListener("click", async () => {
  const c = state.comic;
  adsMessage("Looking for known ads…");
  $("#ads-select").disabled = true;
  try {
    const res = await (await api(`/api/ads/match?${q({ file: c.file })}`)).json();
    const fresh = res.selected.filter((i) => !state.removed.has(i));
    res.selected.forEach((i) => state.removed.add(i));
    refreshCards();
    if (res.selected.length) {
      adsMessage(`Selected ${fresh.length} page(s) that look like pages you removed before` +
        (res.selected.length > fresh.length ? ` (${res.selected.length - fresh.length} were already selected)` : "") +
        ". Check them before you save.", "ok");
      const first = $(`#grid .card[data-index="${res.selected[0]}"]`);
      if (first) first.scrollIntoView({ block: "center" });
    } else {
      adsMessage("No page looks like a page you removed before. The app learns from the pages you remove and save.");
    }
  } catch (e) {
    adsMessage(`Auto select failed: ${e.message}`, "err");
  } finally {
    $("#ads-select").disabled = state.busy;
  }
});

async function showAdMemory() {
  const data = await (await api("/api/ads")).json();
  const warn = data.memory_kept === false
    ? ` WARNING: ${data.data_dir} is not a mounted volume, so this memory is deleted when the container is ` +
      `recreated or redeployed. Mount a volume at ${data.data_dir} (see the README).` : "";
  $("#ads-intro").textContent = warn +
    `${data.clusters.length} remembered page(s). Every page you remove and save is remembered, and "Auto select ads" ` +
    `selects pages that look like them. "Forget" deletes an entry, for example a page that is not really an ad.`;
  const items = data.clusters.map((c) => el("div", { class: "ads-item" },
    c.has_thumb ? el("img", { src: `/api/ads/${c.id}/thumb`, alt: "Learned page" })
      : el("div", { class: "noimg" }, "no preview"),
    el("span", {}, `removed from ${c.files} file${c.files === 1 ? "" : "s"}`),
    el("button", { type: "button", onclick: async () => {
      if (!confirm("Forget this page?")) return;
      try { await api(`/api/ads/${c.id}`, { method: "DELETE" }); await showAdMemory(); }
      catch (e) { alert(e.message); }
    } }, "Forget")));
  $("#ads-list").replaceChildren(...(items.length ? items
    : [el("p", { class: "muted" }, "Nothing learned yet. Remove pages and save; the app remembers them.")]));
  if (!$("#ads-dialog").open) $("#ads-dialog").showModal();
}
$("#ads-manage").addEventListener("click", () =>
  showAdMemory().catch((e) => alert(`Could not read the ad memory:\n${e.message}`)));
$("#ads-close").addEventListener("click", () => $("#ads-dialog").close());

$("#thumb-size").addEventListener("input", (ev) => {
  state.thumbSize = state.config.thumb_sizes[Number(ev.target.value)];
  localStorage.setItem("thumbSize", ev.target.value);
  if (state.comic) renderGrid();
});

$("#filter").addEventListener("input", renderListing);

// ---------------------------------------------------------------- viewer
function openViewer(index) {
  state.viewerIndex = index;
  $("#viewer").hidden = false;
  showViewerPage();
}

function showViewerPage() {
  const i = state.viewerIndex;
  const p = state.comic.pages[i];
  $("#viewer-img").src = `/api/page?${q({ file: state.comic.file, page: i, v: state.comic.version })}`;
  $("#viewer-title").textContent =
    `Page ${i + 1} / ${state.comic.pages.length} · ${p.name} · ${p.width ?? "?"}×${p.height ?? "?"} · ${fmtBytes(p.size)}`;
  const removed = state.removed.has(i);
  const btn = $("#viewer-toggle");
  btn.textContent = removed ? "Marked for removal (Del to keep)" : "Remove this page (Del)";
  btn.classList.toggle("removed", removed);
  $("#viewer-prev").disabled = i === 0;
  $("#viewer-next").disabled = i === state.comic.pages.length - 1;
}

function closeViewer() {
  $("#viewer").hidden = true;
  $("#viewer-img").removeAttribute("src");
  $(".viewer-body").classList.remove("full");
  const card = $(`#grid .card[data-index="${state.viewerIndex}"]`);
  if (card) { card.focus(); card.scrollIntoView({ block: "nearest" }); }
  state.viewerIndex = null;
}

function stepViewer(d) {
  const n = state.viewerIndex + d;
  if (n >= 0 && n < state.comic.pages.length) { state.viewerIndex = n; showViewerPage(); }
}

$("#viewer-close").addEventListener("click", closeViewer);
$("#viewer-prev").addEventListener("click", () => stepViewer(-1));
$("#viewer-next").addEventListener("click", () => stepViewer(1));
$("#viewer-toggle").addEventListener("click", () => {
  toggle(state.viewerIndex, false);
  showViewerPage();
});
$("#viewer-img").addEventListener("click", () => $(".viewer-body").classList.toggle("full"));
document.addEventListener("keydown", (ev) => {
  if ($("#viewer").hidden) return;
  if (ev.key === "Escape") closeViewer();
  else if (ev.key === "ArrowLeft") stepViewer(-1);
  else if (ev.key === "ArrowRight") stepViewer(1);
  else if (ev.key === "Delete" || ev.key === "x") { toggle(state.viewerIndex, false); showViewerPage(); }
  else return;
  ev.preventDefault();
});

// ---------------------------------------------------------------- options
function convertOptions() {
  if (!$("#convert-enabled").checked) {
    return { format: "keep", resize: "none", grayscale: false };
  }
  return {
    format: $("#format").value,
    quality: Number($("#quality").value),
    resize: $("#resize").value,
    percent: Number($("#percent").value),
    width: Number($("#width").value),
    height: Number($("#height").value),
    upscale: $("#upscale").checked,
    grayscale: $("#grayscale").checked,
  };
}

function rawConvertOptions() {
  const on = $("#convert-enabled");
  const was = on.checked;
  on.checked = true;
  const o = convertOptions();
  on.checked = was;
  return o;
}

function isNoopConvert(o) {
  return o.format === "keep" && o.resize === "none" && !o.grayscale;
}

function updateControls() {
  const resize = $("#resize").value;
  const convertOn = $("#convert-enabled").checked;
  $("#convert-options").hidden = !convertOn;
  $("#convert-off-note").hidden = convertOn;
  $("#percent-row").hidden = resize !== "percent";
  $("#dims-row").hidden = !["width", "height", "fit"].includes(resize);
  $("#width-lbl").hidden = resize === "height";
  $("#height-lbl").hidden = resize === "width";
  $("#upscale-row").hidden = resize === "none";
  $("#quality-row").hidden = $("#format").value === "png";
  $("#quality-out").textContent = $("#quality").value;
  const mode = document.querySelector("input[name=mode]:checked").value;
  $("#replace-note").hidden = mode !== "replace";

  const c = state.comic;
  if (c) {
    const total = c.pages.length;
    const r = state.removed.size;
    $("#summary").innerHTML = r
      ? `<strong>${r}</strong> of ${total} pages marked for removal · ${total - r} will remain`
      : `${total} pages · none marked for removal`;
  }
  $("#preview-btn").disabled = !c || state.busy;
  $("#info-btn").disabled = !c || state.busy;
  $("#info-discard").hidden = !state.comicinfo;
  $("#info-status").textContent = !c ? "Open a comic to edit its ComicInfo.xml."
    : state.comicinfo ? "Edited. The new ComicInfo.xml is written when you save."
    : "Unchanged. The existing ComicInfo.xml is kept.";
  $("#save-btn").disabled = !c || state.busy || (c && state.removed.size >= c.pages.length);
  for (const b of document.querySelectorAll("#toolbar button")) b.disabled = state.busy;
}

["#convert-enabled", "#format", "#resize", "#quality", "#percent", "#width", "#height", "#upscale", "#grayscale"]
  .forEach((s) => $(s).addEventListener("input", () => { updateControls(); saveSettings(); }));
document.querySelectorAll("input[name=mode], #rename")
  .forEach((n) => n.addEventListener("change", () => { updateControls(); saveSettings(); }));

function saveSettings() {
  const s = { ...rawConvertOptions(), enabled: $("#convert-enabled").checked, rename: $("#rename").checked,
    mode: document.querySelector("input[name=mode]:checked").value };
  localStorage.setItem("settings", JSON.stringify(s));
}

function loadSettings() {
  let s;
  try { s = JSON.parse(localStorage.getItem("settings") || "{}"); } catch (_) { s = {}; }
  const set = (sel, v) => { if (v !== undefined) $(sel).value = v; };
  if (s.format && [...$("#format").options].some((o) => o.value === s.format)) set("#format", s.format);
  set("#quality", s.quality); set("#resize", s.resize); set("#percent", s.percent);
  set("#width", s.width); set("#height", s.height);
  if (s.upscale !== undefined) $("#upscale").checked = s.upscale;
  if (s.grayscale !== undefined) $("#grayscale").checked = s.grayscale;
  $("#convert-enabled").checked = s.enabled === true;
  if (s.rename !== undefined) $("#rename").checked = s.rename;
  if (s.mode) { const r = document.querySelector(`input[name=mode][value=${s.mode}]`); if (r) r.checked = true; }
}

// Preview conversion on the page last clicked (or the first kept page).
$("#preview-btn").addEventListener("click", async () => {
  const c = state.comic;
  let page = state.lastClicked;
  if (page === null || state.removed.has(page)) {
    page = c.pages.findIndex((p) => !state.removed.has(p.index));
  }
  const info = $("#preview-info");
  info.textContent = "Converting…";
  try {
    const res = await api("/api/preview", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ file: c.file, page, convert: convertOptions() }),
    });
    const before = Number(res.headers.get("X-Original-Size"));
    const after = Number(res.headers.get("X-Output-Size"));
    const url = URL.createObjectURL(await res.blob());
    const pct = before ? Math.round((after / before) * 100) : 0;
    const src = c.pages[page];
    const img = el("img", { src: url, alt: "Preview", title: "Open full size" });
    img.addEventListener("click", () => window.open(url, "_blank"));
    info.replaceChildren(
      el("div", {}, `Page ${page + 1}: ${src.width}×${src.height}, ${fmtBytes(before)}`),
      el("div", {}, `→ ${res.headers.get("X-Output-Dimensions")} ${res.headers.get("X-Output-Format").toUpperCase()}, ` +
        `${fmtBytes(after)} (${pct}%)`),
      img);
  } catch (e) {
    info.textContent = `Preview failed: ${e.message}`;
  }
});

// ---------------------------------------------------------------- save
$("#save-btn").addEventListener("click", async () => {
  const c = state.comic;
  const mode = document.querySelector("input[name=mode]:checked").value;
  const opts = convertOptions();
  const msg = $("#save-msg");
  if (mode === "replace") {
    const infoNote = state.comicinfo ? "\nComic info will be replaced." : "";
    const lossy = infoNote + (!isNoopConvert(opts) ? "\nImages will be re-encoded; this cannot be undone." : "");
    const ext = c.file.toLowerCase().endsWith(".cbz") ? "" :
      `\nThe original ${c.name} will be deleted and replaced by a .cbz.`;
    if (!confirm(`Replace ${c.name}?\n${state.removed.size} page(s) will be removed.${lossy}${ext}`)) return;
  }
  state.busy = true;
  updateControls();
  msg.className = "msg";
  msg.textContent = "Saving…";
  const bar = $("#progress");
  bar.hidden = false; bar.value = 0;
  try {
    let job = await (await api("/api/save", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ file: c.file, remove: [...state.removed], convert: opts,
        rename: $("#rename").checked, mode, comicinfo: state.comicinfo }),
    })).json();
    while (job.state === "running") {
      await new Promise((r) => setTimeout(r, 400));
      job = await (await api(`/api/jobs/${job.id}`)).json();
      bar.max = job.total || 1; bar.value = job.done;
      msg.textContent = `Saving… ${job.done} / ${job.total} pages`;
    }
    if (job.state === "error") throw new Error(job.error);
    const r = job.result;
    msg.className = "msg ok";
    msg.textContent = `Saved ${r.output} — ${r.pages_after} of ${r.pages_before} pages, ` +
      `${fmtBytes(r.bytes_before)} → ${fmtBytes(r.bytes_after)}` +
      (r.removed_original ? " (original removed)" : "");
    state.busy = false;
    state.removed.clear();
    await browse(state.dir);
    const saved = $("#save-msg").textContent;
    await openComic(r.output);
    msg.className = "msg ok";
    msg.textContent = saved;
  } catch (e) {
    msg.className = "msg err";
    msg.textContent = `Error: ${e.message}`;
  } finally {
    state.busy = false;
    bar.hidden = true;
    updateControls();
  }
});

// ---------------------------------------------------------------- comic info
const infoInputs = {};   // field name -> input element

function buildInfoForm() {
  const box = $("#info-fields");
  box.replaceChildren();
  for (const f of state.config.comicinfo_fields) {
    let input;
    if (f.kind === "enum") {
      input = el("select", {}, el("option", { value: "" }, "—"),
        ...f.options.map((o) => el("option", { value: o }, o)));
    } else if (f.kind === "text") {
      input = el("textarea", { rows: 4 });
    } else {
      input = el("input", { type: f.kind === "int" ? "number" : "text" });
    }
    input.addEventListener("input", () => input.parentElement.classList.remove("changed"));
    infoInputs[f.name] = input;
    box.append(el("label", { class: f.kind === "text" ? "wide" : "" }, f.name, input));
  }
}

function setInfoForm(values, markChanged = false) {
  for (const [name, input] of Object.entries(infoInputs)) {
    if (!(name in values)) continue;
    const changed = markChanged && input.value !== String(values[name]);
    input.value = values[name];
    input.parentElement.classList.toggle("changed", changed);
  }
}

function readInfoForm() {
  const out = {};
  for (const [name, input] of Object.entries(infoInputs)) {
    const v = input.value.trim();
    if (v) out[name] = v;
  }
  return out;
}

$("#info-btn").addEventListener("click", async () => {
  const c = state.comic;
  $("#info-title").textContent = `Comic info — ${c.name}`;
  $("#fetch-msg").textContent = "";
  $("#fetch-notes").replaceChildren();
  $("#info-problem").hidden = true;
  for (const input of Object.values(infoInputs)) { input.value = ""; input.parentElement.classList.remove("changed"); }
  try {
    const data = await (await api(`/api/comicinfo?${q({ file: c.file })}`)).json();
    if (data.problem) { $("#info-problem").textContent = data.problem; $("#info-problem").hidden = false; }
    let values = state.comicinfo || data.values;
    if (!state.comicinfo && !data.exists) {
      values = { ...values, ...Object.fromEntries(Object.entries(data.guess).filter(([, v]) => v)) };
    }
    setInfoForm(values);
    $("#info-dialog").showModal();
  } catch (e) {
    alert(`Could not read comic info:\n${e.message}`);
  }
});

$("#info-fetch").addEventListener("click", async () => {
  const msg = $("#fetch-msg");
  const form = readInfoForm();
  msg.className = "msg";
  msg.textContent = "Fetching…";
  $("#fetch-notes").replaceChildren();
  $("#info-fetch").disabled = true;
  try {
    const res = await (await api("/api/comicinfo/fetch", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        file: state.comic.file, series: form.Series || "", number: form.Number || "",
        url: $("#src-url").value,
      }),
    })).json();
    // Only empty fields are filled. Publisher is the one exception: it is always DC Comics.
    const fill = {};
    const kept = [];
    for (const [name, value] of Object.entries(res.values)) {
      if (!infoInputs[name]) continue;
      if (!infoInputs[name].value.trim() || name === "Publisher") fill[name] = value;
      else if (infoInputs[name].value.trim() !== value) kept.push(name);
    }
    const filled = Object.entries(fill).filter(([n, v]) => infoInputs[n].value !== v).length;
    setInfoForm(fill, true);
    msg.className = "msg ok";
    msg.textContent = `Filled ${filled} fields (green border).` +
      (kept.length ? ` Kept your values for: ${kept.join(", ")}.` : "");
    $("#fetch-notes").replaceChildren(...res.notes.map((n) => el("li", {}, n)));
  } catch (e) {
    msg.className = "msg err";
    msg.textContent = e.message;
  } finally {
    $("#info-fetch").disabled = false;
  }
});

$("#info-form").addEventListener("submit", (ev) => ev.preventDefault());
$("#info-clear").addEventListener("click", () => {
  for (const input of Object.values(infoInputs)) input.value = "";
});
$("#info-cancel").addEventListener("click", () => $("#info-dialog").close());
$("#info-apply").addEventListener("click", () => {
  const values = readInfoForm();
  const bad = Object.entries(values).find(([n, v]) =>
    ["Count", "Volume", "AlternateCount", "Year", "Month", "Day"].includes(n) && !/^-?\d+$/.test(v));
  if (bad) { alert(`${bad[0]} must be a whole number`); return; }
  state.comicinfo = values;
  $("#info-dialog").close();
  updateControls();
});
$("#info-discard").addEventListener("click", () => { state.comicinfo = null; updateControls(); });

// ---------------------------------------------------------------- init
(async function init() {
  state.config = await (await api("/api/config")).json();
  const labels = { jpeg: "JPEG", png: "PNG", webp: "WebP", avif: "AVIF" };
  for (const f of state.config.formats) $("#format").append(el("option", { value: f }, labels[f] || f));
  const sizeIdx = Number(localStorage.getItem("thumbSize") ?? 1);
  $("#thumb-size").max = state.config.thumb_sizes.length - 1;
  $("#thumb-size").value = sizeIdx;
  state.thumbSize = state.config.thumb_sizes[sizeIdx] || 240;
  if (state.config.memory_kept === false) {
    $("#ads-manage").textContent = "Ad memory ⚠";
    $("#ads-manage").title = "Warning: the memory is not stored on a volume and is lost when the container is recreated";
  }
  buildInfoForm();
  loadSettings();
  updateControls();
  await browse(decodeURIComponent(location.hash.slice(1)));
})();
