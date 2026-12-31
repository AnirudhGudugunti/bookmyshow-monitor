"use strict";
// Dashboard logic. Everything comes from the local API (/api/*): the page polls /api/state every
// 3 s, redraws when the data changed, and sends user actions as JSON requests.

const $ = (sel, el = document) => el.querySelector(sel);   // shorthand for querySelector
// Escape text before putting it in HTML (movie/theatre names come from the internet).
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const FILTER_KEYS = ["date_from", "date_to", "name", "screens", "times", "rows", "seat_range", "min_consecutive"];
const SHOW_KEYS = ["date_from", "date_to", "name", "screens", "times"];
const KIND_LABEL = { movie: "Movie", cinema: "Cinema", seat: "Seat layout" };
let state = null;          // last /api/state response
let editing = null;        // watch open in the Edit dialog
let settingsLoaded = false; // fill the settings form once, so polling doesn't overwrite typing

// Call the local API; throws an Error with the server's message on failure.
async function api(method, path, body) {
  const opts = { method, headers: {} };
  if (method !== "GET") {
    // The server only accepts JSON writes (blocks cross-site form posts), so always send JSON.
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body === undefined ? {} : body);
  }
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
  return data;
}

// Small pop-up message in the corner (red for errors).
function toast(msg, isErr = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (isErr ? " err" : "");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => t.classList.add("hidden"), isErr ? 7000 : 3500);
}

// 'YYYYMMDD' (how dates are stored) <-> 'YYYY-MM-DD' (what <input type=date> uses).
const toInputDate = (c) => (c && c.length === 8 ? `${c.slice(0, 4)}-${c.slice(4, 6)}-${c.slice(6)}` : "");
// 'YYYYMMDD' -> 'Fri, 01 Jan 2027'.
const fmtDateCode = (c) => {
  if (!c || c.length !== 8) return c || "";
  const d = new Date(`${toInputDate(c)}T00:00:00+05:30`);
  return d.toLocaleDateString("en-IN", { weekday: "short", day: "2-digit", month: "short", year: "numeric", timeZone: "Asia/Kolkata" });
};
// ISO timestamp -> "12s ago (31 Dec, 01:47:30 pm IST)".
function fmtWhen(iso) {
  if (!iso) return "never";
  const d = new Date(iso);
  const secs = Math.round((Date.now() - d.getTime()) / 1000);
  const rel = secs < 60 ? `${Math.max(secs, 0)}s ago` : secs < 3600 ? `${Math.round(secs / 60)}m ago`
    : secs < 86400 ? `${Math.round(secs / 3600)}h ago` : `${Math.round(secs / 86400)}d ago`;
  const abs = d.toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit" });
  return `${rel} (${abs} IST)`;
}
// A time span that tickTimes() can refresh in place.
const when = (iso, prefix = "") => `<span data-ts="${esc(iso || "")}" data-prefix="${esc(prefix)}">${esc(prefix + fmtWhen(iso))}</span>`;
// "in 12s" countdown text from an absolute due time (ms), or "paused"/"soon".
function nextText(due) {
  if (due === "paused") return "paused";
  if (!due) return "soon";
  return `in ${Math.max(0, Math.round((Number(due) - Date.now()) / 1000))}s`;
}
// Refresh relative times without rebuilding the page (so buttons are never swapped mid-click).
function tickTimes() {
  document.querySelectorAll("[data-ts]").forEach((el) => { el.textContent = el.dataset.prefix + fmtWhen(el.dataset.ts); });
  document.querySelectorAll("[data-due]").forEach((el) => { el.textContent = nextText(el.dataset.due); });
}

// The grey "chips" summarising a watch's filters.
function filterChips(w) {
  const f = w.filters || {};
  const chips = [];
  if (f.date_from) chips.push(f.date_to ? `${fmtDateCode(f.date_from)} → ${fmtDateCode(f.date_to)}` : fmtDateCode(f.date_from));
  else if (f.date_to) chips.push(`until ${fmtDateCode(f.date_to)}`);
  if (f.name) chips.push(`${w.kind === "movie" ? "theatre" : "movie"}: ${f.name}`);
  if (f.screens) chips.push(`screen: ${f.screens}`);
  if (f.times) chips.push(`time: ${f.times}`);
  if (f.rows) chips.push(`rows: ${f.rows}`);
  if (f.seat_range) chips.push(`seats ${f.seat_range}`);
  if (f.min_consecutive > 1) chips.push(`${f.min_consecutive}+ together`);
  if (!chips.length) chips.push(w.kind === "seat" ? "any free seat" : "any showtime");
  return chips.map((c) => `<span class="chip">${esc(c)}</span>`).join("");
}

