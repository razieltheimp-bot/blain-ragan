/* Studio CRM — monthly calendar front end. No build step, no dependencies. */
(() => {
  "use strict";

  // ---------- helpers ----------
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const pad = (n) => String(n).padStart(2, "0");
  const iso = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const parseISO = (s) => { const [y, m, d] = s.split("-").map(Number); return new Date(y, m - 1, d); };
  const addDays = (d, n) => { const x = new Date(d); x.setDate(x.getDate() + n); return x; };
  const todayISO = () => iso(new Date());
  const money = (v) => new Intl.NumberFormat(undefined, { style: "currency", currency: "USD", maximumFractionDigits: 0 }).format(v || 0);
  const shortTime = (t) => {
    if (!t) return "";
    let [h, m] = t.split(":").map(Number);
    const ap = h >= 12 ? "p" : "a"; h = h % 12 || 12;
    return m ? `${h}:${pad(m)}${ap}` : `${h}${ap}`;
  };
  const longTime = (t) => {
    if (!t) return "Time TBD";
    let [h, m] = t.split(":").map(Number);
    const ap = h >= 12 ? "PM" : "AM"; h = h % 12 || 12;
    return `${h}:${pad(m)} ${ap}`;
  };
  const niceDate = (s, opts = { weekday: "short", month: "short", day: "numeric" }) =>
    parseISO(s).toLocaleDateString(undefined, opts);
  const ago = (ts) => {
    const s = (Date.now() - new Date(ts).getTime()) / 1000;
    if (s < 60) return "just now";
    if (s < 3600) return `${Math.floor(s / 60)}m ago`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
    return new Date(ts).toLocaleDateString(undefined, { month: "short", day: "numeric" });
  };
  const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
  const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);

  function toast(msg) {
    const el = document.createElement("div");
    el.className = "toast"; el.textContent = msg;
    $("#toasts").append(el);
    setTimeout(() => el.remove(), 3800);
  }

  async function api(method, url, body) {
    const res = await fetch(url, {
      method, credentials: "same-origin",
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 401 && !url.startsWith("/api/login") && !url.startsWith("/api/session")) {
      location.reload();
    }
    if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
    return data;
  }

  // ---------- state ----------
  const state = {
    user: null,
    meta: { statuses: [], shoot_types: [] },
    month: (() => { const d = new Date(); return new Date(d.getFullYear(), d.getMonth(), 1); })(),
    bookings: [],
    clients: [],
    hidden: new Set(JSON.parse(localStorage.getItem("hiddenStatuses") || '["cancelled"]')),
    selected: null,       // ISO date of the open day sheet
    editing: null,        // booking being edited (null = new)
    status: "booked",     // status picked in the editor
  };
  const isPhone = () => matchMedia("(max-width: 720px)").matches;

  // ---------- sign-in ----------
  async function boot() {
    const tg = window.Telegram && window.Telegram.WebApp;
    if (tg && tg.initData) { tg.ready(); tg.expand(); }
    const s = await api("GET", "/api/session");
    document.title = `${s.studio_name} · Calendar`;
    if (s.user) return start(s);
    const gate = $("#gate");
    gate.hidden = false;
    if (s.needs_setup) {
      $("#gate-title").textContent = "Set up your studio";
      $("#gate-sub").textContent = "Choose an owner password. You'll use it to sign in and to manage the Telegram bot.";
      $("#gate-name-row").hidden = false;
      $("#gate-btn").textContent = "Create studio";
      $("#gate-pw").autocomplete = "new-password";
    }
    $("#gate-form").onsubmit = async (e) => {
      e.preventDefault();
      $("#gate-err").hidden = true;
      $("#gate-btn").disabled = true;
      try {
        if (s.needs_setup) {
          await api("POST", "/api/setup", { password: $("#gate-pw").value, studio_name: $("#gate-name").value });
        } else {
          await api("POST", "/api/login", { password: $("#gate-pw").value });
        }
        location.reload();
      } catch (err) {
        $("#gate-err").textContent = err.message; $("#gate-err").hidden = false;
      } finally { $("#gate-btn").disabled = false; }
    };
    $("#gate-pw").focus();
  }

  async function start(session) {
    state.user = session.user;
    $("#app").hidden = false;
    $("#studio-name").textContent = session.studio_name;
    $("#who").innerHTML = `Signed in as <b>${esc(state.user.name)}</b>` +
      (state.user.role === "staff" ? "<br>via your Telegram link" : "<br>Owner");
    $("#settings-item").hidden = state.user.role !== "owner";
    $("#logout-item").hidden = state.user.role !== "owner";
    state.meta = await api("GET", "/api/meta");
    $("#type-select").innerHTML = state.meta.shoot_types.map((t) => `<option>${esc(t)}</option>`).join("");
    $("#weekdays").innerHTML = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"].map((d) => `<div>${d}</div>`).join("");
    wireUI();
    window.TimeUI.init();
    await Promise.all([loadMonth(), loadUpcoming(), loadActivity(), loadClients()]);
    if (isPhone()) selectDay(todayISO(), false);
    connectLive();
  }

  // ---------- data ----------
  function gridRange() {
    const first = state.month;
    const start = addDays(first, -first.getDay());
    return { start, end: addDays(start, 41) };
  }

  async function loadMonth() {
    const { start, end } = gridRange();
    state.bookings = await api("GET", `/api/bookings?start=${iso(start)}&end=${iso(end)}`);
    renderGrid(); renderStats(); renderLegend();
    if (state.selected) renderDaySheet();
  }
  async function loadUpcoming() {
    const s = todayISO(), e = iso(addDays(new Date(), 6));
    const rows = (await api("GET", `/api/bookings?start=${s}&end=${e}`)).filter((b) => b.status !== "cancelled");
    $("#upcoming").innerHTML = rows.length ? rows.map((b) => itemHTML(b, true)).join("")
      : `<li class="empty">Nothing booked in the next week.</li>`;
  }
  async function loadActivity() {
    const rows = await api("GET", "/api/activity");
    const icon = { telegram: "✈️", web: "🖥", system: "⚙️" };
    $("#activity").innerHTML = rows.length ? rows.slice(0, 15).map((a) => `
      <li><span class="src" title="${esc(a.source)}">${icon[a.source] || "•"}</span>
      <div>${esc(a.message)}${a.actor ? ` <span class="muted">— ${esc(a.actor)}</span>` : ""}
      <time datetime="${esc(a.created_at)}">${ago(a.created_at)}</time></div></li>`).join("")
      : `<li class="empty">Changes from the web and Telegram show up here.</li>`;
  }
  async function loadClients() {
    state.clients = await api("GET", "/api/clients");
    $("#client-list").innerHTML = state.clients.map((c) => `<option value="${esc(c.name)}">`).join("");
  }
  const refreshAll = debounce(() => { loadMonth(); loadUpcoming(); loadActivity(); loadClients(); }, 150);

  // ---------- calendar ----------
  function renderGrid() {
    const m = state.month;
    $("#month-title").textContent = m.toLocaleDateString(undefined, { month: "long", year: "numeric" });
    const { start } = gridRange();
    const byDay = {};
    for (const b of state.bookings) {
      if (state.hidden.has(b.status)) continue;
      (byDay[b.date] ||= []).push(b);
    }
    const today = todayISO();
    const cells = [];
    for (let i = 0; i < 42; i++) {
      const d = addDays(start, i), key = iso(d);
      const list = byDay[key] || [];
      const max = 4;
      const cls = ["day"];
      if (d.getMonth() !== m.getMonth()) cls.push("other");
      if (key === today) cls.push("today");
      if (key === state.selected) cls.push("sel");
      cells.push(`
        <div class="${cls.join(" ")}" data-date="${key}" role="button" tabindex="0"
             aria-label="${niceDate(key, { weekday: "long", month: "long", day: "numeric" })}, ${list.length} shoot${list.length === 1 ? "" : "s"}">
          <span class="num">${d.getDate()}</span>
          <button class="add" data-add="${key}" title="Add a shoot" aria-label="Add a shoot on ${key}">＋</button>
          ${list.slice(0, list.length > max ? max - 1 : max).map(chipHTML).join("")}
          ${list.length > max ? `<button class="more" data-more="${key}">+${list.length - max + 1} more</button>` : ""}
          <div class="dots">${list.slice(0, 6).map((b) => `<i class="s-${b.status}"></i>`).join("")}</div>
        </div>`);
    }
    $("#grid").innerHTML = cells.join("");
  }

  function chipHTML(b) {
    const who = b.client_name || b.title || "Untitled";
    const flags = (b.deposit > 0 && !b.deposit_paid ? `<span class="flag" title="Deposit unpaid">$</span>` : "") +
      (b.requests ? `<span class="flag" title="Has client requests">✦</span>` : "");
    return `<button class="chip s-${b.status} ${b.status}" draggable="true" data-id="${b.id}"
      title="${esc(`${longTime(b.start_time)} · ${who} · ${b.shoot_type} · ${cap(b.status)}`)}">
      <span class="t">${shortTime(b.start_time)}</span>${esc(who)}${flags}</button>`;
  }

  function itemHTML(b, withDate) {
    const who = b.client_name || b.title || "Untitled";
    const when = withDate ? `${niceDate(b.date, { weekday: "short", day: "numeric" })}<br>${shortTime(b.start_time) || "TBD"}`
      : (longTime(b.start_time));
    const bits = [b.shoot_type, b.location, b.price ? money(b.price) : ""].filter(Boolean).join(" · ");
    return `<li><button class="item s-${b.status}" data-id="${b.id}">
      <span class="when">${when}</span>
      <span class="who"><span>${esc(who)}</span></span>
      <span class="what">${esc(bits)} · ${cap(b.status)}${b.deposit > 0 && !b.deposit_paid ? " · deposit due" : ""}</span>
      ${!withDate && b.requests ? `<span class="wants">✦ ${esc(b.requests)}</span>` : ""}
    </button></li>`;
  }

  function renderStats() {
    const ym = iso(state.month).slice(0, 7);
    const rows = state.bookings.filter((b) => b.date.startsWith(ym) && b.status !== "cancelled");
    const value = rows.reduce((s, b) => s + (b.price || 0), 0);
    const due = rows.filter((b) => b.deposit > 0 && !b.deposit_paid);
    const inPost = rows.filter((b) => b.status === "shot" || b.status === "editing").length;
    $("#stats").innerHTML = `
      <div class="stat"><b>${rows.length}</b><span>shoots</span></div>
      <div class="stat"><b>${money(value)}</b><span>booked value</span></div>
      <div class="stat"><b>${due.length}</b><span>deposits due${due.length ? ` (${money(due.reduce((s, b) => s + b.deposit, 0))})` : ""}</span></div>
      <div class="stat"><b>${inPost}</b><span>to edit / deliver</span></div>`;
  }

  function renderLegend() {
    const ym = iso(state.month).slice(0, 7);
    const counts = {};
    for (const b of state.bookings) if (b.date.startsWith(ym)) counts[b.status] = (counts[b.status] || 0) + 1;
    $("#legend").innerHTML = state.meta.statuses.map((s) =>
      `<button class="s-${s} ${state.hidden.has(s) ? "off" : ""}" data-status="${s}" aria-pressed="${!state.hidden.has(s)}">
        ${cap(s)} <span class="n">${counts[s] || 0}</span></button>`).join("");
  }

  function selectDay(key, scroll = true) {
    state.selected = key;
    $$(".day.sel").forEach((el) => el.classList.remove("sel"));
    const cell = $(`.day[data-date="${key}"]`);
    if (cell) cell.classList.add("sel");
    renderDaySheet();
    if (scroll) $("#day-sheet").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function renderDaySheet() {
    const key = state.selected, sheet = $("#day-sheet");
    if (!key) { sheet.hidden = true; return; }
    const list = state.bookings.filter((b) => b.date === key && !state.hidden.has(b.status));
    sheet.hidden = false;
    sheet.innerHTML = `
      <h3>${niceDate(key, { weekday: "long", month: "long", day: "numeric" })}
        <button class="btn small" data-add="${key}">＋ Add shoot</button>
        <button class="icon-btn" data-close-sheet aria-label="Close">✕</button></h3>
      <ul class="list">${list.length ? list.map((b) => itemHTML(b, false)).join("") : `<li class="empty">No shoots this day.</li>`}</ul>`;
  }

  // ---------- booking editor ----------
  function setStatus(s) {
    state.status = s;
    $$("#status-pick button").forEach((b) => b.setAttribute("aria-checked", String(b.dataset.s === s)));
  }

  function openBooking(b, preset = {}) {
    state.editing = b || null;
    const f = $("#booking-form");
    f.reset();
    $("#booking-err").hidden = true;
    $("#status-pick").innerHTML = state.meta.statuses.map((s) =>
      `<button type="button" role="radio" class="s-${s}" data-s="${s}">${cap(s)}</button>`).join("");
    const v = b || { date: preset.date || todayISO(), start_time: "", duration_min: 60, shoot_type: "Portrait",
      status: "booked", client_name: preset.client_name || "", price: "", deposit: "", deposit_paid: 0 };
    $("#booking-title").textContent = b ? `${b.client_name || "Shoot"} · #${b.id}` : "New shoot";
    f.client_name.value = v.client_name || "";
    f.shoot_type.value = state.meta.shoot_types.includes(v.shoot_type) ? v.shoot_type : "Other";
    f.date.value = v.date;
    f.start_time.value = v.start_time || "";
    f.duration_min.value = String(v.duration_min || 60);
    if (!f.duration_min.value) f.duration_min.value = "60";
    f.location.value = v.location || "";
    f.title.value = v.title || "";
    f.price.value = v.price || "";
    f.deposit.value = v.deposit || "";
    f.deposit_paid.checked = !!v.deposit_paid;
    f.requests.value = v.requests || "";
    f.notes.value = v.notes || "";
    setStatus(v.status);
    $("#delete-btn").hidden = !b;
    updateNewClientRow();
    window.TimeUI.bookingSection(b);
    $("#booking-dlg").showModal();
    if (!b) f.client_name.focus();
  }

  function updateNewClientRow() {
    const name = $("#booking-form").client_name.value.trim().toLowerCase();
    const known = state.clients.some((c) => c.name.toLowerCase() === name);
    $("#new-client-row").hidden = !name || known;
  }

  async function saveBooking(e) {
    e.preventDefault();
    const f = $("#booking-form");
    const data = {
      client_name: f.client_name.value.trim(), shoot_type: f.shoot_type.value, date: f.date.value,
      start_time: f.start_time.value, duration_min: Number(f.duration_min.value), location: f.location.value,
      title: f.title.value, price: Number(f.price.value || 0), deposit: Number(f.deposit.value || 0),
      deposit_paid: f.deposit_paid.checked, requests: f.requests.value, notes: f.notes.value, status: state.status,
    };
    $("#save-btn").disabled = true;
    try {
      const known = state.clients.find((c) => c.name.toLowerCase() === data.client_name.toLowerCase());
      if (!known && data.client_name && (f.client_phone.value || f.client_email.value)) {
        const c = await api("POST", "/api/clients", { name: data.client_name, phone: f.client_phone.value, email: f.client_email.value });
        data.client_id = c.id;
      }
      if (state.editing) {
        await api("PUT", `/api/bookings/${state.editing.id}`, data);
        toast("Saved");
      } else {
        await api("POST", "/api/bookings", data);
        toast("Shoot added");
      }
      $("#booking-dlg").close();
      const d = parseISO(data.date);
      if (d.getMonth() !== state.month.getMonth() || d.getFullYear() !== state.month.getFullYear()) {
        state.month = new Date(d.getFullYear(), d.getMonth(), 1);
      }
      refreshAll();
    } catch (err) {
      $("#booking-err").textContent = err.message; $("#booking-err").hidden = false;
    } finally { $("#save-btn").disabled = false; }
  }

  async function deleteBooking() {
    const b = state.editing;
    if (!b || !confirm(`Delete the ${b.shoot_type} shoot for ${b.client_name || "this client"}? This can't be undone.\n\nTip: set the status to Cancelled instead to keep a record.`)) return;
    await api("DELETE", `/api/bookings/${b.id}`);
    $("#booking-dlg").close();
    toast("Deleted");
    refreshAll();
  }

  async function openBookingById(id) {
    try { openBooking(await api("GET", `/api/bookings/${id}`)); }
    catch (err) { toast(err.message); }
  }

  // ---------- clients ----------
  async function openClients(selectId) {
    await loadClients();
    renderClientList();
    $("#client-detail").innerHTML = `<p class="muted">Pick a client to see their details and shoot history.</p>`;
    $("#clients-dlg").showModal();
    if (selectId) showClient(selectId);
  }
  function renderClientList() {
    const q = $("#client-filter").value.trim().toLowerCase();
    const rows = state.clients.filter((c) => !q || [c.name, c.phone, c.email].join(" ").toLowerCase().includes(q));
    $("#client-items").innerHTML = rows.length ? rows.map((c) => `<li><button data-cid="${c.id}">
      ${esc(c.name)}<small>${c.booking_count} shoot${c.booking_count === 1 ? "" : "s"}${c.last_date ? ` · last ${niceDate(c.last_date, { month: "short", day: "numeric", year: "numeric" })}` : ""}</small>
      </button></li>`).join("") : `<li class="empty">${state.clients.length ? "No matches." : "Clients are added automatically when you book a shoot."}</li>`;
  }
  async function showClient(id) {
    const c = state.clients.find((x) => x.id === id);
    if (!c) return;
    $$("#client-items button").forEach((b) => b.classList.toggle("sel", Number(b.dataset.cid) === id));
    const hist = await api("GET", `/api/clients/${id}/bookings`);
    const box = $("#client-detail");
    box.innerHTML = `
      <h3>${esc(c.name)}</h3>
      <form id="client-form" class="grid-form" style="display:grid;gap:10px">
        <div class="row">
          <label class="grow">Name <input name="name" value="${esc(c.name)}" required></label>
          <label class="grow">Phone <input name="phone" type="tel" value="${esc(c.phone)}"></label>
        </div>
        <div class="row">
          <label class="grow">Email <input name="email" type="email" value="${esc(c.email)}"></label>
          <label class="grow">Telegram / Instagram <input name="telegram" value="${esc(c.telegram)}" placeholder="@handle"></label>
        </div>
        <label>Client notes (preferences, family names, past requests)
          <textarea name="notes" rows="3">${esc(c.notes)}</textarea></label>
        <div class="row" style="align-items:center">
          <button class="btn primary small" type="submit">Save client</button>
          <button class="btn small" type="button" id="client-book">＋ New shoot for ${esc(c.name.split(" ")[0])}</button>
          <span class="spacer"></span>
          <button class="btn danger ghost small" type="button" id="client-del">Remove client</button>
        </div>
      </form>
      <h4 style="margin:6px 0 0">Shoot history</h4>
      <ul class="list">${hist.length ? hist.map((b) => itemHTML(b, true)).join("") : `<li class="empty">No shoots yet.</li>`}</ul>`;
    $("#client-form").onsubmit = async (e) => {
      e.preventDefault();
      const f = e.target;
      try {
        await api("PUT", `/api/clients/${id}`, { name: f.name.value, phone: f.phone.value, email: f.email.value, telegram: f.telegram.value, notes: f.notes.value });
        toast("Client saved"); await loadClients(); renderClientList(); refreshAll();
      } catch (err) { toast(err.message); }
    };
    $("#client-book").onclick = () => { $("#clients-dlg").close(); openBooking(null, { client_name: c.name }); };
    $("#client-del").onclick = async () => {
      if (!confirm(`Remove ${c.name}? Their shoots stay on the calendar without a client attached.`)) return;
      await api("DELETE", `/api/clients/${id}`);
      await loadClients(); renderClientList();
      box.innerHTML = `<p class="muted">Client removed.</p>`; refreshAll();
    };
    box.querySelectorAll(".item").forEach((el) => el.addEventListener("click", () => {
      $("#clients-dlg").close(); openBookingById(el.dataset.id);
    }));
  }

  // ---------- settings (owner) ----------
  async function openSettings() {
    await renderSettings();
    $("#settings-dlg").showModal();
  }
  async function renderSettings() {
    const [s, allWorkers] = await Promise.all([api("GET", "/api/settings"), api("GET", "/api/workers?all=1")]);
    const bot = s.bot;
    const status = !s.has_token ? `<span class="pill">Not set up</span>`
      : bot.connected ? `<span class="pill ok">Connected as @${esc(bot.username)}</span>`
      : `<span class="pill bad">Not connected</span>`;
    const https = s.public_url.startsWith("https://");
    const pending = s.chats.filter((c) => !c.approved), approved = s.chats.filter((c) => c.approved);
    const chatRow = (c) => `
      <div class="chat-row" data-chat="${esc(c.chat_id)}">
        <div><b>${esc(c.name || "Unnamed chat")}</b>
          <div class="meta">Chat ID ${esc(c.chat_id)}${c.chat_id.startsWith("-") ? " · group" : ""}</div>
          ${c.approved && c.link ? `<div class="linkbox" style="margin-top:6px"><input readonly value="${esc(c.link)}" aria-label="Calendar link"><button class="btn small" data-copy="${esc(c.link)}">Copy</button></div>` : ""}
        </div>
        <div class="acts">
          ${c.approved ? `
            <label class="toggle"><input type="checkbox" data-notify ${c.notify ? "checked" : ""}> Updates</label>
            <label class="toggle" title="Gets everyone's weekly and monthly hours and miles"><input type="checkbox" data-manager ${c.manager ? "checked" : ""}> Manager</label>
            <button class="btn small" data-sendlink ${s.public_url ? "" : "disabled title='Add the public address first'"}>Send link</button>
            <button class="btn small" data-resetlink title="Makes a new link; the old one stops working">Reset link</button>
            <button class="btn small danger ghost" data-revoke>Remove access</button>`
          : `<button class="btn small primary" data-approve>Approve</button>
             <button class="btn small ghost" data-forget>Ignore</button>`}
        </div>
      </div>`;
    $("#settings-body").innerHTML = `
      <section class="set-section">
        <h3>Telegram bot ${status}</h3>
        ${bot.error ? `<p class="error">${esc(bot.error)}</p>` : ""}
        ${!s.has_token ? `<ol class="steps">
          <li>In Telegram, message <b>@BotFather</b> and send <code>/newbot</code>.</li>
          <li>Pick a name and username; BotFather replies with a token.</li>
          <li>Paste the token below and save.</li></ol>` : ""}
        <div class="linkbox">
          <input id="set-token" type="password" placeholder="${s.has_token ? "Token saved — paste a new one to replace it" : "123456789:AA…"}" autocomplete="off">
          <button class="btn" id="save-token">Save token</button>
          ${s.has_token ? `<button class="btn ghost" id="clear-token">Disconnect</button>` : ""}
        </div>
      </section>

      <section class="set-section">
        <h3>Calendar link ${s.public_url ? (https ? `<span class="pill ok">Ready</span>` : `<span class="pill bad">Needs https</span>`) : `<span class="pill">Not set</span>`}</h3>
        <p class="muted">Each approved Telegram chat gets its own permanent link (and a <b>Calendar</b> button next to the
          message box) that opens this calendar without a password. For that, the app must be reachable on the internet at
          an <b>https://</b> address. See the README for free ways to do that.</p>
        <div class="linkbox">
          <input id="set-url" value="${esc(s.public_url)}" placeholder="https://studio.example.com">
          <button class="btn" id="save-url">Save</button>
        </div>
      </section>

      <section class="set-section">
        <h3>Who's connected</h3>
        ${pending.length ? `<p><b>Waiting for approval</b> <span class="muted">— people who messaged the bot</span></p>${pending.map(chatRow).join("")}` : ""}
        ${approved.length ? approved.map(chatRow).join("")
          : `<p class="muted">No one yet. Once the bot is connected, have each team member open it in Telegram and press
             <b>Start</b>${bot.username ? ` (<a href="https://t.me/${esc(bot.username)}" target="_blank" rel="noopener">t.me/${esc(bot.username)}</a>)` : ""}.
             They'll appear here to approve. You can also add the bot to a group chat.</p>`}
        <div class="row" style="align-items:end">
          <label>Daily agenda at <input id="set-digest" type="time" value="${esc(s.digest_time)}"></label>
          <button class="btn" id="save-digest">Save</button>
          <span class="spacer"></span>
          <button class="btn" id="test-msg" ${bot.connected ? "" : "disabled"}>Send test message</button>
        </div>
      </section>

      ${window.TimeUI.settingsHTML(s, allWorkers)}

      <section class="set-section">
        <h3>Studio</h3>
        <div class="row">
          <label class="grow">Studio name <input id="set-studio" value="${esc(s.studio_name)}"></label>
          <label class="grow">Your name (shown on changes you make) <input id="set-owner" value="${esc(s.owner_name)}"></label>
        </div>
        <div class="row" style="align-items:end">
          <label class="grow">New owner password <input id="set-pw" type="password" minlength="8" autocomplete="new-password" placeholder="Leave blank to keep"></label>
          <button class="btn" id="save-studio">Save</button>
        </div>
      </section>`;

    window.TimeUI.wireSettings(renderSettings);
    const put = async (body, msg) => {
      try { await api("PUT", "/api/settings", body); toast(msg); setTimeout(renderSettings, 400); }
      catch (err) { toast(err.message); }
    };
    $("#save-token").onclick = () => { const t = $("#set-token").value.trim(); if (t) put({ telegram_token: t }, "Token saved, connecting…"); };
    const clr = $("#clear-token");
    if (clr) clr.onclick = () => confirm("Disconnect the bot? Telegram updates will stop until you add a token again.") && put({ telegram_token: "" }, "Bot disconnected");
    $("#save-url").onclick = () => put({ public_url: $("#set-url").value.trim() }, "Public address saved");
    $("#save-digest").onclick = () => put({ digest_time: $("#set-digest").value }, "Daily agenda time saved");
    $("#save-studio").onclick = async () => {
      const body = { studio_name: $("#set-studio").value, owner_name: $("#set-owner").value };
      if ($("#set-pw").value) body.new_password = $("#set-pw").value;
      await put(body, "Saved");
      $("#studio-name").textContent = body.studio_name || "Studio";
    };
    $("#test-msg").onclick = async () => {
      try { const r = await api("POST", "/api/telegram/test"); toast(`Test sent to ${r.sent_to} chat${r.sent_to === 1 ? "" : "s"}`); }
      catch (err) { toast(err.message); }
    };
    $$("#settings-body [data-copy]").forEach((b) => b.onclick = async () => {
      try { await navigator.clipboard.writeText(b.dataset.copy); toast("Link copied"); }
      catch { b.previousElementSibling.select(); }
    });
    $$("#settings-body .chat-row").forEach((row) => {
      const id = row.dataset.chat, base = `/api/telegram/chats/${encodeURIComponent(id)}`;
      const act = async (fn, msg) => { try { await fn(); if (msg) toast(msg); renderSettings(); } catch (err) { toast(err.message); } };
      const on = (sel, fn) => { const el = row.querySelector(sel); if (el) el.addEventListener(el.type === "checkbox" ? "change" : "click", fn); };
      on("[data-approve]", () => act(() => api("PUT", base, { approved: 1 }), "Approved; the bot sent them their calendar link"));
      on("[data-forget]", () => act(() => api("DELETE", base), "Ignored"));
      on("[data-revoke]", () => confirm("Remove this chat's access? Their calendar link stops working.") &&
        act(() => api("PUT", base, { approved: 0 }), "Access removed"));
      on("[data-notify]", (e) => act(() => api("PUT", base, { notify: e.target.checked ? 1 : 0 })));
      on("[data-manager]", (e) => act(() => api("PUT", base, { manager: e.target.checked ? 1 : 0 })));
      on("[data-sendlink]", () => act(() => api("POST", `${base}/send-link`), "Link sent in Telegram"));
      on("[data-resetlink]", () => confirm("Make a new link for this chat? The old link will stop working right away.") &&
        act(() => api("POST", `${base}/reset-link`), "New link sent"));
    });
  }

  // ---------- search ----------
  const runSearch = debounce(async () => {
    const q = $("#search").value.trim(), box = $("#search-results");
    if (q.length < 2) { box.hidden = true; return; }
    const rows = await api("GET", `/api/search?q=${encodeURIComponent(q)}`);
    box.innerHTML = rows.length ? rows.map((b) => `<button data-id="${b.id}" data-date="${b.date}">
      <b>${esc(b.client_name || b.title || "Untitled")}</b> · ${esc(b.shoot_type)}<br>
      <span class="muted small">${niceDate(b.date, { weekday: "short", month: "short", day: "numeric", year: "numeric" })} · ${cap(b.status)}</span></button>`).join("")
      : `<div class="empty">No matches.</div>`;
    box.hidden = false;
  }, 200);

  // ---------- live updates ----------
  function connectLive() {
    const es = new EventSource("/api/events");
    es.onopen = () => $("#live").classList.add("on");
    es.onerror = () => $("#live").classList.remove("on");
    es.onmessage = (e) => {
      const msg = JSON.parse(e.data);
      if (msg.type === "changed") {
        refreshAll();
        window.TimeUI.refresh();
        const a = msg.activity;
        if (a && a.actor !== state.user.name) {
          toast(`${a.source === "telegram" ? "✈️ " : ""}${a.message}${a.actor ? ` — ${a.actor}` : ""}`);
        }
      }
      if ((msg.type === "chats" || msg.type === "bot") && $("#settings-dlg").open) renderSettings();
    };
  }

  // ---------- wiring ----------
  function wireUI() {
    const go = (n) => { state.month = new Date(state.month.getFullYear(), state.month.getMonth() + n, 1); state.selected = null; $("#day-sheet").hidden = true; loadMonth(); };
    $("#prev").onclick = () => go(-1);
    $("#next").onclick = () => go(1);
    $("#today-btn").onclick = () => { const d = new Date(); state.month = new Date(d.getFullYear(), d.getMonth(), 1); loadMonth().then(() => selectDay(todayISO())); };
    $("#new-btn").onclick = () => openBooking(null, { date: state.selected || todayISO() });
    document.addEventListener("keydown", (e) => {
      if (document.querySelector("dialog[open]") || /INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) return;
      if (e.key === "ArrowLeft") go(-1);
      if (e.key === "ArrowRight") go(1);
      if (e.key === "n") { e.preventDefault(); $("#new-btn").click(); }
    });

    // calendar clicks
    $("#grid").addEventListener("click", (e) => {
      const add = e.target.closest("[data-add]");
      if (add) return openBooking(null, { date: add.dataset.add });
      const chip = e.target.closest(".chip");
      if (chip) return openBookingById(chip.dataset.id);
      const day = e.target.closest(".day");
      if (day) selectDay(day.dataset.date);
    });
    $("#grid").addEventListener("dblclick", (e) => {
      const day = e.target.closest(".day");
      if (day && !e.target.closest(".chip")) openBooking(null, { date: day.dataset.date });
    });
    $("#grid").addEventListener("keydown", (e) => {
      const day = e.target.closest(".day");
      if (day && (e.key === "Enter" || e.key === " ") && e.target === day) { e.preventDefault(); selectDay(day.dataset.date); }
    });

    // drag a shoot to another day to reschedule
    let dragId = null;
    $("#grid").addEventListener("dragstart", (e) => {
      const chip = e.target.closest(".chip"); if (!chip) return;
      dragId = chip.dataset.id; e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", dragId);
    });
    $("#grid").addEventListener("dragover", (e) => {
      const day = e.target.closest(".day"); if (!day || !dragId) return;
      e.preventDefault();
      $$(".day.drop").forEach((d) => d !== day && d.classList.remove("drop"));
      day.classList.add("drop");
    });
    $("#grid").addEventListener("dragleave", (e) => { const d = e.target.closest(".day"); if (d && !d.contains(e.relatedTarget)) d.classList.remove("drop"); });
    $("#grid").addEventListener("drop", async (e) => {
      e.preventDefault();
      const day = e.target.closest(".day"); $$(".day.drop").forEach((d) => d.classList.remove("drop"));
      if (!day || !dragId) return;
      const b = state.bookings.find((x) => String(x.id) === dragId); const id = dragId; dragId = null;
      if (!b || b.date === day.dataset.date) return;
      b.date = day.dataset.date; renderGrid(); // optimistic
      try { await api("PUT", `/api/bookings/${id}`, { date: day.dataset.date }); toast(`Moved to ${niceDate(day.dataset.date)}`); }
      catch (err) { toast(err.message); }
      refreshAll();
    });
    $("#grid").addEventListener("dragend", () => { dragId = null; $$(".day.drop").forEach((d) => d.classList.remove("drop")); });

    // lists that open bookings
    for (const sel of ["#upcoming", "#day-sheet"]) {
      $(sel).addEventListener("click", (e) => {
        const it = e.target.closest(".item"); if (it) return openBookingById(it.dataset.id);
        const add = e.target.closest("[data-add]"); if (add) return openBooking(null, { date: add.dataset.add });
        if (e.target.closest("[data-close-sheet]")) { state.selected = null; $$(".day.sel").forEach((el) => el.classList.remove("sel")); $("#day-sheet").hidden = true; }
      });
    }
    $("#day-sheet").addEventListener("click", (e) => { const more = e.target.closest("[data-more]"); if (more) selectDay(more.dataset.more); });
    $("#grid").addEventListener("click", (e) => { const more = e.target.closest("[data-more]"); if (more) { e.stopPropagation(); selectDay(more.dataset.more); } }, true);

    // legend filters
    $("#legend").addEventListener("click", (e) => {
      const b = e.target.closest("[data-status]"); if (!b) return;
      const s = b.dataset.status;
      state.hidden.has(s) ? state.hidden.delete(s) : state.hidden.add(s);
      localStorage.setItem("hiddenStatuses", JSON.stringify([...state.hidden]));
      renderGrid(); renderLegend(); renderDaySheet();
    });

    // editor
    $("#booking-form").addEventListener("submit", saveBooking);
    $("#status-pick").addEventListener("click", (e) => { const b = e.target.closest("[data-s]"); if (b) setStatus(b.dataset.s); });
    $("#booking-form").client_name.addEventListener("input", updateNewClientRow);
    $("#delete-btn").onclick = deleteBooking;
    $$("[data-close]").forEach((b) => b.addEventListener("click", () => b.closest("dialog").close()));
    $$("dialog").forEach((d) => d.addEventListener("click", (e) => { if (e.target === d) d.close(); }));

    // search
    $("#search").addEventListener("input", runSearch);
    $("#search-results").addEventListener("click", (e) => {
      const b = e.target.closest("[data-id]"); if (!b) return;
      $("#search-results").hidden = true; $("#search").value = "";
      const d = parseISO(b.dataset.date);
      state.month = new Date(d.getFullYear(), d.getMonth(), 1);
      loadMonth().then(() => { selectDay(b.dataset.date, false); openBookingById(b.dataset.id); });
    });
    document.addEventListener("click", (e) => {
      if (!e.target.closest(".search")) $("#search-results").hidden = true;
      if (!e.target.closest("#menu, #menu-btn")) $("#menu").hidden = true;
    });

    // menu
    $("#menu-btn").onclick = () => { $("#menu").hidden = !$("#menu").hidden; };
    $("#menu").addEventListener("click", async (e) => {
      const act = e.target.closest("[data-act]")?.dataset.act; if (!act) return;
      $("#menu").hidden = true;
      if (act === "clients") openClients();
      if (act === "time") window.TimeUI.open();
      if (act === "settings") openSettings();
      if (act === "logout") { await api("POST", "/api/logout"); location.reload(); }
    });

    // clients
    $("#client-filter").addEventListener("input", renderClientList);
    $("#client-items").addEventListener("click", (e) => { const b = e.target.closest("[data-cid]"); if (b) showClient(Number(b.dataset.cid)); });

    setInterval(loadActivity, 60_000); // keep the "5m ago" labels fresh
  }

  window.Studio = { api, esc, toast, money, niceDate, iso, parseISO, addDays, todayISO, state,
    openBookingById: (id) => openBookingById(id) };

  boot().catch((err) => {
    document.body.innerHTML = `<p style="padding:24px">Couldn't reach the studio server: ${esc(err.message)}</p>`;
  });
})();
