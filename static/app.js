/* AvalAI Panel - front end (vanilla JS, no build step) */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);

function h(tag, props, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === false || v == null) continue;
    if (k === "class") e.className = v;
    else if (k === "text") e.textContent = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v === true) e.setAttribute(k, "");
    else e.setAttribute(k, v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) e.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  return e;
}

const S = {
  models: [], paramSets: {}, current: null,
  files: {},            // kind -> [File]
  getters: [],          // functions returning [name, value] for the current form
  avail: null,          // Set of model ids that exist on the account (after "Check my models")
  remoteExtra: [],      // account models that are not in models.json
  results: [], resultSeq: 0,
  logs: [], selectedLog: null, seenLogId: 0,
};

/* ------------------------------------------------------------------ helpers */
async function api(path, opts = {}) {
  try {
    const res = await fetch(path, {
      method: opts.method || "GET",
      headers: opts.body ? { "Content-Type": "application/json" } : undefined,
      body: opts.body ? JSON.stringify(opts.body) : undefined,
      signal: opts.signal,
    });
    return await res.json();
  } catch (e) {
    if (e.name === "AbortError") return { ok: false, error: { message: "Cancelled in the panel (the request may still finish upstream)." }, aborted: true };
    return { ok: false, error: { message: "Cannot reach the local server: " + e.message } };
  }
}

let toastTimer;
function toast(msg, ms = 3500) {
  const t = $("#toast");
  t.textContent = msg; t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), ms);
}

function fileToB64(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result).split(",")[1] || "");
    r.onerror = () => reject(r.error);
    r.readAsDataURL(file);
  });
}

function mimeOk(file, patterns) {
  if (!patterns || !patterns.length) return true;
  const t = file.type || "";
  return patterns.some((p) => (p.endsWith("/*") ? t.startsWith(p.slice(0, -1)) : t === p));
}

const fmtMB = (b) => (b / 1048576).toFixed(b > 10485760 ? 0 : 1) + " MB";
const store = {
  get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* ignore */ } },
};

/* ------------------------------------------------------------------ settings + key status */
async function refreshConfig() {
  const c = await api("/api/config");
  const pill = $("#key-status");
  if (c.key_set) { pill.textContent = "API key ✓"; pill.className = "pill ok"; }
  else { pill.textContent = "No API key"; pill.className = "pill bad"; }
  pill.style.cursor = "pointer";
  return c;
}

async function openSettings() {
  const c = await refreshConfig();
  $("#set-base").value = c.base_url || "";
  $("#set-key").value = "";
  $("#set-key").placeholder = c.key_set ? "leave empty to keep the current key" : "paste your AvalAI key";
  $("#set-key-hint").textContent = c.key_from_env
    ? "Using the AVALAI_API_KEY environment variable (it overrides the saved key)."
    : c.key_set ? `Saved key: ${c.key_masked}  (stored in data/config.json on this computer)` : "Stored only in data/config.json on this computer.";
  $("#settings-dialog").showModal();
}

/* ------------------------------------------------------------------ models + sidebar */
const CATS = [["image", "Image"], ["text", "Text & vision"], ["audio", "Audio"]];

async function loadModels() {
  const d = await api("/api/models");
  if (d.error) { toast("models.json problem: " + (d.error.message || d.error)); return; }
  S.models = d.models; S.paramSets = d.param_sets || {};
  renderSidebar();
  const last = store.get("lastModel", null);
  const m = S.models.find((x) => x.id === last) || S.models[0];
  if (m) selectModel(m);
}

function renderSidebar() {
  const q = $("#model-search").value.trim().toLowerCase();
  const nav = $("#model-list");
  nav.replaceChildren();
  const match = (m) => !q || (m.id + " " + (m.label || "")).toLowerCase().includes(q);
  const add = (title, list) => {
    list = list.filter(match);
    if (!list.length) return;
    nav.append(h("div", { class: "group-title", text: title }));
    for (const m of list) nav.append(modelButton(m));
  };
  for (const [cat, title] of CATS) add(title, S.models.filter((m) => m.category === cat));
  if (S.remoteExtra.length) add("Other models on your account", S.remoteExtra);
  if (!nav.children.length) nav.append(h("div", { class: "muted pad", text: "No models match." }));
}