// Coloured status pill: checking / paused / ok / check failed / pending.
function statusBadge(w) {
  if (w.checking) return `<span class="badge checking">checking…</span>`;
  if (!w.enabled) return `<span class="badge">paused</span>`;
  if (w.status === "ok") return `<span class="badge ok">ok</span>`;
  if (w.status === "error") return `<span class="badge error">check failed</span>`;
  return `<span class="badge pending">pending</span>`;
}

// Collapsible table of the shows currently matching a watch (from its last check).
function matchesTable(w) {
  if (!w.matches || !w.matches.length) return "";
  const rows = w.matches.map((m) => `<tr>
      <td>${esc(fmtDateCode(m.date))}<br>${esc(m.time)}</td>
      <td>${esc(w.kind === "cinema" ? m.movie : m.venue)}</td>
      <td>${esc([m.screen, m.fmt].filter(Boolean).join(" · ") || "—")}</td>
      <td class="${m.status === "sold out" ? "st-sold" : ""}">${esc(m.status)}${m.free_total != null ? ` · ${m.free_total} free` : ""}</td>
      <td>${esc(m.seats || "")}</td>
      <td>${m.seat_url ? `<a href="${esc(m.seat_url)}" target="_blank" rel="noopener">seats ↗</a>` : ""}</td></tr>`).join("");
  return `<details><summary>${w.matches.length} matching show(s)</summary><table>
    <tr><th>When (IST)</th><th>${w.kind === "cinema" ? "Movie" : "Theatre"}</th><th>Screen</th><th>Status</th><th>Matching seats</th><th></th></tr>
    ${rows}</table></details>`;
}

// Draw the watchlist cards (status, last successful check, next check, errors, matches).
function renderWatches() {
  const box = $("#watches");
  if (!state.watches.length) {
    box.innerHTML = `<div class="empty">No watches yet. Paste a BookMyShow link above.</div>`;
    return;
  }
  box.innerHTML = state.watches.map((w) => {
    const cls = !w.enabled ? "paused" : w.status;
    const title = w.label || w.meta?.movie || w.url;
    const due = !w.enabled ? "paused" : w.next_check_in != null ? String(Date.now() + w.next_check_in * 1000) : "";
    return `<div class="watch ${esc(cls)}" data-id="${w.id}">
      <div class="watch-head">
        <div>
          <span class="watch-title">${esc(title)}</span>
          <span class="badge kind">${esc(KIND_LABEL[w.kind] || w.kind)}</span>${statusBadge(w)}
          <div class="watch-url"><a href="${esc(w.url)}" target="_blank" rel="noopener">${esc(w.url)}</a></div>
        </div>
        <div class="actions">
          <button data-act="check">Check now</button>
          <button data-act="toggle">${w.enabled ? "Pause" : "Resume"}</button>
          <button data-act="edit">Edit</button>
          <button data-act="history">History</button>
          <button data-act="delete" class="danger">Delete</button>
        </div>
      </div>
      <div class="chips">${filterChips(w)}</div>
      <div class="facts">
        <div><b>Last successful check</b>${when(w.last_success_at)}</div>
        <div><b>Last check</b>${when(w.last_check_at)}</div>
        <div><b>Next check</b><span data-due="${esc(due)}">${esc(nextText(due))}</span></div>
        <div><b>Current status</b>${esc(w.summary || "Not checked yet")}</div>
      </div>
      ${w.status === "error" && w.last_error ? `<div class="error-box"><b>Check failed${w.failures > 1 ? ` (${w.failures}× in a row)` : ""}:</b> ${esc(w.last_error)}</div>` : ""}
      ${w.meta?.note ? `<div class="muted small">${esc(w.meta.note)}</div>` : ""}
      ${matchesTable(w)}
      <div class="history" hidden></div>
    </div>`;
  }).join("");
}

