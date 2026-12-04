// SBM phone dashboard. Plain JS, no build step. Polls /api/summary.
"use strict";

const REFRESH_MS = 15000;
const state = { tab: "overview", data: null, fetchedAt: 0, error: null, propFilter: "", propKind: "all",
                seenNews: Number(safeGet("seenNews") || 0) };

// ---------- helpers ----------
function safeGet(k) { try { return localStorage.getItem(k); } catch { return null; } }
function safeSet(k, v) { try { localStorage.setItem(k, v); } catch {} }
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const cents = (p) => (p == null ? "–" : `${Math.round(p * 100)}¢`);
const pct = (p) => (p == null ? "–" : `${(p * 100).toFixed(0)}%`);
const signed = (x) => (x == null ? "–" : `${x > 0 ? "+" : ""}${(x * 100).toFixed(1)}¢`);
const edgeCls = (x) => (x == null ? "" : x > 0.02 ? "pos" : x < 0 ? "neg" : "");
function bytes(n) {
  if (n == null) return "–";
  const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(n < 10 && i > 0 ? 1 : 0)} ${u[i]}`;
}
function ago(ms) {
  if (!ms) return "never";
  const s = Math.max(0, (Date.now() - ms) / 1000);
  if (s < 60) return `${Math.round(s)}s ago`;
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  if (s < 86400) return `${Math.round(s / 3600)}h ago`;
  return `${Math.round(s / 86400)}d ago`;
}
function dur(s) {
  if (s == null) return "–";
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
}
function when(ms) {
  if (!ms) return "";
  const d = new Date(ms), today = new Date();
  const sameDay = d.toDateString() === today.toDateString();
  const t = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return sameDay ? `Today ${t}` : `${d.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" })} ${t}`;
}
function isLive(g) {
  // Kalshi's occurrence time is close to the expected game end, not tip-off,
  // so "live" is the ~3h before it.
  const now = Date.now();
  return g.when_ms && now >= g.when_ms - 3 * 3600e3 && now <= g.when_ms + 30 * 60e3;
}
const logo = (t, size = 22) => t ? `<img class="logo" src="${esc(t.logo)}" alt="" width="${size}" height="${size}" loading="lazy">` : "";
const numFmt = (n) => (n == null ? "–" : Number(n).toLocaleString());

// ---------- data ----------
async function load() {
  try {
    const r = await fetch("/api/summary", { cache: "no-store" });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    state.data = await r.json();
    state.fetchedAt = Date.now();
    state.error = null;
  } catch (e) {
    state.error = String(e.message || e);
  }
  render();
}