function modelButton(m) {
  let dot = "dot";
  if (S.avail && !m.adhoc) dot += S.avail.has(m.id) ? " yes" : " no";
  const title = m.adhoc ? "Found on your account, not in models.json" : S.avail ? (S.avail.has(m.id) ? "Available on your account" : "Not listed on your account") : "";
  return h("button", { class: "model-item" + (S.current && S.current.id === m.id ? " active" : ""), title, onclick: () => selectModel(m) },
    h("span", { class: dot }),
    h("span", { class: "name", text: m.label || m.id }),
    m.supports && m.supports.edit ? h("span", { class: "tag", text: "edit" }) : null,
    m.adhoc ? h("span", { class: "tag", text: "new" }) : null);
}

/* ------------------------------------------------------------------ workspace form */
function saveDraft() {
  if (!S.current) return;
  const drafts = store.get("drafts", {});
  const prompt = $("#f-prompt");
  const params = {};
  for (const g of S.getters) { const [k, v] = g(); params[k] = v; }
  drafts[S.current.id] = { prompt: prompt ? prompt.value : "", params, extra: $("#f-extra") ? $("#f-extra").value : "" };
  store.set("drafts", drafts);
}

function selectModel(m) {
  saveDraft();
  S.current = m; S.files = {};
  store.set("lastModel", m.id);
  renderSidebar();
  renderWorkspace();
}

const INPUT_TEXT = {
  image: (m) => m.category === "image"
    ? { title: "Reference / edit images", hint: "Optional. With images attached, the edit endpoint is used; without, a new image is generated." }
    : { title: "Images (vision)", hint: "Optional. Attach images for the model to look at." },
  mask: () => ({ title: "Mask", hint: "Optional. PNG with transparent areas marking where to edit; same size as the first image." }),
  audio: () => ({ title: "Audio file", hint: "Required." }),
};

function capabilityChips(m) {
  const out = [];
  const ins = m.inputs || {};
  const kinds = { image: "Image", text: "Text", audio: "Audio" };
  out.push("Output: " + ({ image: "image", text: "text", audio: m.adapter === "audio_transcribe" ? "text" : "audio" }[m.category] || m.category));
  out.push(m.adapter === "audio_transcribe" ? "Input: audio file" : m.adapter === "audio_speech" ? "Input: text" : "Input: text prompt");
  if (ins.image) out.push(`up to ${ins.image.max} image${ins.image.max > 1 ? "s" : ""}${m.category === "image" ? (m.supports && m.supports.edit ? " (edit)" : "") : " (vision)"}`);
  if (ins.mask) out.push("mask");
  if (m.category === "image" && !(m.supports && m.supports.edit) && !ins.image && !m.adhoc) out.push("generate only");
  return out;
}

