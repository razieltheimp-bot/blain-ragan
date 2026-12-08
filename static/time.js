/* Team hours & mileage: timesheet view, per-booking log, team settings. Uses helpers from app.js (window.Studio). */
(() => {
  "use strict";
  const S = () => window.Studio;
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const n = (v) => { const x = Math.round((Number(v) || 0) * 100) / 100; return String(x); };

  const view = { mode: "week", anchor: new Date(), worker: "" };
  let workers = [];

  // ---------- periods (weeks run Monday–Sunday) ----------
  function range() {
    const { iso, addDays } = S();
    const a = new Date(view.anchor.getFullYear(), view.anchor.getMonth(), view.anchor.getDate());
    if (view.mode === "week") {
      const start = addDays(a, -((a.getDay() + 6) % 7));
      return { start: iso(start), end: iso(addDays(start, 6)) };
    }
    const start = new Date(a.getFullYear(), a.getMonth(), 1);
    const end = new Date(a.getFullYear(), a.getMonth() + 1, 0);
    return { start: iso(start), end: iso(end) };
  }
  function shift(k) {
    const a = view.anchor;
    view.anchor = view.mode === "week" ? S().addDays(a, 7 * k) : new Date(a.getFullYear(), a.getMonth() + k, 1);
    render();
  }
  function label() {
    const { start, end } = range(), { niceDate, parseISO } = S();
    if (view.mode === "month") return parseISO(start).toLocaleDateString(undefined, { month: "long", year: "numeric" });
    return `${niceDate(start, { month: "short", day: "numeric" })} – ${niceDate(end, { month: "short", day: "numeric", year: "numeric" })}`;
  }

  async function loadWorkers() {
    workers = await S().api("GET", "/api/workers");
    return workers;
  }
  const isOwner = () => S().state.user.role === "owner";
  const myId = () => S().state.user.worker_id;

  // ---------- timesheet dialog ----------
  async function open() {
    view.anchor = new Date();
    await loadWorkers();
    $("#time-dlg").showModal();
    render();
  }

  async function render() {
    const { api, esc, money, niceDate } = S();
    const { start, end } = range();
    const q = `start=${start}&end=${end}`;
    const wq = view.worker ? `&worker_id=${view.worker}` : "";
    const [sum, rows] = view.rows = await Promise.all([
      api("GET", `/api/timelog/summary?${q}`), api("GET", `/api/timelog?${q}${wq}`),
    ]);
    const rate = sum.mileage_rate;
    const totals = sum.rows.filter((r) => isOwner() ? (r.entries || !view.worker) : true)
      .filter((r) => !view.worker || String(r.worker_id) === String(view.worker));
    const grand = totals.reduce((a, r) => ({ h: a.h + r.hours, m: a.m + r.miles }), { h: 0, m: 0 });

    $$("#time-dlg [data-mode]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.mode === view.mode)));
    $("#time-range").textContent = label();
    $("#time-csv").href = `/api/timelog.csv?${q}`;

    const noWorker = !isOwner() && !myId();
    $("#time-summary").innerHTML = noWorker
      ? `<p class="muted">To log your own hours and miles, open the calendar from your private chat with the studio bot (not a group).</p>`
      : `
      <div class="tcards">
        ${totals.filter((r) => r.entries || !isOwner()).map((r) => `
          <button class="tcard" data-w="${r.worker_id}" ${isOwner() ? "" : "disabled"}>
            <span class="tname">${esc(r.worker_name)}</span>
            <span class="tnums"><b>${n(r.hours)}</b> h <b>${n(r.miles)}</b> mi</span>
            <span class="tmoney">${[
              rate && r.miles ? `mileage ${money(r.miles * rate)}` : "",
              isOwner() && r.pay_rate && r.hours ? `pay ${money(r.hours * r.pay_rate)}` : "",
            ].filter(Boolean).join(" · ")}</span>
          </button>`).join("") || `<p class="muted">Nothing logged in this period yet.</p>`}
      </div>
      ${isOwner() && totals.filter((r) => r.entries).length > 1 ? `<p class="tgrand">Team total: <b>${n(grand.h)} hours</b>, <b>${n(grand.m)} miles</b>${rate ? ` (${money(grand.m * rate)} mileage)` : ""}</p>` : ""}`;

    if (isOwner()) {
      $("#time-worker").innerHTML = `<option value="">Everyone</option>` +
        workers.map((w) => `<option value="${w.id}" ${String(w.id) === String(view.worker) ? "selected" : ""}>${esc(w.name)}</option>`).join("");
    }
    $("#time-worker").hidden = !isOwner();

    $("#time-rows").innerHTML = rows.length ? rows.map((r) => `
      <tr data-e="${r.id}">
        <td>${niceDate(r.date)}</td>
        ${isOwner() ? `<td>${esc(r.worker_name)}</td>` : ""}
        <td>${r.booking_id ? `<a href="#" data-b="${r.booking_id}">${esc(r.client_name || `#${r.booking_id}`)}</a><small>${esc(r.shoot_type || "")}</small>` : `<span class="muted">General</span>`}
          ${r.note ? `<small>${esc(r.note)}</small>` : ""}</td>
        <td class="num">${r.clock_in ? `<span class="pill">on the clock</span> ` : ""}${n(r.hours)}</td>
        <td class="num">${n(r.miles_to)}</td>
        <td class="num">${n(r.miles_from)}</td>
        <td class="num"><b>${n(r.miles)}</b></td>
        <td class="acts"><button class="icon-btn" data-edit title="Edit">✎</button><button class="icon-btn" data-del title="Delete">🗑</button></td>
      </tr>`).join("")
      : `<tr><td colspan="8" class="empty">No entries in this period.</td></tr>`;
    $("#time-head-worker").hidden = !isOwner();
    resetForm();
  }

  // ---------- add / edit entry ----------
  let editingId = null;
  async function bookingOptions(day, selected) {
    const { api, esc } = S();
    const list = await api("GET", `/api/bookings?start=${day}&end=${day}`);
    $("#tf-booking").innerHTML = `<option value="">General (no specific shoot)</option>` +
      list.map((b) => `<option value="${b.id}" ${String(b.id) === String(selected) ? "selected" : ""}>${esc(b.client_name || b.title || "Shoot")} · ${esc(b.shoot_type)}${b.location ? ` · ${esc(b.location)}` : ""}</option>`).join("");
  }
  function resetForm() {
    editingId = null;
    const f = $("#time-form");
    f.reset();
    f.date.value = S().todayISO();
    $("#tf-worker-row").hidden = !isOwner();
    f.worker_id.innerHTML = workers.map((w) => `<option value="${w.id}">${S().esc(w.name)}</option>`).join("");
    if (view.worker) f.worker_id.value = view.worker;
    $("#tf-title").textContent = "Log time & miles";
    $("#tf-cancel").hidden = true;
    bookingOptions(f.date.value);
    $("#time-form").hidden = !isOwner() && !myId();
  }
  async function editEntry(id) {
    const e = (view.rows ? view.rows[1] : []).find((r) => r.id === id);
    if (!e) return;
    editingId = id;
    const f = $("#time-form");
    f.worker_id.value = e.worker_id; f.date.value = e.date; f.hours.value = n(e.hours) === "0" ? "" : n(e.hours);
    f.miles_to.value = n(e.miles_to) === "0" ? "" : n(e.miles_to); f.miles_from.value = n(e.miles_from) === "0" ? "" : n(e.miles_from);
    f.note.value = e.note || "";
    await bookingOptions(e.date, e.booking_id);
    $("#tf-title").textContent = `Edit entry · ${e.worker_name}`;
    $("#tf-cancel").hidden = false;
    f.hours.focus();
  }
  async function submit(ev) {
    ev.preventDefault();
    const { api, toast } = S(), f = ev.target;
    const data = {
      date: f.date.value, booking_id: f.booking_id.value || null, hours: f.hours.value || 0,
      miles_to: f.miles_to.value || 0, miles_from: f.miles_from.value || 0, note: f.note.value,
    };
    if (isOwner()) data.worker_id = Number(f.worker_id.value);
    if (isOwner() && !data.worker_id) return toast("Add a team member first (Settings → Team)");
    try {
      if (editingId) await api("PUT", `/api/timelog/${editingId}`, data);
      else await api("POST", "/api/timelog", data);
      toast(editingId ? "Entry updated" : "Logged");
      render();
    } catch (err) { toast(err.message); }
  }

  // ---------- booking editor section ----------
  async function bookingSection(b) {
    const box = $("#booking-time");
    if (!b) { box.hidden = true; return; }
    const { api, esc } = S();
    if (!workers.length) await loadWorkers().catch(() => {});
    const rows = await api("GET", `/api/bookings/${b.id}/timelog`);
    const canLog = isOwner() || myId();
    box.hidden = false;
    box.innerHTML = `
      <div class="bt-head">Hours &amp; miles <span class="muted small">— saved right away</span></div>
      ${rows.length ? `<table class="ttable compact"><thead><tr><th>Who</th><th class="num">Hours</th><th class="num">Mi there</th><th class="num">Mi back</th><th></th></tr></thead><tbody>
        ${rows.map((r) => `<tr><td>${esc(r.worker_name)}${r.clock_in ? ` <span class="pill">on the clock</span>` : ""}</td><td class="num">${n(r.hours)}</td><td class="num">${n(r.miles_to)}</td><td class="num">${n(r.miles_from)}</td>
          <td class="acts"><button type="button" class="icon-btn" data-bt-del="${r.id}" title="Delete">🗑</button></td></tr>`).join("")}
      </tbody></table>` : `<p class="muted small" style="margin:0">Nobody has logged time on this shoot yet.</p>`}
      ${canLog ? `<div class="row bt-add">
        ${isOwner() ? `<label>Who<select id="bt-worker">${workers.map((w) => `<option value="${w.id}">${esc(w.name)}</option>`).join("")}</select></label>` : ""}
        <label>Hours<input id="bt-hours" type="number" step="0.25" min="0" placeholder="0"></label>
        <label>Mi there<input id="bt-to" type="number" step="0.1" min="0" placeholder="0"></label>
        <label>Mi back<input id="bt-from" type="number" step="0.1" min="0" placeholder="0"></label>
        <button type="button" class="btn small" id="bt-save">Log</button>
      </div>` : ""}`;
    const save = $("#bt-save");
    if (save) save.onclick = async () => {
      const data = { booking_id: b.id, hours: $("#bt-hours").value || 0, miles_to: $("#bt-to").value || 0, miles_from: $("#bt-from").value || 0 };
      if (isOwner()) {
        if (!$("#bt-worker").value) return S().toast("Add a team member first (Settings → Team)");
        data.worker_id = Number($("#bt-worker").value);
      }
      try { await api("POST", "/api/timelog", data); S().toast("Logged"); bookingSection(b); }
      catch (err) { S().toast(err.message); }
    };
    $$("[data-bt-del]", box).forEach((el) => el.onclick = async () => {
      if (!confirm("Delete this time entry?")) return;
      await api("DELETE", `/api/timelog/${el.dataset.btDel}`); bookingSection(b);
    });
  }

  // ---------- settings: team ----------
  function settingsHTML(s, allWorkers) {
    const { esc } = S();
    return `
      <section class="set-section">
        <h3>Team, hours &amp; mileage</h3>
        <p class="muted">People are added here automatically when you approve their private Telegram chat. Add anyone else by name.
          Pay rates are only visible to you.</p>
        <div class="team">
          ${allWorkers.map((w) => `<div class="team-row ${w.active ? "" : "inactive"}" data-wid="${w.id}">
            <input data-f="name" value="${esc(w.name)}" aria-label="Name">
            <label class="inline">$/hr <input data-f="pay_rate" type="number" min="0" step="0.5" value="${w.pay_rate || ""}" placeholder="—"></label>
            <span class="meta">${w.tg_user_id ? "✈️ Telegram" : "no Telegram"}</span>
            <button class="btn small" data-wsave>Save</button>
            <button class="btn small ghost" data-wtoggle>${w.active ? "Archive" : "Restore"}</button>
          </div>`).join("") || `<p class="muted">No team members yet.</p>`}
        </div>
        <div class="row" style="align-items:end">
          <label class="grow">Add team member <input id="new-worker" placeholder="Name"></label>
          <button class="btn" id="add-worker">Add</button>
        </div>
        <div class="row" style="align-items:end">
          <label>Mileage rate ($ per mile) <input id="set-rate" type="number" min="0" step="0.005" value="${esc(s.mileage_rate)}" placeholder="e.g. 0.70"></label>
          <label>Send week/month totals at <input id="set-summary" type="time" value="${esc(s.summary_time)}"></label>
          <button class="btn" id="save-time-settings">Save</button>
        </div>
        <p class="muted small" style="margin:0">Each person gets their totals in Telegram on Sunday evening (end of week) and on the last day of the month.
          Chats marked <b>Manager</b> above also get everyone's totals.</p>
      </section>`;
  }
  function wireSettings(rerender) {
    const { api, toast } = S();
    $$(".team-row").forEach((row) => {
      const id = row.dataset.wid;
      row.querySelector("[data-wsave]").onclick = async () => {
        try {
          await api("PUT", `/api/workers/${id}`, { name: row.querySelector('[data-f="name"]').value, pay_rate: row.querySelector('[data-f="pay_rate"]').value || 0 });
          toast("Saved");
        } catch (err) { toast(err.message); }
      };
      row.querySelector("[data-wtoggle]").onclick = async () => {
        await api("PUT", `/api/workers/${id}`, { active: row.classList.contains("inactive") ? 1 : 0 }); rerender();
      };
    });
    $("#add-worker").onclick = async () => {
      const name = $("#new-worker").value.trim(); if (!name) return;
      try { await api("POST", "/api/workers", { name }); toast(`Added ${name}`); rerender(); } catch (err) { toast(err.message); }
    };
    $("#save-time-settings").onclick = async () => {
      try { await api("PUT", "/api/settings", { mileage_rate: $("#set-rate").value, summary_time: $("#set-summary").value }); toast("Saved"); }
      catch (err) { toast(err.message); }
    };
  }

  // ---------- wiring ----------
  function init() {
    $$("#time-dlg [data-mode]").forEach((b) => b.onclick = () => { view.mode = b.dataset.mode; view.anchor = new Date(); render(); });
    $("#time-prev").onclick = () => shift(-1);
    $("#time-next").onclick = () => shift(1);
    $("#time-worker").onchange = (e) => { view.worker = e.target.value; render(); };
    $("#time-form").addEventListener("submit", submit);
    $("#time-form").date.addEventListener("change", (e) => bookingOptions(e.target.value));
    $("#tf-cancel").onclick = resetForm;
    $("#time-summary").addEventListener("click", (e) => {
      const c = e.target.closest("[data-w]"); if (!c || !isOwner()) return;
      view.worker = String(view.worker) === c.dataset.w ? "" : c.dataset.w; render();
    });
    $("#time-rows").addEventListener("click", async (e) => {
      const tr = e.target.closest("tr[data-e]"); if (!tr) return;
      const id = Number(tr.dataset.e);
      const bl = e.target.closest("[data-b]");
      if (bl) { e.preventDefault(); $("#time-dlg").close(); return S().openBookingById(bl.dataset.b); }
      if (e.target.closest("[data-edit]")) return editEntry(id);
      if (e.target.closest("[data-del]") && confirm("Delete this entry?")) {
        await S().api("DELETE", `/api/timelog/${id}`); render();
      }
    });
  }
  const refresh = () => { if ($("#time-dlg").open) render(); };

  window.TimeUI = { init, open, refresh, bookingSection, settingsHTML, wireSettings };
})();