// Draw the "Recent alerts" list with delivery status.
function renderAlerts() {
  const box = $("#alerts");
  if (!state.alerts.length) {
    box.innerHTML = `<div class="muted">No alerts yet.</div>`;
    return;
  }
  box.innerHTML = state.alerts.map((a) => {
    const sent = a.sent_at ? (a.error ? `<span class="muted">${esc(a.error)}</span>` : `<span style="color:var(--ok)">${when(a.sent_at, "sent ")}</span>`)
      : `<span style="color:var(--err)">not delivered yet (${a.attempts} attempt(s))${a.error ? ": " + esc(a.error) : ""}</span>`;
    return `<div class="alert">
      <div class="alert-title">${esc(a.title)} <span class="badge">${esc(a.kind)}</span></div>
      <pre>${esc(a.message)}</pre>
      <div class="small">${sent}${a.web_link ? ` · <a href="${esc(a.web_link)}" target="_blank" rel="noopener">BookMyShow page ↗</a>` : ""}
        ${a.app_link ? ` · <span class="muted" title="${esc(a.app_link)}">app link: ${esc(a.app_link.slice(0, 60))}…</span>` : ""}</div>
    </div>`;
  }).join("");
}

// Header topic, interval label, phone-setup hint and (once) the settings form values.
function renderSettings() {
  const s = state.settings;
  $("#topicInfo").textContent = `ntfy: ${s.ntfy_server.replace(/^https?:\/\//, "")}/${s.ntfy_topic}`;
  $("#intervalInfo").textContent = `· checks every ${state.interval}s`;
  $("#topicCode").textContent = s.ntfy_topic;
  $("#serverCode").textContent = s.ntfy_server;
  const form = $("#settingsForm");
  form.interval_seconds.min = state.min_interval;
  if (!settingsLoaded) {
    for (const el of form.elements) if (el.name && s[el.name] !== undefined) el.value = s[el.name];
    settingsLoaded = true;
  }
}

let lastSig = "";
// Poll the server; redraw only if something changed (force=true always redraws).
async function refresh(force = false) {
  try {
    state = await api("GET", "/api/state");
    // next_check_in counts down every poll; leave it out so an idle page isn't rebuilt.
    const sig = JSON.stringify([state.watches.map((w) => ({ ...w, next_check_in: w.next_check_in == null })), state.alerts, state.settings, state.interval]);
    if (!force && sig === lastSig) {
      tickTimes();
      return;
    }
    lastSig = sig;
    // Avoid wiping open <details>/history while the user reads them.
    const open = [...document.querySelectorAll(".watch details[open]")].map((d) => d.closest(".watch").dataset.id);
    const hist = [...document.querySelectorAll(".watch .history:not([hidden])")].map((h) => [h.closest(".watch").dataset.id, h.innerHTML]);
    renderWatches();
    open.forEach((id) => { const d = document.querySelector(`.watch[data-id="${id}"] details`); if (d) d.open = true; });
    hist.forEach(([id, html]) => { const h = document.querySelector(`.watch[data-id="${id}"] .history`); if (h) { h.innerHTML = html; h.hidden = false; } });
    renderAlerts();
    renderSettings();
  } catch (e) {
    toast(`Can't reach the monitor: ${e.message}`, true);
  }
}

// Collect the filter inputs of a form (Add or Edit) into the object the API expects.
function readFilters(form) {
  const f = {};
  for (const k of FILTER_KEYS) f[k] = form.elements[k] ? form.elements[k].value.trim() : "";
  return f;
}

let parseTimer;
// As the user pastes a link, ask the server what it is (debounced 250 ms), show a preview,
// hide show filters for seat-layout links and prefill the date from the link.
$("#url").addEventListener("input", () => {
  clearTimeout(parseTimer);
  parseTimer = setTimeout(async () => {
    const url = $("#url").value.trim();
    const info = $("#linkInfo");
    if (!url) { info.textContent = ""; $("#showFilters").classList.remove("hidden"); return; }
    try {
      const p = await api("POST", "/api/parse", { url });
      const bits = [`${KIND_LABEL[p.kind]} link`, p.city && `city: ${p.city}`, p.event_code && `event ${p.event_code}`,
        p.venue_code && `venue ${p.venue_code}`, p.session_id && `session ${p.session_id}`, p.date_code && `date ${fmtDateCode(p.date_code)}`];
      info.style.color = "";
      info.textContent = "✓ " + bits.filter(Boolean).join(" · ");
      $("#showFilters").classList.toggle("hidden", p.kind === "seat");
      $("#nameLabel").textContent = p.kind === "cinema" ? "Movie name contains" : "Theatre name contains";
      $("#addForm").elements.name.placeholder = p.kind === "cinema" ? "Dune, Avengers" : "AMB, Prasads";
      const df = $("#addForm").elements.date_from;
      if (p.date_code && !df.value && p.kind !== "seat") df.value = toInputDate(p.date_code);
    } catch (e) {
      info.style.color = "var(--err)";
      info.textContent = "✗ " + e.message;
    }
  }, 250);
});