// ---------- views ----------
function viewOverview(d) {
  const h = d.health, lg = h.logger, st = h.storage;
  const alerts = h.alerts.length
    ? h.alerts.map((a) => `<div class="alert ${a.level}">${esc(a.text)}</div>`).join("")
    : `<div class="alert ok">All systems normal.</div>`;
  const diskCls = st.disk_used_pct >= 90 ? "bad" : st.disk_used_pct >= 75 ? "warn" : "";
  const g = st.growth;
  const hb = lg.heartbeat_age_s;
  const hbCls = hb == null ? "bad" : hb > 90 ? "bad" : hb > 30 ? "warn" : "good";
  const live = d.games.filter(isLive).length;
  const nPreds = d.games.filter((x) => x.prediction).length;
  const nProps = d.props.reduce((a, x) => a + x.markets.length, 0);
  const sources = (h.news_sources || []).map((s) => `
    <div class="row small"><span>${esc(s.source)}</span>
      <span class="${s.last_error ? "neg" : "muted"}">${s.last_error ? "error" : "ok"} · ${ago(s.last_ok_ms)}</span></div>`).join("");

  return `
    ${alerts}
    <h2>Logger</h2>
    <div class="card">
      <div class="row"><span>Status</span><span class="pill ${hbCls}">${lg.service ? esc(lg.service) + " · " : ""}heartbeat ${hb == null ? "none" : hb + "s"}</span></div>
      <div class="row"><span class="muted">Mode</span><span>${esc(lg.mode || "–")}</span></div>
      <div class="row"><span class="muted">Uptime</span><span>${dur(lg.uptime_s)}</span></div>
      <div class="row"><span class="muted">Markets tracked</span><span class="num">${numFmt(lg.tracked_markets)}</span></div>
      <div class="row"><span class="muted">Last market event</span><span>${ago(lg.last_event_ms)}</span></div>
      ${lg.ws_reconnects != null ? `<div class="row"><span class="muted">Reconnects / seq gaps</span><span class="num">${lg.ws_reconnects} / ${lg.ws_seq_gaps ?? 0}</span></div>` : ""}
      ${lg.counters && lg.counters.errors ? `<div class="row"><span class="muted">Errors</span><span class="neg num">${numFmt(lg.counters.errors)}</span></div>` : ""}
    </div>

    <h2>Storage</h2>
    <div class="card">
      <div class="row"><span>Disk</span><span class="num">${bytes(st.disk_used_bytes)} of ${bytes(st.disk_total_bytes)}</span></div>
      <div class="bar"><i class="${diskCls}" style="width:${Math.min(100, st.disk_used_pct)}%"></i></div>
      <div class="row small"><span class="muted">Database ${bytes(st.db_bytes)}${st.wal_bytes ? ` + WAL ${bytes(st.wal_bytes)}` : ""}</span>
        <span class="muted">${st.disk_used_pct}% used</span></div>
      <div class="row" style="margin-top:10px"><span class="muted">Growth</span>
        <span class="num">${g ? `${bytes(g.bytes_per_hour)}/h · ${numFmt(Math.round(g.rows_per_minute))} rows/min` : "measuring…"}</span></div>
      <div class="row"><span class="muted">Disk full in</span>
        <span class="num">${st.days_until_full == null ? "–" : st.days_until_full > 365 ? "> 1 year" : st.days_until_full + " days"}</span></div>
    </div>
    <div class="grid2">
      ${Object.entries(h.rows).map(([k, v]) => `<div class="stat"><div class="v num">${compact(v)}</div><div class="l">${esc(k.replace(/_/g, " "))}</div></div>`).join("")}
    </div>

    <h2>Today</h2>
    <div class="grid2">
      <div class="stat"><div class="v">${d.games.length}</div><div class="l">games in window${live ? ` · ${live} live` : ""}</div></div>
      <div class="stat"><div class="v">${nPreds}</div><div class="l">game predictions</div></div>
      <div class="stat"><div class="v">${nProps}</div><div class="l">prop markets</div></div>
      <div class="stat"><div class="v">${d.news.length}</div><div class="l">news events</div></div>
    </div>
    ${sources ? `<h2>News sources</h2><div class="card">${sources}</div>` : ""}
  `;
}
function compact(n) {
  if (n == null) return "–";
  if (n >= 1e9) return (n / 1e9).toFixed(1) + "B";
  if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
  return String(n);
}

function quoteCells(q) {
  return `<td>${cents(q.bid)}</td><td>${cents(q.ask)}</td>`;
}