function renderWorkspace() {
  const m = S.current, ws = $("#workspace");
  ws.replaceChildren();
  S.getters = [];
  const draft = (store.get("drafts", {}) || {})[m.id] || {};

  ws.append(h("div", { class: "ws-head" }, h("h2", { text: m.label || m.id }), h("code", { text: m.id })));
  const desc = m.description || (m.adhoc ? "Found on your account but not in models.json, so there is no description and the inputs/parameters are guessed. Add it to models.json to customise." : "");
  if (desc) ws.append(h("p", { class: "ws-desc", text: desc }));
  const chips = capabilityChips(m);
  if (chips.length) ws.append(h("div", { class: "ws-caps" }, chips.map((c) => h("span", { class: "chip", text: c }))));
  if (m.note) ws.append(h("p", { class: "ws-note warn", text: "Note: " + m.note }));

  for (const [kind, spec] of Object.entries(m.inputs || {})) ws.append(dropzone(kind, spec, m));

  const ta = h("textarea", { class: "input", id: "f-prompt", rows: "5", placeholder: m.prompt_placeholder || "" });
  ta.value = draft.prompt || "";
  ta.addEventListener("keydown", (e) => { if ((e.ctrlKey || e.metaKey) && e.key === "Enter") run(); });
  ws.append(h("label", { class: "field" }, h("span", { text: m.prompt_label || "Prompt" }), ta));

  if ((m.params || []).length) {
    const grid = h("div", { class: "params" });
    for (const p of m.params) grid.append(paramControl(p, draft.params ? draft.params[p.name] : undefined));
    ws.append(grid);
  }

  const extra = h("textarea", { class: "input mono", id: "f-extra", rows: "3", spellcheck: "false", placeholder: '{ "watermark": false }' });
  extra.value = draft.extra || "";
  const extraErr = h("div", { class: "err-inline", id: "f-extra-err" });
  extra.addEventListener("input", () => { extraErr.textContent = ""; });
  ws.append(h("details", { class: "extra", open: !!(draft.extra || "").trim() },
    h("summary", { text: "Extra JSON (provider-specific fields, merged into the request body)" }), extra, extraErr));

  ws.append(h("div", { class: "actions" },
    h("button", { class: "btn primary", id: "btn-run", onclick: run, text: "Run" }),
    h("span", { class: "hint", text: "Ctrl/Cmd + Enter" })));
}

function paramControl(p, saved) {
  const val = saved !== undefined ? saved : p.default;
  let input;
  if (p.type === "select") {
    input = h("select", { class: "input" }, h("option", { value: "", text: "— default —" }), ...(p.options || []).map((o) => h("option", { value: o, text: o })));
    input.value = val ?? "";
  } else if (p.type === "textarea") {
    input = h("textarea", { class: "input", rows: "2" }); input.value = val ?? "";
  } else if (p.type === "number") {
    input = h("input", { class: "input", type: "number", min: p.min, max: p.max, step: p.step || "any" }); input.value = val ?? "";
  } else if (p.type === "combo") {
    const id = "dl-" + p.name + "-" + Math.random().toString(36).slice(2, 7);
    input = h("input", { class: "input", type: "text", list: id, placeholder: "default" }); input.value = val ?? "";
    const dl = h("datalist", { id }, ...(p.options || []).map((o) => h("option", { value: o })));
    S.getters.push(() => [p.name, input.value.trim()]);
    return h("label", { class: "field" }, h("span", { text: p.label || p.name }), input, dl);
  } else {
    input = h("input", { class: "input", type: "text" }); input.value = val ?? "";
  }
  S.getters.push(() => {
    const v = input.value;
    if (p.type === "number") return [p.name, v === "" ? "" : Number(v)];
    return [p.name, v.trim ? v.trim() : v];
  });
  return h("label", { class: "field" + (p.type === "textarea" ? " wide" : "") }, h("span", { text: p.label || p.name }), input);
}