// "Add watch": send link + filters; the server validates them and checks the new watch at once.
$("#addForm").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const form = ev.target;
  const btn = form.querySelector("button[type=submit]");
  btn.disabled = true;
  try {
    await api("POST", "/api/watches", { url: form.url.value.trim(), label: form.label.value.trim(), filters: readFilters(form) });
    form.reset();
    $("#linkInfo").textContent = "";
    $("#showFilters").classList.remove("hidden");
    toast("Watch added — first check starting");
    refresh();
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
  }
});

// One click handler for all watch-card buttons (Check now / Pause / Edit / History / Delete).
$("#watches").addEventListener("click", async (ev) => {
  const btn = ev.target.closest("button[data-act]");
  if (!btn) return;
  const el = btn.closest(".watch");
  const id = el.dataset.id;
  const w = state.watches.find((x) => String(x.id) === id);
  const act = btn.dataset.act;
  try {
    if (act === "check") {
      btn.disabled = true;
      btn.textContent = "Checking…";
      const r = await api("POST", `/api/watches/${id}/check`);
      toast(r.ok ? `Check OK: ${r.summary}` : `Check failed: ${r.errors.join("; ")}`, !r.ok);
    } else if (act === "toggle") {
      await api("PUT", `/api/watches/${id}`, { enabled: !w.enabled });
    } else if (act === "delete") {
      if (!confirm(`Delete watch "${w.label || w.url}"?`)) return;
      await api("DELETE", `/api/watches/${id}`);
    } else if (act === "edit") {
      openEdit(w);
      return;
    } else if (act === "history") {
      const h = el.querySelector(".history");
      if (!h.hidden) { h.hidden = true; return; }
      const rows = await api("GET", `/api/watches/${id}/checks`);
      h.innerHTML = `<table><tr><th>When</th><th>Result</th></tr>${rows.map((c) =>
        `<tr><td>${esc(fmtWhen(c.at))}</td><td style="color:${c.ok ? "inherit" : "var(--err)"}">${c.ok ? "✓" : "✗"} ${esc(c.detail)}</td></tr>`).join("")}</table>`;
      h.hidden = false;
      return;
    }
    refresh();
  } catch (e) {
    toast(e.message, true);
    refresh();
  }
});

// Fill and open the Edit dialog for a watch.
function openEdit(w) {
  editing = w;
  const form = $("#editForm");
  form.label.value = w.label || "";
  for (const k of FILTER_KEYS) {
    const v = w.filters?.[k] ?? "";
    form.elements[k].value = k.startsWith("date") ? toInputDate(v) : (k === "min_consecutive" && !v ? "" : v);
  }
  form.querySelectorAll(".sf").forEach((l) => l.classList.toggle("hidden", w.kind === "seat"));
  $("#editDialog").showModal();
}

// Edit dialog closed: if "Save" was pressed, send the new label/filters.
$("#editDialog").addEventListener("close", async () => {
  if ($("#editDialog").returnValue !== "save" || !editing) return;
  const form = $("#editForm");
  try {
    await api("PUT", `/api/watches/${editing.id}`, { label: form.label.value.trim(), filters: readFilters(form) });
    toast("Watch updated");
  } catch (e) {
    toast(e.message, true);
  }
  editing = null;
  refresh();
});

// Save settings (interval, ntfy server/topic/token, priority, failure alerts).
$("#settingsForm").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const body = {};
  for (const el of ev.target.elements) if (el.name) body[el.name] = el.value;
  try {
    await api("PUT", "/api/settings", body);
    settingsLoaded = false;
    toast("Settings saved");
    refresh(true);
  } catch (e) {
    toast(e.message, true);
  }
});

// "Send test notification": the server publishes a sample alert to your ntfy topic.
$("#testBtn").addEventListener("click", async () => {
  const btn = $("#testBtn");
  btn.disabled = true;
  try {
    await api("POST", "/api/test-notification");
    toast(`Test notification sent to topic "${state.settings.ntfy_topic}"`);
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
    refresh();
  }
});

// Start: draw now, poll the server every 3 s, update "x s ago" texts every second.
refresh();
setInterval(refresh, 3000);
setInterval(tickTimes, 1000);