function viewGames(d) {
  if (!d.games.length) return `<div class="empty">No NBA games in the next 48 hours.</div>`;
  return d.games.map((g) => {
    const p = g.prediction;
    const homeT = p && p.kalshi_home_ticker, awayT = p && p.kalshi_away_ticker;
    const rows = g.game.map((m) => {
      let model = "–", edge = null;
      if (p && m.ticker === homeT) { model = pct(p.p_home); edge = p.home_edge_at_ask; }
      if (p && m.ticker === awayT) { model = pct(1 - p.p_home); edge = p.away_edge_at_ask; }
      return `<tr><td><span class="who">${logo(m.team)}${esc(m.team ? m.team.name : (m.yes_sub_title || m.ticker))}</span></td>${quoteCells(m.quote)}<td>${model}</td><td class="${edgeCls(edge)}">${signed(edge)}</td></tr>`;
    }).join("");
    const sl = g.spread_line, tl = g.total_line;
    const lines = [
      sl ? `<span class="pill">${esc(sl.yes_sub_title || "Spread")} · ${cents(sl.quote.mid)}</span>` : "",
      tl ? `<span class="pill">${esc(tl.yes_sub_title || ("Total " + tl.strike))} · ${cents(tl.quote.mid)}</span>` : "",
      p && p.pred_margin != null ? `<span class="pill">Model margin ${p.pred_margin > 0 ? "+" : ""}${Number(p.pred_margin).toFixed(1)} home</span>` : "",
      p && p.pred_total != null ? `<span class="pill">Model total ${Number(p.pred_total).toFixed(1)}</span>` : "",
    ].join("");
    const ladder = (items, label) => items.length ? `
      <div class="small muted" style="margin-top:10px">${label}</div>
      <table><tr><th></th><th>Bid</th><th>Ask</th><th>Last</th></tr>
      ${items.map((m) => `<tr><td>${esc(m.yes_sub_title || m.ticker)}</td>${quoteCells(m.quote)}<td>${cents(m.quote.last)}</td></tr>`).join("")}</table>` : "";
    const sparkTicker = homeT || (g.game[0] && g.game[0].ticker) || "";
    const sparkLabel = (g.game.find((m) => m.ticker === sparkTicker) || {}).yes_sub_title || "";
    return `
      <div class="card game">
        <div class="head"><span class="title who">${g.away && g.home ? `${logo(g.away, 28)}${esc(g.away.name)} <span class="muted">at</span> ${logo(g.home, 28)}${esc(g.home.name)}` : esc(g.title)}</span>
          ${isLive(g) ? `<span class="pill live">LIVE</span>` : `<span class="muted small">${when(g.when_ms)}</span>`}</div>
        <table>
          <tr><th>Moneyline</th><th>Bid</th><th>Ask</th><th>Model</th><th>Edge</th></tr>
          ${rows || `<tr><td colspan="5" class="muted">No moneyline markets</td></tr>`}
        </table>
        <div class="lines">${lines}</div>
        <details data-spark="${esc(sparkTicker)}">
          <summary class="more">All lines and price chart</summary>
          <div class="small muted" style="margin-top:8px">${esc(sparkLabel)} mid, last 24h</div>
          <svg class="spark" viewBox="0 0 300 56" preserveAspectRatio="none"></svg>
          ${ladder(g.spread, "Spreads")}${ladder(g.total, "Totals")}
        </details>
      </div>`;
  }).join("") + `<p class="small muted">Edge = model probability minus the price you'd pay at the ask, in cents per $1 contract, before Kalshi fees. The game model has not beaten closing prices in backtests, so treat it as information, not a bet signal.</p>`;
}

async function drawSpark(el) {
  const t = el.dataset.spark; const svg = el.querySelector("svg");
  if (!t || svg.dataset.done) return;
  svg.dataset.done = "1";
  try {
    const pts = await (await fetch(`/api/history?ticker=${encodeURIComponent(t)}&hours=24`)).json();
    if (pts.length < 2) { svg.outerHTML = `<div class="small muted">Not enough history yet.</div>`; return; }
    const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
    const x0 = Math.min(...xs), x1 = Math.max(...xs);
    const y0 = Math.min(...ys) - 0.01, y1 = Math.max(...ys) + 0.01;
    const path = pts.map((p, i) => `${i ? "L" : "M"}${((p[0] - x0) / (x1 - x0 || 1) * 300).toFixed(1)},${(52 - (p[1] - y0) / (y1 - y0 || 1) * 48).toFixed(1)}`).join("");
    svg.innerHTML = `<path d="${path}" fill="none" stroke="#34d399" stroke-width="2" vector-effect="non-scaling-stroke"/>`;
    svg.insertAdjacentHTML("afterend", `<div class="row small muted"><span>${cents(ys[0])}</span><span>now ${cents(ys[ys.length - 1])}</span></div>`);
  } catch { /* leave blank */ }
}