/* ---- dropzones / uploads */
function dropzone(kind, spec, m) {
  const txt = INPUT_TEXT[kind] ? INPUT_TEXT[kind](m) : { title: kind, hint: "" };
  const max = spec.max || 1;
  const limits = [`up to ${max}`, spec.accept ? spec.accept.map((a) => a.replace(/^.*\//, "").toUpperCase()).join("/") : null, spec.max_mb ? `≤ ${spec.max_mb} MB each` : null].filter(Boolean).join(" · ");
  const count = h("span", { class: "count" });
  const thumbs = h("div", { class: "thumbs" });
  const picker = h("input", { type: "file", hidden: true, multiple: max > 1, accept: (spec.accept || []).join(",") });
  const box = h("div", { class: "drop", "data-kind": kind },
    h("div", { class: "drop-head" }, h("span", { class: "label", text: txt.title }), count),
    h("div", { class: "drop-hint", text: `${txt.hint} (${limits}) Drop files, paste from clipboard, or choose.` }),
    h("div", { class: "drop-actions" }, h("button", { type: "button", class: "btn small", onclick: () => picker.click(), text: "Choose files" }), picker),
    thumbs);
  const render = () => renderThumbs(kind, spec, thumbs, count);
  picker.addEventListener("change", () => { addFiles(kind, spec, [...picker.files]); picker.value = ""; });
  for (const ev of ["dragenter", "dragover"]) box.addEventListener(ev, (e) => { e.preventDefault(); box.classList.add("over"); });
  for (const ev of ["dragleave", "drop"]) box.addEventListener(ev, (e) => { e.preventDefault(); box.classList.remove("over"); });
  box.addEventListener("drop", (e) => addFiles(kind, spec, [...e.dataTransfer.files]));
  box._render = render;
  render();
  return box;
}

function addFiles(kind, spec, files) {
  const list = (S.files[kind] = S.files[kind] || []);
  const max = spec.max || 1;
  for (const f of files) {
    if (!mimeOk(f, spec.accept)) { toast(`${f.name}: type ${f.type || "unknown"} is not accepted here.`); continue; }
    if (spec.max_mb && f.size > spec.max_mb * 1048576) { toast(`${f.name}: ${fmtMB(f.size)} is over the ${spec.max_mb} MB limit.`); continue; }
    if (list.length >= max) {
      if (max === 1) list.length = 0; // single slot: replace
      else { toast(`This model accepts at most ${max} files here.`); break; }
    }
    list.push(f);
  }
  const box = document.querySelector(`.drop[data-kind="${kind}"]`);
  if (box) box._render();
}

function renderThumbs(kind, spec, thumbs, count) {
  const list = S.files[kind] || [];
  count.textContent = `${list.length} / ${spec.max || 1}`;
  thumbs.replaceChildren();
  list.forEach((f, i) => {
    const rm = h("button", { type: "button", class: "rm", title: "Remove", text: "×", onclick: () => { list.splice(i, 1); renderThumbs(kind, spec, thumbs, count); } });
    const isImg = (f.type || "").startsWith("image/");
    thumbs.append(h("div", { class: "thumb" + (isImg ? "" : " file") }, isImg ? h("img", { src: URL.createObjectURL(f), alt: f.name }) : null,
      h("div", { class: "fname", title: f.name, text: isImg ? f.name : `${f.name} (${fmtMB(f.size)})` }), rm));
  });
}

document.addEventListener("paste", (e) => {
  if (!S.current || !S.current.inputs || !S.current.inputs.image) return;
  const imgs = [...(e.clipboardData?.files || [])].filter((f) => f.type.startsWith("image/"));
  if (imgs.length) { e.preventDefault(); addFiles("image", S.current.inputs.image, imgs.map((f, i) => (f.name && f.name !== "image.png" ? f : new File([f], `pasted-${Date.now()}-${i}.png`, { type: f.type })))); }
});

/* ------------------------------------------------------------------ run */
async function run() {
  const m = S.current;
  if (!m) return;
  const btn = $("#btn-run");
  if (btn.disabled) return;

  let extra = {};
  const extraRaw = $("#f-extra").value.trim();
  if (extraRaw) {
    try { extra = JSON.parse(extraRaw); if (typeof extra !== "object" || Array.isArray(extra) || !extra) throw new Error("must be a JSON object"); }
    catch (e) { $("#f-extra-err").textContent = "Extra JSON: " + e.message; $("#f-extra").closest("details").open = true; return; }
  }
  const prompt = $("#f-prompt").value;
  const params = {};
  for (const g of S.getters) { const [k, v] = g(); if (v !== "" && v != null && !(typeof v === "number" && Number.isNaN(v))) params[k] = v; }
  saveDraft();

  btn.disabled = true; btn.textContent = "Running…";
  const id = ++S.resultSeq;
  const card = pendingCard(id, m);
  const ctrl = new AbortController();
  card._ctrl = ctrl;
  $("#results").prepend(card);

  let files = {};
  try {
    for (const [kind, list] of Object.entries(S.files)) {
      files[kind] = [];
      for (const f of list) files[kind].push({ name: f.name, type: f.type, data: await fileToB64(f) });
    }
  } catch (e) { finishCard(card, { ok: false, error: { message: "Could not read a file: " + e.message } }, m); resetRun(); return; }

  const res = await api("/api/run", { method: "POST", body: { model: m.id, adapter: m.adapter, prompt, params, extra, files }, signal: ctrl.signal });
  finishCard(card, res, m);
  resetRun();
  loadLogs(true);
}

function resetRun() { const b = $("#btn-run"); if (b) { b.disabled = false; b.textContent = "Run"; } }

function pendingCard(id, m) {
  const t0 = Date.now();
  const timer = h("span", { class: "meta", text: "0s" });
  const iv = setInterval(() => { timer.textContent = Math.floor((Date.now() - t0) / 1000) + "s"; }, 500);
  const card = h("div", { class: "card pending", "data-id": id },
    h("div", { class: "card-head" }, h("span", { class: "spinner" }), h("span", { class: "title", text: `${m.label || m.id} — waiting for AvalAI…` }), timer, h("span", { class: "topbar-spacer" }),
      h("button", { class: "btn small", text: "Stop waiting", onclick: () => card._ctrl && card._ctrl.abort() })));
  card._iv = iv;
  return card;
}

function logLinks(ids) {
  return (ids || []).filter(Boolean).map((i) => h("button", { class: "btn small", onclick: () => openLog(i), text: `log #${i}` }));
}

function finishCard(card, res, m) {
  clearInterval(card._iv);
  const close = h("button", { class: "btn small", title: "Remove this result", text: "✕", onclick: () => card.remove() });
  card.className = "card" + (res.ok ? "" : " error");
  card.replaceChildren();
  if (!res.ok) {
    const e = res.error || {};
    card.append(h("div", { class: "card-head" }, h("span", { class: "title", text: `${m.label || m.id} — failed` }), e.status ? h("span", { class: "meta", text: `HTTP ${e.status}` }) : null,
      h("span", { class: "topbar-spacer" }), ...logLinks(res.log_ids), close));
    card.append(h("div", { class: "err-msg", text: e.message || "Unknown error" }));
    if (e.body && typeof e.body === "object") card.append(h("pre", { class: "text mono", text: JSON.stringify(e.body, null, 2) }));
    if (res.log_ids && res.log_ids.length) { openLog(res.log_ids[res.log_ids.length - 1], true); }
    return;
  }
  const u = res.usage;
  const usage = u ? ` · ${u.total_tokens ?? ((u.input_tokens || 0) + (u.output_tokens || 0))} tokens` : "";
  card.append(h("div", { class: "card-head" }, h("span", { class: "title", text: m.label || m.id }), h("span", { class: "meta", text: `${(res.elapsed_ms / 1000).toFixed(1)}s${usage}` }),
    h("span", { class: "topbar-spacer" }), ...logLinks(res.log_ids), close));
  const images = res.outputs.filter((o) => o.type === "image");
  if (images.length) {
    const grid = h("div", { class: "imgs" });
    for (const o of images) grid.append(imageFigure(o));
    card.append(grid);
  }
  for (const o of res.outputs) {
    if (o.type === "text") card.append(textBlock(o));
    if (o.type === "audio") card.append(h("div", { class: "textout" }, h("div", { class: "label", text: "Audio" }), h("audio", { controls: true, src: o.url }),
      h("div", { class: "drop-actions", style: "margin-top:6px" }, h("a", { class: "btn small", href: o.url, download: o.name, text: "Download" }), h("span", { class: "meta muted", text: o.path }))));
  }
}

function imageFigure(o) {
  const src = o.url;
  const cap = h("figcaption", {}, h("a", { class: "btn small", href: src, target: "_blank", rel: "noopener", text: "Open" }));
  if (!o.remote) cap.append(h("a", { class: "btn small", href: src, download: o.name, text: "Download" }));
  const cur = () => S.current && S.current.inputs && S.current.inputs.image;
  cap.append(h("button", { class: "btn small", text: "Use as input", title: "Add to the current model's image inputs", onclick: async () => {
    const spec = cur();
    if (!spec) { toast("The selected model has no image input."); return; }
    try {
      const blob = await (await fetch(src)).blob();
      addFiles("image", spec, [new File([blob], o.name || "output.png", { type: blob.type || "image/png" })]);
      toast("Added to inputs.");
    } catch (e) { toast("Could not load the image: " + e.message); }
  } }));
  if (o.path) cap.append(h("span", { class: "meta muted", style: "align-self:center;font-size:11px", text: o.path }));
  if (o.note) cap.append(h("span", { class: "err-inline", text: o.note }));
  return h("figure", { class: "out" }, h("img", { src, alt: "output", loading: "lazy" }), cap);
}

function textBlock(o) {
  const pre = h("pre", { class: "text", text: o.text });
  return h("div", { class: "textout", style: "margin-top:10px" },
    h("div", { class: "drop-actions", style: "margin-bottom:4px" }, h("span", { class: "label", style: "margin:0", text: o.label || "Text" }),
      h("button", { class: "btn small", text: "Copy", onclick: () => { navigator.clipboard.writeText(o.text).then(() => toast("Copied")); } })), pre);
}

/* ------------------------------------------------------------------ check my models */
function guessAdhoc(r) {
  const id = r.id, low = id.toLowerCase();
  const mode = String(r.mode || r.type || "").toLowerCase();
  const text = mode + " " + low;
  if (/embed|moderation|rerank|video|sora|veo|realtime/.test(text)) return null;
  const imgIn = { image: { max: 10, accept: ["image/png", "image/jpeg", "image/webp"], max_mb: 20 } };
  let o;
  if (/transcri|whisper|stt/.test(text)) o = { adapter: "audio_transcribe", category: "audio", params: "stt", prompt_label: "Context hint (optional)", prompt_required: false, inputs: { audio: { max: 1, accept: ["audio/*", "video/mp4", "video/webm"], max_mb: 25 } } };
  else if (/speech|tts/.test(text)) o = { adapter: "audio_speech", category: "audio", params: "tts", prompt_label: "Text to speak" };
  else if (/gemini/.test(low) && /image/.test(low)) o = { adapter: "chat_image", category: "image", params: "chat_image", inputs: imgIn };
  else if (!mode.includes("chat") && /image|dall-e|flux|imagen|seedream|stable|sd3|qwen-image|ideogram/.test(text)) o = { adapter: "images", category: "image", params: "images_generic", inputs: imgIn };
  else o = { adapter: "chat_text", category: "text", params: "chat_text", inputs: imgIn };
  return { id, label: id, adhoc: true, supports: {}, ...o, params: S.paramSets[o.params] || [] };
}

async function checkModels() {
  const btn = $("#btn-check");
  btn.disabled = true; btn.textContent = "Checking…";
  const d = await api("/api/remote-models");
  btn.disabled = false; btn.textContent = "Check my models";
  if (!d.ok) { toast("Could not list models: " + (d.error?.message || "unknown error")); if (d.log_ids) openLog(d.log_ids[0], true); loadLogs(true); return; }
  const ids = d.models.map((r) => r.id).filter(Boolean);
  S.avail = new Set(ids);
  const known = new Set(S.models.map((m) => m.id));
  S.remoteExtra = d.models.filter((r) => r.id && !known.has(r.id)).map(guessAdhoc).filter(Boolean).sort((a, b) => a.id.localeCompare(b.id));
  const missing = S.models.filter((m) => !S.avail.has(m.id)).length;
  renderSidebar();
  toast(`${ids.length} models on your account · ${missing} of your registry models not found (red dot) · ${S.remoteExtra.length} extra usable models listed at the bottom.`, 7000);
  loadLogs(true);
}

/* ------------------------------------------------------------------ log drawer */
async function loadLogs(quiet) {
  const d = await api("/api/logs");
  S.logs = d.logs || [];
  const drawerOpen = !$("#log-drawer").hidden;
  const newErrors = S.logs.filter((e) => e.id > S.seenLogId && (e.error || (e.status && e.status >= 400))).length;
  const badge = $("#log-badge");
  badge.hidden = drawerOpen || !newErrors; badge.textContent = newErrors;
  if (drawerOpen) { renderLogList(); S.seenLogId = S.logs.length ? S.logs[S.logs.length - 1].id : 0; }
  return d;
}

function isErr(e) { return !!(e.error || (e.status && e.status >= 400)); }

function renderLogList() {
  const only = $("#log-errors-only").checked;
  const ul = $("#log-list");
  ul.replaceChildren();
  const items = S.logs.filter((e) => !only || isErr(e)).slice().reverse();
  if (!items.length) { ul.append(h("li", { class: "muted", text: "No requests yet." })); return; }
  for (const e of items) {
    let path = e.url; try { path = new URL(e.url).pathname; } catch { /* keep */ }
    ul.append(h("li", { class: e.id === S.selectedLog ? "active" : "", "data-id": e.id, onclick: () => selectLog(e.id) },
      h("span", { class: "st " + (isErr(e) ? "bad" : "ok"), text: e.status ?? "ERR" }),
      h("span", { class: "what", title: `${e.method} ${e.url}`, text: `${e.method} ${path}${e.note ? " · " + e.note : ""}` }),
      h("span", { class: "ms", text: e.elapsed_ms != null ? (e.elapsed_ms / 1000).toFixed(1) + "s" : "" })));
  }
}

function selectLog(id) {
  S.selectedLog = id;
  renderLogList();
  const e = S.logs.find((x) => x.id === id), box = $("#log-detail");
  box.replaceChildren();
  if (!e) { box.append(h("div", { class: "muted pad", text: "Entry no longer in memory." })); return; }
  const json = (o) => JSON.stringify(o, null, 2);
  box.append(
    h("div", { class: "line" }, h("strong", { text: `${e.method} ${e.url}` })),
    h("div", { class: "line muted", text: `#${e.id} · ${e.ts} · status ${e.status ?? "none"} · ${e.elapsed_ms ?? "?"} ms${e.note ? " · " + e.note : ""}` }));
  if (e.error) box.append(h("h4", { text: "Error" }), h("pre", { text: e.error }));
  box.append(h("h4", { text: "Request" }), h("pre", { text: json(e.request || {}) }));
  box.append(h("h4", { text: "Response" }), h("pre", { text: e.response ? json(e.response) : "(no response received)" }));
  box.append(h("h4", {}, "cURL ", h("button", { class: "btn small", text: "Copy", onclick: () => navigator.clipboard.writeText(e.curl).then(() => toast("cURL copied")) })),
    h("pre", { text: e.curl || "" }), h("div", { class: "muted", style: "font-size:11px;margin-top:4px", text: "Large base64 values are shortened in the log. Set AVALAI_API_KEY in your shell before running." }));
}

async function openLog(id, errorsOnly) {
  $("#log-drawer").hidden = false;
  await loadLogs(true);
  S.seenLogId = S.logs.length ? S.logs[S.logs.length - 1].id : 0;
  $("#log-badge").hidden = true;
  renderLogList();
  const target = id || (S.logs.length ? S.logs[S.logs.length - 1].id : null);
  if (target) selectLog(target);
}

function toggleLogs() {
  const d = $("#log-drawer");
  if (d.hidden) openLog(S.selectedLog || null); else d.hidden = true;
}

/* ------------------------------------------------------------------ wiring */
$("#model-search").addEventListener("input", renderSidebar);
$("#btn-settings").addEventListener("click", openSettings);
$("#key-status").addEventListener("click", openSettings);
$("#btn-check").addEventListener("click", checkModels);
$("#btn-logs").addEventListener("click", toggleLogs);
$("#log-close").addEventListener("click", () => { $("#log-drawer").hidden = true; });
$("#log-refresh").addEventListener("click", () => loadLogs().then(() => S.selectedLog && selectLog(S.selectedLog)));
$("#log-errors-only").addEventListener("change", renderLogList);
$("#log-clear").addEventListener("click", async () => { await api("/api/logs", { method: "DELETE" }); S.logs = []; S.selectedLog = null; S.seenLogId = 0; renderLogList(); $("#log-detail").replaceChildren(h("div", { class: "muted pad", text: "Log cleared." })); });
$("#log-download").addEventListener("click", () => {
  const blob = new Blob([S.logs.map((e) => JSON.stringify(e)).join("\n") + "\n"], { type: "application/x-ndjson" });
  const a = h("a", { href: URL.createObjectURL(blob), download: `avalai-log-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}.jsonl` });
  document.body.append(a); a.click(); a.remove();
});
$("#set-cancel").addEventListener("click", () => $("#settings-dialog").close());

/* factory reset */
function resetScopes() { return [...document.querySelectorAll('#reset-form input[name=scope]:checked')].map((i) => i.value); }
function updateResetBtn() { $("#reset-go").disabled = $("#reset-confirm").value.trim() !== "RESET" || !resetScopes().length; }
$("#set-reset").addEventListener("click", async () => {
  const c = await api("/api/config");
  $("#reset-env").hidden = !c.key_from_env;
  $("#reset-confirm").value = ""; updateResetBtn();
  $("#settings-dialog").close(); $("#reset-dialog").showModal();
});
$("#reset-confirm").addEventListener("input", updateResetBtn);
document.querySelectorAll("#reset-form input[name=scope]").forEach((i) => i.addEventListener("change", updateResetBtn));
$("#reset-cancel").addEventListener("click", () => $("#reset-dialog").close());
$("#reset-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const scopes = resetScopes();
  const r = await api("/api/reset", { method: "POST", body: { confirm: $("#reset-confirm").value.trim(), scopes } });
  if (!r.ok) { toast(r.error?.message || "Reset failed."); return; }
  $("#reset-dialog").close();
  if (scopes.includes("history")) { try { localStorage.removeItem("drafts"); localStorage.removeItem("lastModel"); } catch { /* ignore */ } }
  S.logs = []; S.selectedLog = null; S.seenLogId = 0; S.avail = null; S.remoteExtra = [];
  if (scopes.includes("outputs")) $("#results").replaceChildren();
  $("#log-list").replaceChildren(); $("#log-detail").replaceChildren(h("div", { class: "muted pad", text: "Select a request to inspect it." }));
  $("#log-badge").hidden = true;
  await refreshConfig(); renderSidebar();
  const parts = Object.entries(r.removed || {}).map(([k, v]) => `${k}: ${v}`).join(", ");
  toast("Reset done — " + parts + (r.key_from_env ? " (environment key still active)" : ""), 6000);
});
$("#set-clear-key").addEventListener("click", async () => {
  if (!confirm("Remove the saved API key from data/config.json?")) return;
  await api("/api/config", { method: "POST", body: { clear_key: true } });
  await refreshConfig(); $("#settings-dialog").close(); toast("Key removed.");
});
$("#settings-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const body = { base_url: $("#set-base").value, api_key: $("#set-key").value };
  const r = await api("/api/config", { method: "POST", body });
  if (!r.ok) { toast(r.error?.message || "Could not save."); return; }
  $("#settings-dialog").close(); await refreshConfig(); toast("Settings saved.");
});

(async function init() {
  const c = await refreshConfig();
  await loadModels();
  await loadLogs(true);
  if (!c.key_set) openSettings();
})();