function viewProps(d) {
  const all = d.props.flatMap((g) => g.markets.map((m) => ({ ...m, game: g })));
  if (!all.length) return `<div class="empty">No player prop markets yet.<br><span class="small">They appear here as soon as the logger starts tracking prop series.</span></div>`;
  const kinds = [...new Set(all.map((m) => m.market_kind))].sort();
  const f = state.propFilter.trim().toLowerCase();
  const shown = all.filter((m) => (state.propKind === "all" || m.market_kind === state.propKind) &&
    (!f || `${m.title} ${m.yes_sub_title} ${(m.prediction || {}).player || ""}`.toLowerCase().includes(f)));
  shown.sort((a, b) => {
    const ea = a.prediction ? Math.max(a.prediction.yes_edge_at_ask ?? -9, a.prediction.no_edge_at_ask ?? -9) : -99;
    const eb = b.prediction ? Math.max(b.prediction.yes_edge_at_ask ?? -9, b.prediction.no_edge_at_ask ?? -9) : -99;
    return eb - ea;
  });
  const rows = shown.slice(0, 200).map((m) => {
    const p = m.prediction || {};
    const name = p.player || m.yes_sub_title || m.title;
    const stat = (p.stat || m.market_kind.replace(/^prop_?/, "")).replace(/_/g, " ");
    const line = p.line ?? m.strike;
    const best = Math.max(p.yes_edge_at_ask ?? -9, p.no_edge_at_ask ?? -9);
    const side = p.p_yes == null ? "" : (p.yes_edge_at_ask ?? -9) >= (p.no_edge_at_ask ?? -9) ? "Yes" : "No";
    const pic = m.player_photo ? `<img class="headshot" src="${esc(m.player_photo)}" alt="" loading="lazy">` : logo(m.team || null, 32);
    return `<tr><td><div class="who">${pic}<div><div>${esc(name)}</div><div class="small muted">${esc(stat)}${line != null ? " " + esc(line) : ""}${p.pred_mean != null ? ` · proj ${Number(p.pred_mean).toFixed(1)}` : ""}</div></div></div></td>
      ${quoteCells(m.quote)}<td>${pct(p.p_yes)}</td><td class="${edgeCls(best > -9 ? best : null)}">${best > -9 ? side + " " + signed(best) : "–"}</td></tr>`;
  }).join("");
  return `
    <input class="search" id="propSearch" placeholder="Search player or team" value="${esc(state.propFilter)}">
    <div class="seg">${["all", ...kinds].map((k) => `<button data-kind="${esc(k)}" class="${state.propKind === k ? "on" : ""}">${esc(k === "all" ? "All" : k.replace(/^prop_?/, "").replace(/_/g, " "))}</button>`).join("")}</div>
    <div class="card"><table><tr><th>Player</th><th>Bid</th><th>Ask</th><th>Model</th><th>Best edge</th></tr>${rows || `<tr><td colspan="5" class="muted">No matches</td></tr>`}</table></div>
    <p class="small muted">${shown.length} markets${shown.length > 200 ? ", top 200 by edge shown" : ""}. Model = probability the Yes side wins. Edge is before fees.</p>`;
}

function viewNews(d) {
  if (!d.news.length) return `<div class="empty">No news events yet.<br><span class="small">Injury and lineup changes show up here as they're detected.</span></div>`;
  const cls = (s) => ({ out: "bad", doubtful: "bad", questionable: "warn", probable: "good", available: "good", starting: "good" }[String(s || "").toLowerCase()] || "");
  return d.news.map((n) => {
    const t = n.detected_ms || n.ts_ms;
    const change = n.prev_status ? `${esc(n.prev_status)} → ${esc(n.status)}` : esc(n.status || "");
    return `<div class="card news-item">
      <div class="meta">${n.team ? `<span class="pill">${esc(n.team)}</span>` : ""}${n.status ? `<span class="pill ${cls(n.status)}">${change}</span>` : ""}
        <span class="small muted">${esc(n.kind || "")} · ${ago(t)}</span></div>
      <div>${n.player ? `<b>${esc(n.player)}</b> ` : ""}${esc(n.headline || "")}</div>
      <div class="small muted">${esc(n.source || "")}${n.url && /^https?:\/\//.test(n.url) ? ` · <a href="${esc(n.url)}" target="_blank" rel="noopener noreferrer">source</a>` : ""}</div>
    </div>`;
  }).join("");
}

function viewBot(d) {
  const b = d.bot;
  if (!b.exists) return `
    <div class="card"><div class="row"><b>Trading bot</b><span class="pill">not built yet</span></div>
      <p class="muted small">Positions, open orders, P&amp;L and approvals will live here. The current Kalshi key is read-only, so nothing on this server can place a bet yet.</p></div>
    <h2>Positions</h2><div class="card muted small">None</div>
    <h2>Controls</h2>
    <button class="btn danger" disabled>Pause all trading</button>
    <p class="small muted">Controls turn on once the bot exists and uses a separate trading key.</p>`;
  return `<pre class="card small">${esc(JSON.stringify(b, null, 2))}</pre>`;
}

// ---------- render ----------
const VIEWS = { overview: viewOverview, games: viewGames, props: viewProps, news: viewNews, bot: viewBot };
const TITLES = { overview: "Overview", games: "Games", props: "Player props", news: "News", bot: "Bot" };

function render() {
  const view = document.getElementById("view");
  document.getElementById("pageTitle").textContent = TITLES[state.tab];
  document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === state.tab));
  const dot = document.getElementById("dot");
  const d = state.data;
  if (!d) {
    view.innerHTML = state.error ? `<div class="alert bad">Can't reach the server: ${esc(state.error)}. Is Tailscale on?</div>` : `<div class="empty">Loading…</div>`;
    dot.className = "dot " + (state.error ? "bad" : "");
    return;
  }
  const levels = d.health.alerts.map((a) => a.level);
  dot.className = "dot " + (state.error || levels.includes("bad") ? "bad" : levels.includes("warn") ? "warn" : "good");

  // Keep open drill-downs and the search box focus across refreshes.
  const open = [...view.querySelectorAll("details[open]")].map((x) => x.dataset.spark);
  const focused = document.activeElement && document.activeElement.id;
  const caret = focused === "propSearch" ? document.activeElement.selectionStart : null;
  view.innerHTML = (state.error ? `<div class="alert warn">Last refresh failed (${esc(state.error)}). Showing data from ${ago(state.fetchedAt)}.</div>` : "") + VIEWS[state.tab](d);
  view.querySelectorAll("details[data-spark]").forEach((el) => {
    if (open.includes(el.dataset.spark)) { el.open = true; drawSpark(el); }
    el.addEventListener("toggle", () => el.open && drawSpark(el));
  });
  const search = document.getElementById("propSearch");
  if (search) {
    search.addEventListener("input", (e) => { state.propFilter = e.target.value; render(); });
    if (focused === "propSearch") { search.focus(); search.setSelectionRange(caret, caret); }
  }
  view.querySelectorAll("[data-kind]").forEach((b) => b.addEventListener("click", () => { state.propKind = b.dataset.kind; render(); }));

  const newest = Math.max(0, ...d.news.map((n) => n.detected_ms || n.ts_ms || 0));
  if (state.tab === "news" && newest > state.seenNews) { state.seenNews = newest; safeSet("seenNews", String(newest)); }
  const unseen = d.news.filter((n) => (n.detected_ms || n.ts_ms || 0) > state.seenNews).length;
  const badge = document.getElementById("newsBadge");
  badge.hidden = !unseen; badge.textContent = unseen > 9 ? "9+" : unseen;
  updateClock();
}

function updateClock() {
  document.getElementById("updated").textContent = state.fetchedAt ? ago(state.fetchedAt) : "…";
}

document.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => {
  state.tab = b.dataset.tab; safeSet("tab", state.tab); window.scrollTo(0, 0); render();
}));
document.getElementById("refresh").addEventListener("click", load);
document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
const savedTab = safeGet("tab"); if (savedTab && VIEWS[savedTab]) state.tab = savedTab;
setInterval(() => { if (!document.hidden) load(); }, REFRESH_MS);
setInterval(updateClock, 5000);
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
render();
load();
