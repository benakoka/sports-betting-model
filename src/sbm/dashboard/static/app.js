// SBM phone app. Plain JS, no build step. Reads /api/app and refreshes
// every 10 s while a game is live, every 30 s otherwise.
"use strict";
{
const S = { tab: "today", d: null, at: 0, err: null, stat: "all", q: "", openGame: null, sheet: null,
            day: null, gtab: "plays", detail: null, allPlays: false, allSettled: false, allLog: false, confirmReset: false, hist: {}, pop: null, popRange: "week", hiddenAt: 0,
            closed: (() => { try { return JSON.parse(get("closedSecs") || "{}") || {}; } catch { return {}; } })(),
            seenNews: Number(get("seenNews") || 0) };
function get(k) { try { return localStorage.getItem(k); } catch { return null; } }
function put(k, v) { try { localStorage.setItem(k, v); } catch {} }

// ---------- formatting ----------
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pc = (p) => (p == null ? "–" : Math.round(p * 100) + "%");
const time = (ms) => new Date(ms).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
function day(ms) {
  const d = new Date(ms), t = new Date(), y = new Date(); y.setDate(t.getDate() - 1);
  const tm = new Date(); tm.setDate(t.getDate() + 1);
  if (d.toDateString() === t.toDateString()) return "Today";
  if (d.toDateString() === tm.toDateString()) return "Tomorrow";
  if (d.toDateString() === y.toDateString()) return "Last night";
  return d.toLocaleDateString([], { weekday: "long", month: "short", day: "numeric" });
}
function ago(ms) {
  if (!ms) return "never";
  const s = Math.max(0, (Date.now() - ms) / 1000);
  return s < 60 ? `${Math.round(s)}s ago` : s < 3600 ? `${Math.round(s / 60)} min ago` : s < 86400 ? `${Math.round(s / 3600)} h ago` : `${Math.round(s / 86400)} d ago`;
}
const usd = (v) => (v == null ? "–" : (v < 0 ? "−$" : "$") + Math.abs(v).toFixed(2));
const susd = (v) => (v == null ? "–" : (v > 0 ? "+" : v < 0 ? "−" : "") + "$" + Math.abs(v).toFixed(2));
const cents = (p) => (p == null ? "–" : Math.round(p * 100) + "¢");
const tone = (v) => (v > 0.004 ? "up" : v < -0.004 ? "down" : "");
const gb = (n) => (n / 1073741824).toFixed(1) + " GB";
const dkey = (ms) => { const d = new Date(ms); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`; };
function gameDays() { return [...new Set((S.d.games || []).filter((g) => g.tip_ms).map((g) => dkey(g.tip_ms)))].sort(); }
function currentDay() {
  const days = gameDays(), today = dkey(Date.now());
  if (S.day && days.includes(S.day)) return S.day;
  return days.includes(today) ? today : days.find((x) => x > today) || days[days.length - 1] || today;
}
const dayGames = (day) => S.d.games.filter((g) => g.tip_ms && dkey(g.tip_ms) === day).sort((a, b) => a.tip_ms - b.tip_ms);
function daySwitcher() {
  const days = gameDays(), cur = currentDay(), i = days.indexOf(cur);
  const [y, m, dd] = cur.split("-").map(Number), ms = new Date(y, m - 1, dd, 12).getTime();
  const n = dayGames(cur).length;
  return `<div class="days"><button class="arrow" data-day="${esc(days[i - 1] || "")}" ${i > 0 ? "" : "disabled"} aria-label="Previous day"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;margin:auto"><path d="m15 18-6-6 6-6"/></svg></button>
    <div class="lbl">${esc(day(ms))}<small>${new Date(ms).toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" })} · ${n} game${n === 1 ? "" : "s"}</small></div>
    <button class="arrow" data-day="${esc(days[i + 1] || "")}" ${i >= 0 && i < days.length - 1 ? "" : "disabled"} aria-label="Next day"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;margin:auto"><path d="m9 18 6-6-6-6"/></svg></button></div>`;
}
const qtr = (g) => g.period > 4 ? `OT${g.period > 5 ? g.period - 4 : ""}` : `Q${g.period}`;

// ---------- pieces ----------
const logo = (t, s = 40) => t ? `<span class="logo" style="--s:${s}px"><img src="${esc(t.logo)}" alt="${esc(t.name)}" loading="lazy"></span>` : "";
function photo(p, s = 48) {
  const inner = p.photo ? `<img src="${esc(p.photo)}" alt="" loading="lazy">` : esc(p.initials || "?");
  return `<span class="photo" style="--s:${s}px;--tc:${esc((p.team || {}).color || "#334155")}">${inner}${p.photo && p.team ? logo(p.team, 20).replace('class="logo"', 'class="logo mini"') : ""}</span>`;
}
function stateTag(g) {
  if (g.state === "live") return `<span class="live">LIVE</span> <span>${qtr(g)} · ${esc(g.clock || "")}</span>`;
  if (g.state === "final") return `<span class="final">FINAL</span>`;
  if (g.state === "off") return `<span class="final">POSTPONED</span>`;
  return `<span>${g.tip_ms ? day(g.tip_ms) + " · " + time(g.tip_ms) : ""}</span>`;
}
function verdict(g) {
  const h = g.home, a = g.away;
  if (g.state === "off") return "Postponed or cancelled";
  if (g.state === "final") {
    const w = (g.score.home ?? 0) > (g.score.away ?? 0) ? h : a;
    return `${w.team.name} won`;
  }
  if (h.model == null) return h.chance == null ? "No Kalshi prices yet" : `Kalshi favors the ${(h.chance >= .5 ? h : a).team.name}`;
  const diff = (h.model - (h.chance ?? h.model)) * 100;
  if (Math.abs(diff) < 3) return "Model agrees with Kalshi";
  return `Model likes the ${(diff > 0 ? h : a).team.name} more`;
}
function gameCard(g) {
  const live = g.state === "live" || g.state === "final", sc = g.score;
  const side = (s, k) => {
    const lost = g.state === "final" && sc[k] != null && sc[k] < sc[k === "home" ? "away" : "home"];
    const big = live && sc[k] != null ? `${sc[k]}<small>${g.state === "live" ? pc(s.chance) + " to win" : "&nbsp;"}</small>` : `${pc(s.chance)}<small>to win</small>`;
    return `<div class="team${lost ? " lost" : ""}">${logo(s.team)}<div class="nm cond">${esc(s.team.name)}<small>${esc(s.team.city || "")}${k === "home" ? " · home" : ""}</small></div><div class="big num">${big}</div></div>`;
  };
  const pa = g.away.chance, ph = g.home.chance;
  const tug = pa != null && ph != null && (g.state === "pre" || g.state === "live") ? `<div class="tug"><i style="width:${(pa / (pa + ph)) * 100}%;background:${esc(g.away.team.color || "#888")}"></i><i style="flex:1;background:${esc(g.home.team.color || "#888")}"></i></div>` : "";
  return `<button class="game" data-game="${esc(g.key)}">
    <div class="top">${stateTag(g)}<span>${g.state === "pre" ? "Kalshi odds" : ""}</span></div>
    ${side(g.away, "away")}${side(g.home, "home")}${tug}
    <div class="say"><span>${esc(verdict(g))}</span><b>Details ›</b></div></button>`;
}

const STAT_ORDER = { points: 0, rebounds: 1, assists: 2, threes: 3, pra: 4, steals: 5, blocks: 6, double_double: 7, triple_double: 8 };
// One card per player, lines for the chosen stat (or each stat's main line).
function playerCards(props, statFilter, limit = 80) {
  const by = new Map();
  for (const p of props) {
    if (statFilter !== "all" && p.stat !== statFilter) continue;
    const k = p.player_id || p.player;
    if (!by.has(k)) by.set(k, { p, lines: [] });
    const c = by.get(k);
    if ((!c.p.player && p.player) || (!c.p.photo && p.photo)) c.p = p;  // card header: the line with the most info
    c.lines.push(p);
  }
  const g = Object.fromEntries((S.d.games || []).map((x) => [x.key, x]));
  const cards = [...by.values()].map(({ p, lines }) => {
    if (statFilter === "all") {  // main line per stat: the one priced closest to 50%
      const best = new Map();
      for (const l of lines) {
        const cur = best.get(l.stat), score = (x) => (x.chance == null ? 9 : Math.abs(x.chance - .5));
        if (!cur || score(l) < score(cur)) best.set(l.stat, l);
      }
      lines = [...best.values()];
    }
    lines.sort((a, b) => (STAT_ORDER[a.stat] ?? 9) - (STAT_ORDER[b.stat] ?? 9) || a.line - b.line);
    return { p, lines, game: g[p.game_key] };
  });
  const rank = { live: 0, pre: 1, final: 2, off: 3 };
  cards.sort((a, b) => (rank[a.p.game_state] - rank[b.p.game_state]) || ((a.game || {}).tip_ms - (b.game || {}).tip_ms) || String(a.p.player).localeCompare(String(b.p.player)));
  return cards.slice(0, limit).map(({ p, lines, game }) => {
    const sl = p.stat_label;
    const now = p.current != null && p.game_state !== "pre" ? `<div class="now">${p.game_state === "live" ? "Now" : "Final"}<b class="num">${statFilter === "all" ? (p.minutes ?? 0) + " min" : esc(p.current) + " " + esc(sl)}</b></div>` : "";
    const opp = game ? (game.home.team.code === (p.team || {}).code ? "vs " + game.away.team.name : "at " + game.home.team.name) : "";
    const chips = lines.map((l) => {
      const fin = l.game_state === "final", cls = l.hit ? "hit" : fin && l.hit === false ? "miss" : "";
      const prog = l.current != null && l.line && !l.hit && l.game_state === "live" ? `<span class="bar" style="width:${Math.min(100, (l.current / l.line) * 100)}%"></span>` : "";
      const label = l.stat.endsWith("double") ? l.stat_label : `${l.line}+ ${l.stat_label}`;
      const status = l.current != null && l.game_state !== "pre" && !l.stat.endsWith("double") ? `${l.current} of ${l.line}${l.game_state === "live" && !l.hit && l.chance != null ? ` · ${pc(l.chance)}` : ""}` : `Kalshi ${pc(l.chance)}`;
      const edge = l.edge != null && l.edge >= .03 ? `<div class="edge">Model ${pc(l.model)} · +${Math.round(l.edge * 100)}¢</div>` : "";
      return `<div class="ln ${cls}"><div class="l">${esc(label)}</div><div class="p">${esc(status)}</div>${edge}${prog}</div>`;
    }).join("");
    return `<div class="player"><div class="hd">${photo(p)}<div class="who"><div class="name cond">${esc(p.player || "")}</div>
      <div class="meta">${esc((p.team || {}).name || "")} ${esc(opp)}${p.game_state === "live" && game ? ` · ${qtr(game)} ${esc(game.clock || "")}` : ""}</div></div>${now}</div>
      <div class="lines">${chips}</div></div>`;
  }).join("") || `<div class="empty">No player props here yet.</div>`;
}

function stClass(s) {
  s = String(s || "").toLowerCase();
  return ["out", "doubtful"].includes(s) ? "bad" : ["questionable", "game time decision"].includes(s) ? "warn" : ["probable", "available", "starting", "active"].includes(s) ? "good" : "";
}
function newsCard(n) {
  const t = n.team ? { code: n.team, name: n.team, logo: `/img/team/${encodeURIComponent(n.team)}.png` } : null;
  const link = n.url && /^https?:\/\//.test(n.url) ? ` · <a href="${esc(n.url)}" target="_blank" rel="noopener noreferrer">source</a>` : "";
  return `<div class="news">${logo(t, 40)}<div style="flex:1">
    <div class="row" style="justify-content:flex-start;gap:8px;flex-wrap:wrap"><span class="h">${esc(n.player || n.team || "")}</span>${n.status ? `<span class="st ${stClass(n.status)}">${esc(n.status)}</span>` : ""}</div>
    <div>${esc(n.headline || "")}</div>
    <div class="d">${n.prev_status && String(n.prev_status).toLowerCase() !== String(n.status || "").toLowerCase() ? `Was ${esc(String(n.prev_status).toLowerCase())} · ` : ""}${esc(srcName(n.source))} · ${ago(n.detected_ms || n.ts_ms)}${link}</div></div></div>`;
}

// ---------- v3 layout pieces ----------
// Score bar: every game of the day as a small tile, live first. Tap one to open it.
function scoreBar(games) {
  const rank = { live: 0, pre: 1, final: 2, off: 3 };
  const gs = games.slice().sort((a, b) => rank[a.state] - rank[b.state] || a.tip_ms - b.tip_ms);
  if (!gs.length) return "";
  return `<div class="sbar">${gs.map((g) => {
    const live = g.state === "live", pre = g.state === "pre" || g.state === "off";
    const st = live ? `<span class="clk">${qtr(g)} ${esc(g.clock || "")}</span>` : g.state === "final" ? "Final" : g.state === "off" ? "Postponed" : esc(time(g.tip_ms));
    const side = (s, k) => {
      const lost = g.state === "final" && g.score[k] < g.score[k === "home" ? "away" : "home"];
      return `<div class="sb-t${lost ? " lost" : ""}">${logo(s.team, 22)}<span class="cd">${esc(s.team.code)}</span><b class="num">${pre ? pc(s.chance) : esc(g.score[k] ?? 0)}</b></div>`;
    };
    return `<button class="sb is-${g.state}" data-game="${esc(g.key)}"><div class="sb-s">${live ? `<i class="ldot"></i>` : ""}${st}</div>${side(g.away, "away")}${side(g.home, "home")}</button>`;
  }).join("")}</div>`;
}
// Small sparkline of the account value.
function spark(pts, start) {
  if (!pts || pts.length < 2) return "";
  const W = 120, H = 44, ys = pts.map((p) => p[1]).concat([start]), lo = Math.min(...ys), hi = Math.max(...ys), x0 = pts[0][0], x1 = pts[pts.length - 1][0];
  const X = (x) => (x - x0) / (x1 - x0 || 1) * W, Y = (y) => 3 + (hi - y) / (hi - lo || 1) * (H - 6);
  const d = pts.map((p, i) => `${i ? "L" : "M"}${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join("");
  const c = pts[pts.length - 1][1] >= start ? "var(--good)" : "var(--bad)";
  return `<svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true"><line x1="0" x2="${W}" y1="${Y(start)}" y2="${Y(start)}" stroke="var(--mut)" stroke-dasharray="2 3" vector-effect="non-scaling-stroke" opacity=".6"/><path d="${d}" fill="none" stroke="${c}" stroke-width="2" vector-effect="non-scaling-stroke" stroke-linejoin="round"/></svg>`;
}
// Tonight's money block: account value, today's result, a sparkline, and what the bot holds.
function moneyHero(pp) {
  if (!pp || !pp.exists) return "";
  const a = pp.account, today = dkey(Date.now());
  const doneToday = (pp.settled || []).filter((b) => (b.game_day || dkey(b.closed_ms || 0)) === today);
  const net = doneToday.reduce((x, b) => x + (b.pnl || 0), 0);
  const w = doneToday.filter((b) => (b.pnl || 0) > 0).length, l = doneToday.filter((b) => (b.pnl || 0) < 0).length;
  const paused = a.status === "paused";
  return `<button class="mhero" data-tab="bets">
    <div class="mh-top"><span class="eyebrow">Paper account</span><span class="pill ${paused ? "warn" : "good"}"><i></i>${paused ? "Paused" : "Betting"}</span></div>
    <div class="mh-mid"><div><div class="mh-v num">${usd(a.equity)}</div><div class="mh-c ${tone(a.pnl)}">${Math.abs(a.pnl) < 0.005 ? "Even" : susd(a.pnl)} all time</div></div>${spark(pp.equity, a.start_cash)}</div>
    <div class="mh-row">
      <div><b class="num ${tone(net)}">${doneToday.length ? susd(net) : "–"}</b><span>Today</span></div>
      <div><b class="num">${pp.stats.open}</b><span>Open</span></div>
      <div><b class="num">${(pp.orders || []).length}</b><span>Waiting</span></div>
      <div><b class="num">${doneToday.length ? `${w}–${l}` : "–"}</b><span>W–L today</span></div>
    </div></button>`;
}
// A bet as a ticket: colored edge for how it's going, title, one-line status with a thin bar, money on the right.
function ticket(b) {
  const bet = betCost(b), win = (b.count || 0) - bet, t = trackInfo(b);
  const fc = finalCall(b);
  const tn = fc != null ? (fc ? "good" : "bad") : t ? t.tn : "idle";
  let line = t ? `${t.fin ? "Final" : `<span class="clk sm">${esc(t.when)}</span>`} ${t.txt}` : betWhen(b);
  if (fc != null) line = `<span class="st ${fc ? "good" : "bad"}">${fc ? "Won" : "Lost"}</span> ${fc ? `Kalshi pays ${usd(b.count || 0)} in a few minutes` : "Kalshi closes it in a few minutes"}`;
  const bar = t && t.pct != null ? `<div class="tk-bar"><i style="width:${Math.max(3, Math.min(100, t.pct))}%"></i></div>` : "";
  const pend = b.pending === "sell" ? `<div class="d sm">Cashing out…</div>` : "";
  return `<button class="tk ${tn}" data-pos="${esc(b.id)}">${betPic(b, 42)}<div class="tk-m"><div class="t">${esc(betTitle(b))}</div><div class="d">${line}</div>${bar}${pend}</div>
    <div class="tk-r"><b class="num up">+${usd(win)}</b><small>${usd(bet)} → ${usd(bet + win)}</small>${b.value != null ? `<small>now ${usd(b.value)}</small>` : ""}</div></button>`;
}
function waitTicket(o) {
  const pend = o.pending === "take" ? " · betting now…" : o.pending === "veto" ? " · vetoing…" : "";
  return `<button class="tk wait" data-order="${esc(o.id)}">${betPic(o, 42)}<div class="tk-m"><div class="t">${esc(betTitle(o))}</div>
    <div class="d">Bid ${cents(o.price)}${o.filled ? ` · ${o.filled} filled` : ""}${o.expires_ms ? ` · until ${esc(time(o.expires_ms))}` : ""}${pend}</div></div>
    <div class="tk-r"><b class="num">${usd(o.reserved)}</b><small>pays ${usd(Math.max(o.left, o.reserved))}</small></div></button>`;
}
function doneTicket(b) {
  const sv = b.settle_value, won = sv != null ? sv >= 1 : (b.pnl || 0) > 0, lost = sv != null ? sv <= 0 : (b.pnl || 0) < 0;
  const tag = b.provisional ? (won ? `Won · waiting for Kalshi to pay ${usd(b.payout)}` : "Lost · waiting for Kalshi to confirm") : b.status === "closed" ? "Sold" : won ? "Won" : lost ? "Lost" : sv != null ? `Paid ${cents(sv)}` : "Push";
  return `<div class="tk ${b.status === "closed" ? "idle" : won ? "good" : lost ? "bad" : "idle"}">${betPic(b, 42)}<div class="tk-m"><div class="t">${esc(betTitle(b))}</div>
    <div class="d">${b.outcome ? `<span class="had">${esc(b.outcome.text)}</span> · ` : ""}${tag} · bet ${usd(betCost(b))}</div>${b.mismatch ? `<div class="d" style="color:var(--warn)">Kalshi's result differs from the box score the app first used.</div>` : ""}</div>
    <div class="tk-r"><b class="num ${tone(b.pnl)}">${susd(b.pnl)}</b></div></div>`;
}
// Ring around a player photo showing how close a prop is to hitting.
function propRing(p) {
  const f = Math.max(0, Math.min(1, p.current / p.line)), r = 33, c = 2 * Math.PI * r;
  return `<button class="ring" data-game="${esc(p.game_key)}"><div class="rg-pic"><svg viewBox="0 0 76 76" aria-hidden="true"><circle cx="38" cy="38" r="${r}" class="rg-bg"/><circle cx="38" cy="38" r="${r}" class="rg-fg" stroke-dasharray="${(f * c).toFixed(1)} ${c.toFixed(1)}"/></svg>${photo(p, 56)}</div>
    <div class="rg-n">${esc((p.player || "").split(" ").slice(-1)[0])}</div><div class="rg-v num">${p.current}<small>/${p.line}</small></div><div class="rg-s">${esc(p.stat_label)} · ${pc(p.chance)}</div></button>`;
}
// A game as one compact scoreboard row.
function gameRow(g) {
  const live = g.state === "live", pre = g.state === "pre" || g.state === "off", sc = g.score;
  const st = live ? `<span class="clk">${qtr(g)} ${esc(g.clock || "")}</span>` : g.state === "final" ? `<span class="final">FINAL</span>` : g.state === "off" ? "Postponed" : `<b>${esc(time(g.tip_ms))}</b>`;
  const side = (s, k) => {
    const lost = g.state === "final" && sc[k] < sc[k === "home" ? "away" : "home"];
    const val = pre ? pc(s.chance) : esc(sc[k] ?? 0);
    const sub = live && s.chance != null ? `<small>${pc(s.chance)}</small>` : "";
    return `<div class="gr-t${lost ? " lost" : ""}">${logo(s.team, 30)}<span class="gr-n cond">${esc(s.team.name)}</span>${sub}<b class="num${pre ? " pct" : ""}">${val}</b></div>`;
  };
  return `<button class="gr is-${g.state}" data-game="${esc(g.key)}"><div class="gr-st">${st}</div><div class="gr-body">${side(g.away, "away")}${side(g.home, "home")}</div>
    <div class="gr-say">${esc(verdict(g))}</div></button>`;
}

// ---------- tabs ----------
function viewToday(d) {
  const live = d.games.filter((g) => g.state === "live"), pre = d.games.filter((g) => g.state === "pre"), fin = d.games.filter((g) => g.state === "final");
  let h = "";
  const todayG = d.games.filter((g) => g.state === "live" || (g.tip_ms && dkey(g.tip_ms) === dkey(Date.now())) || (g.state === "pre" && g.tip_ms - Date.now() < 30 * 3600e3));
  h += scoreBar(todayG);
  h += moneyHero(d.paper);
  const pp = d.paper && d.paper.exists ? d.paper : null;
  const mine = pp ? (pp.open || []).slice().sort((a, b) => (a.game_state === "live" ? 0 : 1) - (b.game_state === "live" ? 0 : 1)) : [];
  if (mine.length) h += `<h2>Your bets <span class="count">${mine.length}</span><button class="more" data-tab="bets">All bets</button></h2><div class="tks">${mine.slice(0, 5).map(ticket).join("")}</div>`;
  const close = d.props.filter((p) => p.game_state === "live" && p.current != null && p.line && !p.hit && !p.stat.endsWith("double") && p.current / p.line >= .6)
    .sort((a, b) => b.current / b.line - a.current / a.line).slice(0, 6);
  if (close.length) h += `<h2>Close to hitting</h2><div class="rings">${close.map(propRing).join("")}</div>`;
  // Best spots, scored by the paper bot's own rules (server: spots.py): the edge
  // is after blending the model with Kalshi and paying the fee, and each line
  // says what the bot is doing about it.
  const sp = (d.spots || []).filter((x) => x.status !== "gap").slice(0, 5).concat((d.spots || []).filter((x) => x.status === "gap").slice(0, 2));
  if (sp.length) h += `<h2>Best spots <span class="hint">edge after fees</span></h2><div class="list">` + sp.map((x) => {
    const pic = x.kind === "prop" ? photo({ photo: x.photo, initials: x.initials, team: x.team }, 44) : logo(x.team, 44);
    const cls = x.status === "gap" || x.status === "injury" || x.status === "veto" ? "skip" : x.status === "bet" || x.status === "held" ? "done" : "";
    const info = x.kind === "prop" && x.projection != null ? `Projects ${Number(x.projection).toFixed(1)} · ` : "";
    return `<button class="pick ${cls}" data-game="${esc(x.game_key)}">${pic}<div class="what"><div class="t">${esc(x.title)}</div>
      <div class="d">${info}Model ${pc(x.p)} · Kalshi ${pc(x.mid)}</div><div class="d why">${esc(x.reason)}</div></div>
      <span class="val ${cls ? "" : "good"}">+${Math.round(x.edge * 100)}¢</span></button>`;
  }).join("") + `</div>`;
  const news = d.news.slice(0, 2);
  if (news.length) h += `<h2>Latest news<button class="more" data-tab="news">All news</button></h2><div class="list">${news.map(newsCard).join("")}</div>`;
  const soon = pre.filter((g) => g.tip_ms && g.tip_ms - Date.now() < 30 * 3600e3);
  if (!todayG.length && pre.length) h += `<h2>Next games</h2><div class="list">${pre.filter((g) => dkey(g.tip_ms) === dkey(pre[0].tip_ms)).map(gameRow).join("")}</div>`;
  if (!live.length && !pre.length && !fin.length) {
    h += `<div class="empty">No NBA games right now.</div>`;
  } else if (!live.length && !soon.length && !pre.length) {
    h += `<div class="empty">No more games scheduled this week.</div>`;
  }
  return h;
}
function viewGames(d) {
  if (!d.games.length) return `<div class="empty">No NBA games this week.</div>`;
  const gs = dayGames(currentDay());
  const grp = (t, list) => list.length ? `<h2>${t} <span class="count">${list.length}</span></h2><div class="list">${list.map(gameRow).join("")}</div>` : "";
  return daySwitcher() + (gs.length ? grp("Live", gs.filter((g) => g.state === "live")) + grp("Up next", gs.filter((g) => g.state === "pre" || g.state === "off")) + grp("Final", gs.filter((g) => g.state === "final")) : `<div class="empty">No games this day.</div>`);
}
const STATS = [["all", "All"], ["points", "Points"], ["rebounds", "Rebounds"], ["assists", "Assists"], ["threes", "3-pointers"], ["pra", "Pts+Reb+Ast"], ["steals", "Steals"], ["blocks", "Blocks"], ["double_double", "Double-double"]];
function viewPlayers(d) {
  const q = S.q.trim().toLowerCase();
  const keys = new Set(dayGames(currentDay()).map((g) => g.key));
  const props = d.props.filter((p) => keys.has(p.game_key) && (!q || `${p.player} ${(p.team || {}).name} ${(p.team || {}).city}`.toLowerCase().includes(q)));
  return daySwitcher() + `<input class="search" id="q" type="search" placeholder="Search a player or team" value="${esc(S.q)}" autocomplete="off">
    <div class="chips">${STATS.map(([k, l]) => `<button data-stat="${k}" class="${S.stat === k ? "on" : ""}">${l}</button>`).join("")}</div>
    ${playerCards(props, S.stat)}`;
}
function viewNews(d) {
  return d.news.length ? `<div style="height:8px"></div>` + d.news.map(newsCard).join("") : `<div class="empty">No injury or lineup news yet.</div>`;
}


// ---------- paper betting ----------
function betPic(b, s = 44) {
  if (b.player_id || b.player_name) return photo({ photo: b.photo, initials: b.initials, team: b.team || null }, s);
  return b.team ? logo(b.team, s) : `<span class="logo" style="--s:${s}px"></span>`;
}
function betWhen(b) {
  if (b.game_state === "live") return `<span class="live">LIVE</span> ${b.period ? qtr(b) : ""} ${esc(b.clock || "")}`;
  if (b.game_state === "final") return "Game over · settling";
  return b.tip_ms ? `${day(b.tip_ms)} · ${time(b.tip_ms)}` : "";
}
// "Jalen Johnson 15+ points" bet on NO reads as "Jalen Johnson under 15 points".
function betTitle(b) {
  const t = b.title || b.player_name || b.ticker || "";
  if ((b.side || "yes") === "no") { const m = t.match(/^(.*?)\s+(\d+)\+\s+(.+)$/); if (m) return `${m[1]} under ${m[2]} ${m[3]}`; }
  return t;
}
// What the bet cost (price x contracts + Kalshi fee) and what it makes if it hits ($1 a contract, minus the bet).
const betCost = (b) => (b.avg_price || 0) * (b.count || 0) + (b.fees || 0);
// Bet $1.47 -> Pays $3.00 if it hits (the bet back plus winnings) -> profit +$1.53.
function money(bet, win, betLabel = "Bet") {
  return `<div class="money"><div><small>${betLabel}</small><b class="num">${usd(bet)}</b></div><i>→</i><div><small>If it hits</small><b class="num">${usd(bet + win)}</b></div><div class="profit"><small>Profit</small><b class="num up">+${usd(win)}</b></div></div>`;
}
function orderCard(o) {
  const pend = o.pending === "take" ? " · betting now…" : o.pending === "veto" ? " · vetoing…" : "";
  return `<button class="bet" data-order="${esc(o.id)}">${betPic(o, 40)}<div class="what">
      <div class="t">${esc(betTitle(o))}</div>
      ${money(o.reserved, Math.max(0, o.left - o.reserved), "Will bet")}
      <div class="d sm">Waiting for ${cents(o.price)} or better${o.filled ? ` · ${o.filled} filled` : ""}${o.expires_ms ? ` · gives up ${esc(time(o.expires_ms))}` : ""}${pend}</div></div><i class="chev">›</i></button>`;
}
// Game minutes played so far (12-minute quarters, 5-minute overtimes).
function minsPlayed(g) {
  const p = g.period || 0, m = /^(\d+):(\d+)/.exec(g.clock || ""), left = m ? +m[1] + +m[2] / 60 : 0;
  if (!p) return 0;
  return p <= 4 ? (p - 1) * 12 + (12 - Math.min(12, left)) : 48 + (p - 5) * 5 + (5 - Math.min(5, left));
}
// Live tracker for an open bet: where the stat (or score) stands vs what the bet needs.
// tone: good = hit/won, ok = on pace, risk = behind pace / losing, bad = busted.
function tracker(b) {
  const t = trackInfo(b); if (!t) return "";
  return t.html;
}
// Where an open bet stands: { tn, txt, pct, html } (html = the full tracker block).
function trackInfo(b) {
  const g = (S.d.games || []).find((x) => x.key === b.game_key);
  if (!g || (g.state !== "live" && g.state !== "final")) return null;
  const fin = g.state === "final", when = fin ? "Final" : `${qtr(g)} ${esc(g.clock || "")}`, no = (b.side || "yes") === "no";
  // A line from 0 to the goal with a dot that moves along it as the stat grows.
  const row = (tn, text, pct, cur, goal) => {
    const x = Math.max(0, Math.min(100, pct ?? 0));
    const line = pct != null ? `<div class="trk-line"><div class="trk-rail"><i style="width:${x}%"></i><b class="trk-dot" style="left:${x}%"><span>${esc(cur)}</span></b><em class="trk-goal"></em></div>
      <div class="trk-ends"><span>0</span><span>${no ? "Under " : ""}${esc(goal)}${no ? "" : "+"}</span></div></div>` : "";
    return { tn, txt: text, pct, when: fin ? "Final" : when, fin, html: `<div class="trk ${tn}"><div class="trk-w">${fin ? "Final" : `<span class="live">LIVE</span> ${when}`}</div><div class="trk-t">${text}</div>${line}</div>` };
  };
  const tk = b.ticker || "";
  if (tk.startsWith("KXNBAGAME-")) {
    const code = tk.split("-").pop(), ours = g.home.team.code === code ? "home" : "away", them = ours === "home" ? "away" : "home";
    const lead = (g.score[ours] ?? 0) - (g.score[them] ?? 0), name = g[ours].team.name, wantLead = no ? -lead : lead;
    const txt = lead === 0 ? `Tied ${g.score[ours] ?? 0}–${g.score[them] ?? 0}` : `${esc(name)} ${lead > 0 ? "up" : "down"} ${Math.abs(lead)} (${g.score[ours] ?? 0}–${g.score[them] ?? 0})`;
    const tn = fin ? (wantLead > 0 ? "good" : "bad") : wantLead > 0 ? "ok" : wantLead < -10 ? "bad" : "risk";
    const ch = g[ours].chance != null && !fin ? ` · Kalshi ${pc(no ? 1 - g[ours].chance : g[ours].chance)} for this bet` : "";
    return row(tn, txt + ch, null);
  }
  const p = (S.d.props || []).find((x) => x.ticker === tk);
  if (!p || p.current == null) return row("ok", "Waiting for stats", null);
  const nm = esc((p.player || "").split(" ").slice(-1)[0]), dbl = p.stat.endsWith("double");
  if (dbl) {
    const has = !!p.current, good = no ? !has : has;
    return row(fin ? (good ? "good" : "bad") : has ? (no ? "bad" : "good") : no ? "ok" : "risk", `${nm} ${has ? "has" : "doesn't have"} a ${esc(p.stat_label)} yet`, null);
  }
  const cur = p.current, line = p.line, mp = minsPlayed(g), pace = mp >= 4 ? cur * 48 / mp : null;
  let tn, txt;
  if (!no) {
    if (cur >= line) { tn = "good"; txt = `${nm} has ${cur} ${esc(p.stat_label)} · hit ✓`; }
    else { tn = fin ? "bad" : pace == null || pace >= line ? "ok" : "risk"; txt = `${nm} has ${cur} of ${line} ${esc(p.stat_label)} · needs ${line - cur} more`; }
  } else if (cur >= line) { tn = "bad"; txt = `${nm} has ${cur} ${esc(p.stat_label)} · went over ${line - 1}`; }
  else { tn = fin ? "good" : pace == null || pace < line ? "ok" : "risk"; txt = `${nm} has ${cur} ${esc(p.stat_label)} · ${line - 1 - cur} to spare under ${line}`; }
  if (!fin && pace != null && tn !== "good" && tn !== "bad") txt += ` · on pace for ${Math.round(pace)}`;
  return row(tn, txt, cur / line * 100, cur, line);
}
// Once the game is final: did this bet win by the final score / box score? (null = can't tell)
// Kalshi pays a few minutes later; the money only moves then.
function finalCall(b) {
  const g = (S.d.games || []).find((x) => x.key === b.game_key);
  if (!g || g.state !== "final") return null;
  const no = (b.side || "yes") === "no", tk = b.ticker || "";
  let yes = null;
  if (tk.startsWith("KXNBAGAME-")) {
    const code = tk.split("-").pop(), ours = g.home.team.code === code ? "home" : "away", them = ours === "home" ? "away" : "home";
    if (g.score && g.score[ours] != null && g.score[them] != null && g.score[ours] !== g.score[them]) yes = g.score[ours] > g.score[them];
  } else {
    const p = (S.d.props || []).find((x) => x.ticker === tk);
    if (p && p.current != null) yes = p.stat.endsWith("double") ? !!p.current : p.line != null ? p.current >= p.line : null;
  }
  return yes == null ? null : no ? !yes : yes;
}
function openBet(b, inGame = false) {
  const bet = betCost(b), win = (b.count || 0) - bet;
  const now = b.value != null ? ` · worth ${usd(b.value)} now` : "";
  const pend = b.pending === "sell" ? " · cashing out…" : "";
  return `<button class="bet" data-pos="${esc(b.id)}">${betPic(b)}<div class="what">
      <div class="t">${esc(betTitle(b))}${(() => { const w = finalCall(b); return w == null ? "" : ` <span class="st ${w ? "good" : "bad"}">${w ? "Won" : "Lost"}</span>`; })()}</div>
      ${finalCall(b) != null ? `<div class="d sm">${finalCall(b) ? `Won by the final ${(b.ticker || "").startsWith("KXNBAGAME-") ? "score" : "box score"}. Waiting for Kalshi to pay ${usd(b.count || 0)} (usually a few minutes).` : "Lost by the final score. Kalshi will close it out in a few minutes."}</div>` : ""}
      ${money(bet, win)}
      ${tracker(b) || `<div class="d">${betWhen(b)}</div>`}
      <div class="d sm">${esc((b.side || "yes").toUpperCase())} · ${b.count} at ${cents(b.avg_price)}${b.model_p != null ? ` · model ${pc(b.model_p)}` : ""}${now}${pend}</div></div><i class="chev">›</i></button>`;
}
function doneBet(b) {
  // Kalshi's result decides Won/Lost (settle_value is what our side paid per contract).
  const sv = b.settle_value, won = sv != null ? sv >= 1 : (b.pnl || 0) > 0, lost = sv != null ? sv <= 0 : (b.pnl || 0) < 0;
  const tag = b.provisional ? `<span class="st ${won ? "good" : "bad"}">${won ? "Won" : "Lost"}</span>` : b.status === "closed" ? `<span class="st">Sold</span>` : won ? `<span class="st good">Won</span>` : lost ? `<span class="st bad">Lost</span>` : sv != null ? `<span class="st">Paid ${cents(sv)}</span>` : `<span class="st">Push</span>`;
  return `<div class="bet">${betPic(b, 40)}<div class="what"><div class="t">${esc(betTitle(b))} ${tag}</div>
      ${b.outcome ? `<div class="d had">${esc(b.outcome.text)}</div>` : ""}
      ${b.provisional ? `<div class="d sm">${won ? `Waiting for Kalshi to pay ${usd(b.payout)}` : "Waiting for Kalshi to confirm"}</div>` : ""}
      ${b.mismatch ? `<div class="d sm" style="color:var(--warn)">Kalshi's result differs from the box score the app first used.</div>` : ""}
      <div class="d">Bet ${usd(betCost(b))}${b.closed_ms ? ` · ${ago(b.closed_ms)}` : ""}</div></div>
    <div class="amt"><b class="num ${tone(b.pnl)}">${susd(b.pnl)}</b></div></div>`;
}
// Press and drag on a chart to read the value under your finger (like a stock app).
// Each chart registers its series; the overlay is drawn on top of the SVG.
const CHARTS = [];
function scrubWrap(svg, series, opts) {
  const i = CHARTS.push({ series, ...opts }) - 1;
  return `<div class="scrub" data-scrub="${i}">${svg}<i class="sc-line" hidden></i><i class="sc-dot" hidden></i><div class="sc-tip" hidden></div></div>`;
}
function scrubAt(el, clientX) {
  const c = CHARTS[+el.dataset.scrub]; if (!c) return;
  const r = el.querySelector("svg").getBoundingClientRect();
  const f = Math.max(0, Math.min(1, (clientX - r.left) / r.width)), t = c.x0 + f * (c.x1 - c.x0);
  const near = (pts) => { let b = pts[0]; for (const p of pts) if (Math.abs(p[0] - t) < Math.abs(b[0] - t)) b = p; return b; };
  const first = near(c.series[0].pts), x = (first[0] - c.x0) / (c.x1 - c.x0 || 1) * r.width;
  const y = (c.top + (c.hi - first[1]) / (c.hi - c.lo || 1) * c.span) / c.H * r.height;
  const line = el.querySelector(".sc-line"), dot = el.querySelector(".sc-dot"), tip = el.querySelector(".sc-tip");
  line.hidden = dot.hidden = tip.hidden = false;
  line.style.left = x + "px"; line.style.height = r.height + "px";
  dot.style.left = x + "px"; dot.style.top = y + "px"; dot.style.background = c.series[0].color;
  const when = c.x1 - c.x0 < 18 * 3600000 ? time(first[0]) : `${new Date(first[0]).toLocaleDateString([], { month: "short", day: "numeric" })}, ${time(first[0])}`;
  tip.innerHTML = c.series.map((s) => `<b class="num" style="color:${s.color}">${esc(c.fmt(near(s.pts)[1]))}</b>`).join(" ") + `<span>${esc(when)}</span>`;
  const w = tip.offsetWidth; tip.style.left = Math.max(0, Math.min(r.width - w, x - w / 2)) + "px";
}
function scrubEnd() {
  if (!S.scrubbing) return;
  S.scrubbing.querySelectorAll(".sc-line,.sc-dot,.sc-tip").forEach((e) => (e.hidden = true));
  S.scrubbing = null;
  if (S.needRender) { S.needRender = false; render(); }
}
document.addEventListener("pointerdown", (e) => { const el = e.target.closest(".scrub"); if (!el) return; S.scrubbing = el; scrubAt(el, e.clientX); });
document.addEventListener("pointermove", (e) => { if (S.scrubbing) scrubAt(S.scrubbing, e.clientX); });
["pointerup", "pointercancel"].forEach((ev) => document.addEventListener(ev, scrubEnd));
function equityChart(pts, start) {
  if (!pts || pts.length < 2 || pts.every((p) => Math.abs(p[1] - start) < 0.005)) return `<div class="small mut" style="margin:10px 0 2px">The chart fills in once the bot starts betting.</div>`;
  const W = 340, H = 120, xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]).concat([start]);
  const x0 = xs[0], x1 = xs[xs.length - 1], lo = Math.min(...ys), hi = Math.max(...ys), pad = (hi - lo) * .12 || 1;
  const X = (x) => (x - x0) / (x1 - x0 || 1) * W, Y = (y) => 6 + (hi + pad - y) / (hi - lo + 2 * pad) * (H - 12);
  const d = pts.map((p, i) => `${i ? "L" : "M"}${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join("");
  const up = pts[pts.length - 1][1] >= start, c = up ? "var(--good)" : "var(--bad)";
  return scrubWrap(`<svg class="eq" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-label="Account value over time">
    <line x1="0" x2="${W}" y1="${Y(start)}" y2="${Y(start)}" stroke="var(--mut)" stroke-dasharray="3 4" stroke-width="1" vector-effect="non-scaling-stroke" opacity=".6"/>
    <path d="${d} L${W},${H} L0,${H}Z" fill="${c}" opacity=".12"/>
    <path d="${d}" fill="none" stroke="${c}" stroke-width="2" vector-effect="non-scaling-stroke" stroke-linejoin="round"/></svg>`,
    [{ pts, color: c }], { x0, x1, lo: lo - pad, hi: hi + pad, top: 6, span: H - 12, H, fmt: usd }) + `
    <div class="row small mut" style="margin-top:4px"><span>${esc(day(x0))}</span><span>dashed line = ${usd(start)} start</span><span>now</span></div>`;
}
function paperCard(pp) {  // small summary for the Tonight tab
  if (!pp || !pp.exists) return "";
  const a = pp.account;
  return `<button class="pick papercard" data-tab="bets"><div class="what"><div class="d">Paper account · fake money</div>
    <div class="t num" style="font-size:24px">${usd(a.equity)}</div></div>
    <div class="amt"><b class="num ${tone(a.pnl)}">${Math.abs(a.pnl) < 0.005 ? "Even" : susd(a.pnl)}</b><small>${pp.stats.open} open bet${pp.stats.open === 1 ? "" : "s"}${a.status === "paused" ? " · paused" : ""}</small></div></button>`;
}
function viewBets(d) {
  const pp = d.paper;
  if (!pp || !pp.exists) return `<div class="box hero2"><div class="d">Paper account · fake money</div><div class="eqv num">$100.00</div>
      <p class="mut" style="margin:8px 0 0">The bot will bet a fake $100 exactly as it would on Kalshi: same prices, same fees. Its bets, wins and losses will show up here once it's running.</p></div>`;
  const a = pp.account, st = pp.stats;
  const paused = a.status === "paused", pend = a.pending;
  const stateTxt = pend === "paused" ? "Pausing…" : pend === "running" ? "Starting…" : pend === "reset" ? "Resetting…" : paused ? "Paused" : "Running";
  let h = `<div class="box hero2">
    <div class="row"><span class="d">Paper account</span><span class="row" style="gap:8px;flex:none"><span class="pill ${paused && !pend ? "warn" : pend ? "" : "good"}"><i></i>${stateTxt}</span><button class="btn sm ${paused ? "go" : ""}" id="pauseBtn" ${pend ? "disabled" : ""}>${paused ? "Resume" : "Pause"}</button></span></div>
    <div class="eqv num">${usd(a.equity)}</div>
    <div class="chg ${tone(a.pnl)}">${Math.abs(a.pnl) < 0.005 ? "Even" : susd(a.pnl) + (a.pnl_pct != null ? ` (${a.pnl >= 0 ? "+" : "−"}${Math.abs(a.pnl_pct * 100).toFixed(1)}%)` : "")} <span class="mut">since ${esc(a.created_ms ? new Date(a.created_ms).toLocaleDateString([], { month: "short", day: "numeric" }) : "start")}</span></div>
    ${equityChart(pp.equity, a.start_cash)}
    ${a.activity ? `<div class="hnow"><i class="${paused ? "" : "on"}"></i><div>${esc(a.activity)}<span>${ago(a.updated_ms)}</span></div></div>` : ""}</div>`;
  if (a.halt_reason) h += `<div class="alert warn">${esc(a.halt_reason)}</div>`;
  const wl = st.wins + st.losses;
  h += `<div class="stats strip3">
    <button data-pop="cash"><b class="num">${usd(a.cash)}</b><span>Cash</span></button>
    <button data-pop="open"><b class="num">${usd(a.open_value)}</b><span>Bets, if sold now</span></button>
    <button data-pop="wl"><b class="num">${wl ? `${st.wins}–${st.losses}` : "–"}</b><span>Won–lost</span></button>
    <button data-pop="rate"><b class="num">${st.win_rate != null ? Math.round(st.win_rate * 100) + "%" : "–"}</b><span>Win rate</span></button>
    <button data-pop="roi"><b class="num ${tone(st.roi)}">${pct1(st.roi)}</b><span>Return (ROI)</span></button></div>`;
  const totBet = pp.open.reduce((x, b) => x + betCost(b), 0);
  h += sec("open", "Open bets", pp.open.length, (pp.open.length > 1 ? `<div class="small mut" style="margin:-4px 2px 10px">${usd(totBet)} bet in total</div>` : "") + (pp.open.length ? `<div class="tks">${pp.open.map(ticket).join("")}</div>` : "" || `<div class="empty">No open bets. The bot bets when the model beats Kalshi's price by enough to cover fees.</div>`));
  if ((pp.orders || []).length) h += sec("orders", "Waiting to fill", pp.orders.length, `<div class="small mut" style="margin:-4px 2px 10px">Tap one to see the last 5 games, bet it now, or veto it.</div>` + `<div class="tks">${pp.orders.map(waitTicket).join("")}</div>`);
  if (pp.settled.length) {
    // Settled bets grouped by the calendar day of their game. By default only the two
    // most recent game days (normally today and yesterday) show; "Show all" opens the rest.
    const groups = [];
    for (const b of pp.settled) {
      const k = b.game_day || dkey(b.closed_ms || b.opened_ms || Date.now());
      let g = groups.find((x) => x.k === k);
      if (!g) { g = { k, bets: [] }; groups.push(g); }
      g.bets.push(b);
    }
    groups.sort((a, b) => (a.k < b.k ? 1 : -1));
    const yd = new Date(); yd.setDate(yd.getDate() - 1);
    const shown = S.allSettled ? groups : groups.slice(0, 2);
    const hidden = pp.settled.length - shown.reduce((x, g) => x + g.bets.length, 0);
    const label = (g) => {
      if (g.k === dkey(Date.now())) return "Today";
      if (g.k === dkey(yd.getTime())) return "Yesterday";
      const [y, m, d] = g.k.split("-").map(Number);
      return new Date(y, m - 1, d).toLocaleDateString([], { weekday: "long", month: "short", day: "numeric" });
    };
    h += sec("settled", "Settled", pp.settled.length, shown.map((g) => {
      const net = g.bets.reduce((x, b) => x + (b.pnl || 0), 0);
      const word = net < -0.004 ? "Net loss" : "Net profit";
      return `<div class="dayhead"><b>${esc(label(g))}</b><div class="small ${tone(net)}">${word}: <span class="num">${net < -0.004 ? "−" : ""}${usd(Math.abs(net))}</span></div></div><div class="tks">` + g.bets.map(doneTicket).join("") + `</div>`;
    }).join("") + (S.allSettled || hidden > 0 ? `<div class="toggle"><button id="moreSettled">${S.allSettled ? "Show fewer" : `Show all ${pp.settled.length} (${hidden} older)`}</button></div>` : ""));
  }
  if (st.by_strategy && st.by_strategy.length) h += sec("strategy", "By strategy", null, `<div class="box">${st.by_strategy.map((x) => `<div class="row"><span>${esc(x.label)} <span class="mut small">· ${x.bets} bet${x.bets === 1 ? "" : "s"}, ${x.wins} won</span></span><b class="num ${tone(x.pnl)}">${susd(x.pnl)}</b></div>`).join("")}</div>`);
  if (pp.log.length) h += sec("log", "What the bot is doing", null, `<div class="box log">${pp.log.slice(0, S.allLog ? 60 : 8).map((l) => `<div class="lg ${esc(l.level)}"><i></i><div><div>${esc(l.message)}</div><div class="mut small">${ago(l.ts_ms)}</div></div></div>`).join("")}
    ${pp.log.length > 8 ? `<div class="toggle"><button id="moreLog">${S.allLog ? "Show less" : "Show more"}</button></div>` : ""}</div>`);
  const SL = { game_model: "Game winner model", prop_model: "Player prop model", inprop_model: "In-game prop model" };
  const nice = (v) => typeof v === "number" && v < 1 && v > 0 ? Math.round(v * 1000) / 10 + "%" : Array.isArray(v) ? v.map((x) => SL[x] || x).join(", ") : typeof v === "object" && v ? JSON.stringify(v) : String(v);
  // Plain-English names for the engine's settings; anything new falls back to its key.
  const RL = { kelly_fraction: "Bet size (share of Kelly)", max_bet_frac: "Most on one bet", max_game_frac: "Most on one game",
    max_open_frac: "Most in play at once", daily_loss_limit: "Stop for the day after losing", daily_loss_pct: "Stop for the day after losing",
    min_edge: "Smallest edge it bets", max_edge: "A gap above this skips the player's whole line (likely bad data)", min_price: "Cheapest price it buys",
    max_price: "Priciest price it buys", shrink: "Weight on prop model vs Kalshi", shrink_game: "Weight on game-winner model vs Kalshi", team_gap_alarm: "Skip a team's props when this share are far off", team_gap_level: "\"Far off\" means a gap of at least", team_gap_min_markets: "…once a team has this many props priced", strategies: "Bets on", bet_window: "When it bets",
    order_types: "How orders fill", fees: "Fees", manual_orders: "From the app" };
  const rules = a.settings && typeof a.settings === "object" ? Object.entries(a.settings).map(([k, v]) => `<div class="row small"><span class="mut">${esc(RL[k] || k.replace(/_pct$/, "").replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase()))}</span><span style="text-align:right">${esc(/price/.test(k) && typeof v === "number" ? cents(v) : nice(v))}</span></div>`).join("") : "";
  h += sec("account", "Account", null, `<div class="box">${rules}<div class="row small"><span class="mut">Started with</span><span>${usd(a.start_cash)}</span></div>
    <div class="row" style="margin-top:14px"><span class="small mut">Start over with a fresh $100. History is kept.</span><button class="btn sm danger" id="resetBtn" ${pend ? "disabled" : ""}>${S.confirmReset ? "Tap again to reset" : "Reset"}</button></div></div>`);
  return h;
}
// A Bets-tab section whose title folds it away (remembered on this phone).
function sec(id, title, count, body) {
  const shut = !!S.closed[id];
  return `<h2 class="fold ${shut ? "shut" : ""}" data-sec="${id}"><span>${esc(title)}</span>${count != null ? `<span class="count">${count}</span>` : ""}<i class="caret" aria-hidden="true"></i></h2>${shut ? "" : `<div class="secbody">${body}</div>`}`;
}
const pct1 = (v) => (v == null ? "–" : (v >= 0 ? "+" : "−") + Math.abs(v * 100).toFixed(1) + "%");

// ---------- pop-ups (stat charts, waiting orders) ----------
const RANGES = [["today", "Today"], ["week", "Week"], ["month", "Month"], ["all", "All"]];
function rangeStart(r) {
  const d = new Date(); d.setHours(0, 0, 0, 0);
  if (r === "today") return d.getTime();
  if (r === "week") return d.getTime() - 6 * 86400000;
  if (r === "month") return d.getTime() - 29 * 86400000;
  return 0;
}
// A line chart: series = [{pts: [[t, v]], color}], with an optional dashed reference line.
function lineChart(series, { ref = null, fmt = (v) => v, t0 = null } = {}) {
  const all = series.flatMap((s) => s.pts);
  if (all.length < 2) return `<div class="empty small">Not enough data in this range yet.</div>`;
  const W = 340, H = 150, xs = all.map((p) => p[0]), ys = all.map((p) => p[1]).concat(ref != null ? [ref] : []);
  const x0 = t0 != null ? Math.min(t0, ...xs) : Math.min(...xs), x1 = Math.max(...xs, x0 + 1);
  const lo = Math.min(...ys), hi = Math.max(...ys), pad = (hi - lo) * .12 || Math.abs(hi) * .1 || 1;
  const X = (x) => (x - x0) / (x1 - x0) * W, Y = (y) => 8 + (hi + pad - y) / (hi - lo + 2 * pad) * (H - 16);
  const paths = series.map((s) => {
    const d = s.pts.map((p, i) => `${i ? "L" : "M"}${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join("");
    return `${series.length === 1 ? `<path d="${d} L${X(s.pts[s.pts.length - 1][0]).toFixed(1)},${H} L${X(s.pts[0][0]).toFixed(1)},${H}Z" fill="${s.color}" opacity=".12"/>` : ""}
      <path d="${d}" fill="none" stroke="${s.color}" stroke-width="2" vector-effect="non-scaling-stroke" stroke-linejoin="round"/>`;
  }).join("");
  const refl = ref != null ? `<line x1="0" x2="${W}" y1="${Y(ref)}" y2="${Y(ref)}" stroke="var(--mut)" stroke-dasharray="3 4" stroke-width="1" vector-effect="non-scaling-stroke" opacity=".7"/>` : "";
  const span = x1 - x0, lab = (t) => span < 2 * 86400000 ? time(t) : new Date(t).toLocaleDateString([], { month: "short", day: "numeric" });
  return `${scrubWrap(`<svg class="eq popchart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">${refl}${paths}</svg>`,
    series, { x0, x1, lo: lo - pad, hi: hi + pad, top: 8, span: H - 16, H, fmt })}
    <div class="row small mut" style="margin-top:4px"><span>${esc(lab(x0))}</span><span>high ${esc(fmt(hi))} · low ${esc(fmt(lo))}</span><span>${esc(lab(x1))}</span></div>`;
}
// Wins (green) and losses (red) side by side for each day.
function dayBars(closed) {
  const days = [];
  for (const c of closed) {
    if (!c[1]) continue;
    const k = dkey(c[0]); let d = days.find((x) => x.k === k);
    if (!d) { d = { k, w: 0, l: 0 }; days.push(d); }
    if (c[1] > 0) d.w += 1; else d.l += 1;
  }
  if (!days.length) return `<div class="empty small">No settled bets in this range.</div>`;
  const show = days.slice(-14), top = Math.max(1, ...show.map((d) => Math.max(d.w, d.l))), H = 110;
  return `<div class="wlbars">${show.map((d) => { const [, m, dd] = d.k.split("-").map(Number);
    return `<div class="wlday"><div class="wlcols" style="height:${H}px"><i class="good" style="height:${d.w / top * H}px"></i><i class="bad" style="height:${d.l / top * H}px"></i></div>
      <b class="num">${d.w}–${d.l}</b><span>${m}/${dd}</span></div>`; }).join("")}</div>`;
}
function statPop(kind, pp) {
  const r = S.popRange, from = rangeStart(r), a = pp.account, now = Date.now();
  const inR = (t) => t >= from;
  const closed = (pp.closed || []).filter((c) => inR(c[0]));
  const eqs = (r === "today" ? pp.series.day : pp.series.all).filter((p) => inR(p[0]));
  const cum = (rows, f) => { let acc = 0; return rows.map((c) => { acc = f(acc, c); return [c[0], acc]; }); };
  let title, big, sub = "", chart;
  const wins = closed.filter((c) => c[1] > 0).length, losses = closed.filter((c) => c[1] < 0).length;
  const staked = closed.reduce((x, c) => x + c[3], 0), pnl = closed.reduce((x, c) => x + c[2], 0);
  if (kind === "cash" || kind === "open") {
    const i = kind === "cash" ? 1 : 2;
    title = kind === "cash" ? "Cash" : "Bets, if sold now";
    big = usd(kind === "cash" ? a.cash : a.open_value);
    sub = kind === "cash" ? "Money not tied up in bets. Waiting bids hold some of it." : "What the open bets would sell for right now (at the best bid).";
    chart = lineChart([{ pts: eqs.map((p) => [p[0], p[i]]), color: "var(--good)" }], { fmt: usd, t0: r === "all" ? null : from });
  } else if (kind === "wl") {
    title = "Won–lost"; big = `${wins}–${losses}`;
    sub = `${closed.length} bet${closed.length === 1 ? "" : "s"} settled in this range, by game day. Green is wins, red is losses.`;
    chart = dayBars(closed);
  } else if (kind === "rate") {
    title = "Win rate"; big = wins + losses ? Math.round(wins / (wins + losses) * 100) + "%" : "–";
    sub = "Share of settled bets that won, as it built up over this range. The dashed line is 50%.";
    let w = 0, n = 0; const pts = [];
    for (const c of closed) { if (c[1] === 0) continue; n += 1; w += c[1] > 0; pts.push([c[0], w / n * 100]); }
    chart = lineChart([{ pts, color: "var(--good)" }], { ref: 50, fmt: (v) => Math.round(v) + "%" });
  } else if (kind === "roi") {
    title = "Return (ROI)"; big = staked ? pct1(pnl / staked) : "–";
    sub = `Profit ÷ money bet on settled bets: ${susd(pnl)} on ${usd(staked)} in this range. Dashed line is break-even.`;
    let p = 0, st = 0; const pts = [];
    for (const c of closed) { p += c[2]; st += c[3]; if (st > 0) pts.push([c[0], p / st * 100]); }
    chart = lineChart([{ pts, color: pnl >= 0 ? "var(--good)" : "var(--bad)" }], { ref: 0, fmt: (v) => (v >= 0 ? "+" : "−") + Math.abs(v).toFixed(1) + "%" });
  } else {
    const fe = (pp.fee_events || []).filter((f) => inR(f[0])), tot = fe.reduce((x, f) => x + f[1], 0);
    title = "Kalshi fees"; big = usd(r === "all" ? a.fees_paid : tot);
    sub = "Fees Kalshi would have charged on the bot's buys, added up over this range. Props have no fee on resting bids.";
    chart = lineChart([{ pts: [[from || (fe[0] || [now])[0], 0], ...cum(fe, (x, f) => x + f[1])], color: "var(--warn)" }], { fmt: usd, t0: r === "all" ? null : from });
  }
  return `<div class="pophead"><div><div class="d">${esc(title)}</div><div class="popbig num">${esc(big)}</div></div><button class="x" data-popclose aria-label="Close">×</button></div>
    <div class="seg">${RANGES.map(([k, l]) => `<button data-range="${k}" class="${k === r ? "on" : ""}">${l}</button>`).join("")}</div>
    ${chart}<p class="small mut" style="margin:10px 0 0">${esc(sub)}</p>`;
}
// The last 5 games as bars against the line, coloured by whether each would have won for this bet's side.
function lastFive(o) {
  const h = o.hist || {}, gs = h.games || [], no = (o.side || "yes") === "no", line = h.line;
  if (!gs.length) return `<div class="empty small">No recent games on file for this one yet.</div>`;
  const game = h.kind === "game", dbl = /double/.test(h.stat || "");
  const need = game ? 0 : dbl ? (h.stat === "triple_double" ? 3 : 2) : line;
  const hit = (v) => game ? v > 0 : need == null ? null : v >= need;
  const vals = gs.map((g) => g.value), top = Math.max(...vals, need || 0, 1), bot = Math.min(0, ...vals);
  const H = 120, sc = (v) => (v - bot) / (top - bot || 1) * H;
  const bars = gs.map((g) => {
    const won = hit(g.value), good = won == null ? null : no ? !won : won;
    const hgt = Math.max(4, Math.abs(sc(g.value) - sc(0)));
    const [, m, dd] = g.date.split("-").map(Number);
    return `<div class="l5b"><div class="l5col"><i class="${good == null ? "" : good ? "good" : "bad"}${g.value < 0 ? " neg" : ""}" style="height:${hgt}px;bottom:${g.value < 0 ? sc(g.value) : sc(0)}px"></i></div>
      <b class="num">${game ? (g.value > 0 ? "W " : "L ") + Math.abs(g.value) : Math.round(g.value * 10) / 10}</b><span>${esc(g.opp || "")}</span><span>${m}/${dd}</span></div>`;
  }).join("");
  const refY = need != null ? sc(game ? 0 : need) : null;
  const avg = vals.reduce((x, v) => x + v, 0) / vals.length;
  const lineTxt = game ? "" : dbl ? "" : `${no ? "Under " : ""}${line}${no ? "" : "+"}`;
  return `<div class="l5"><div class="l5bars">${refY != null && !game ? `<em class="l5ref" style="top:${H - refY}px"><span>${esc(String(line))}</span></em>` : ""}${game ? `<em class="l5ref zero" style="top:${H - sc(0)}px"></em>` : ""}${bars}</div>
    <div class="small mut" style="text-align:center;margin-top:8px"><b class="num" style="color:var(--ink)">${game ? (avg >= 0 ? "+" : "−") + Math.abs(avg).toFixed(1) : (Math.round(avg * 10) / 10)}</b> ${game ? "avg margin" : "avg"} last ${gs.length}${lineTxt ? ` · bet needs ${esc(lineTxt)} ${esc(h.label || "")}` : ""}${game ? ` · bet needs ${no ? "a loss" : "a win"}` : ""}</div></div>`;
}
function orderPop(o, pp) {
  const can = pp.account.settings && pp.account.settings.manual_orders;
  const left = o.left || 0, cost = o.cost_now, ask = o.ask_now;
  const busy = o.pending ? `<div class="alert">${o.pending === "take" ? "Betting it now…" : "Vetoing…"} The bot does this on its next check (within about 20 seconds).</div>` : "";
  const take = ask != null && cost != null
    ? `<button class="btn go" data-cmd="take" ${o.pending ? "disabled" : ""}>Bet now · ${left} at ${cents(ask)} = ${usd(cost)}</button>`
    : `<button class="btn" disabled>Nobody is selling this on Kalshi right now</button>`;
  return `<div class="pophead"><div style="display:flex;gap:12px;align-items:center">${betPic(o, 48)}<div><div class="t" style="font-weight:700;font-size:17px">${esc(betTitle(o))}</div>
      <div class="d small mut">${esc(o.game_label || "")}${o.tip_ms ? ` · ${esc(time(o.tip_ms))}` : ""}</div></div></div><button class="x" data-popclose aria-label="Close">×</button></div>
    <div class="d small mut" style="margin:2px 0 10px">Last ${(o.hist && o.hist.games || []).length || 5} games</div>
    ${lastFive(o)}
    <div class="box" style="margin:14px 0 10px"><div class="row small"><span class="mut">Waiting to buy</span><span>${left} at ${cents(o.price)} (${usd(o.reserved)})</span></div>
      <div class="row small"><span class="mut">Buy now instead</span><span>${ask != null ? `${cents(ask)} each, ${usd(cost)} with Kalshi's fee` : "no offers"}</span></div></div>
    ${busy}${can ? `<div class="popbtns">${take}
      <button class="btn danger" data-cmd="veto" ${o.pending ? "disabled" : ""}>${S.confirmVeto ? "Tap again to veto for good" : "Veto"}</button></div>
      <p class="small mut" style="margin:8px 0 0">Veto cancels this bid, and the bot will never bet this market again.</p>`
      : `<p class="small mut">Bet now and Veto turn on once the bot's next update is live (tonight, after the games).</p>`}`;
}
// Tap an open bet: what it's worth now, and a Cash out button (sell at Kalshi's bid).
function betPop(b, pp) {
  const can = pp.account.settings && pp.account.settings.cash_out;
  const cost = betCost(b), sn = b.sell_now, n = b.count || 0;
  const busy = b.pending === "sell" ? `<div class="alert">Cashing out… The bot does this on its next check (within about 20 seconds).</div>` : "";
  const part = sn && sn.count < n ? `<p class="small mut" style="margin:6px 0 0">Only ${sn.count} of ${n} can sell near the best bid right now; the rest would stay open.</p>` : "";
  const btn = !sn ? `<button class="btn" disabled>Nobody is bidding for this on Kalshi right now</button>`
    : `<button class="btn ${sn.pnl >= 0 ? "go" : "danger"}" data-cmd="sell" ${b.pending ? "disabled" : ""}>${S.confirmVeto ? `Tap again to cash out for ${usd(sn.net)}` : `Cash out · ${usd(sn.net)} (${susd(sn.pnl)})`}</button>`;
  return `<div class="pophead"><div style="display:flex;gap:12px;align-items:center">${betPic(b, 48)}<div><div class="t" style="font-weight:700;font-size:17px">${esc(betTitle(b))}</div>
      <div class="d small mut">${esc(b.game_label || "")}${b.game_state === "pre" && b.tip_ms ? ` · ${esc(time(b.tip_ms))}` : ""}</div></div></div><button class="x" data-popclose aria-label="Close">×</button></div>
    ${tracker(b)}
    <div class="box" style="margin:12px 0 10px">
      <div class="row small"><span class="mut">Bet</span><span>${usd(cost)} · ${n} at ${cents(b.avg_price)}</span></div>
      <div class="row small"><span class="mut">If it hits</span><span>${usd(n)} (${susd(n - cost)})</span></div>
      <div class="row small"><span class="mut">Cash out now</span><span>${sn ? `${usd(sn.net)} (${susd(sn.pnl)}) · ${sn.count} at ${cents(sn.price)}, after ${usd(sn.fee)} fee` : "no bids"}</span></div>
      ${b.hold_value != null ? `<div class="row small"><span class="mut">Holding is worth</span><span>about ${usd(b.hold_value)} at Kalshi's mid price</span></div>` : ""}
    </div>
    <p class="small mut" style="margin:0 0 12px">Cashing out sells below what Kalshi itself thinks the bet is worth. Our study of every NBA market since October found that cashing out early lost money on average compared with holding. It's best saved for when the reason for the bet is gone, like bad injury news.</p>
    ${busy}${can ? `<div class="popbtns">${btn}${b.game_key ? `<button class="btn" data-popgame="${esc(b.game_key)}">Open the game</button>` : ""}</div>${part}
      <p class="small mut" style="margin:8px 0 0">After a cash out, the bot won't bet this market again.</p>`
      : `<p class="small mut">Cash out turns on once the bot's next update is live (tonight, after the games).</p>${b.game_key ? `<div class="popbtns"><button class="btn" data-popgame="${esc(b.game_key)}">Open the game</button></div>` : ""}`}`;
}
function openPop(kind, key) {
  if (!S.pop && !S.sheet) { try { history.pushState({ pop: 1 }, ""); } catch {} }
  S.pop = { kind, key }; S.confirmVeto = false; renderPop();
}
function closePop(viaHistory) {
  S.pop = null; S.confirmVeto = false; renderPop();
  if (!viaHistory && history.state && history.state.pop) { try { history.back(); } catch {} }
}
window.addEventListener("popstate", () => { if (S.pop) closePop(true); });
function renderPop() {
  if (S.scrubbing) { S.needRender = true; return; }
  let el = document.getElementById("pop");
  if (!S.pop || !S.d || !S.d.paper || !S.d.paper.exists) { if (el) el.remove(); document.body.classList.toggle("noscroll", !!S.sheet); return; }
  const pp = S.d.paper;
  let html;
  if (S.pop.kind === "pos") {
    const b = (pp.open || []).find((x) => String(x.id) === String(S.pop.key));
    html = b ? betPop(b, pp) : `<div class="pophead"><div class="t">This bet is no longer open</div><button class="x" data-popclose aria-label="Close">×</button></div><p class="mut small">It settled or was cashed out. Check Settled and the bot's log.</p>`;
  } else if (S.pop.kind === "order") {
    const o = (pp.orders || []).find((x) => String(x.id) === String(S.pop.key));
    html = o ? orderPop(o, pp) : `<div class="pophead"><div class="t">This bid is no longer waiting</div><button class="x" data-popclose aria-label="Close">×</button></div><p class="mut small">It filled, was bet, vetoed, or pulled. Check Open bets and the bot's log.</p>`;
  } else html = statPop(S.pop.kind, pp);
  if (!el) { el = document.createElement("div"); el.id = "pop"; el.className = "pop"; document.body.appendChild(el); }
  el.innerHTML = `<div class="popcard" role="dialog" aria-modal="true">${html}</div>`;
  document.body.classList.add("noscroll");
}
async function orderCmd(action, id) {
  try {
    const r = await fetch("/api/paper", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(action === "sell" ? { action, position_id: id } : { action, order_id: id }) });
    if (r.status === 401) { location.replace("/"); return; }
    if (!r.ok) throw new Error("HTTP " + r.status);
    const o = S.d && S.d.paper && [...(S.d.paper.orders || []), ...(S.d.paper.open || [])].find((x) => String(x.id) === String(id) && (action === "sell") === (x.avg_price != null)); if (o) o.pending = action;
  } catch (e) { S.err = "couldn't send: " + (e.message || e); }
  S.confirmVeto = false; renderPop(); render(); setTimeout(load, 1500);
}
async function paperAction(action) {
  try {
    const r = await fetch("/api/paper", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action, start_cash: 100 }) });
    if (r.status === 401) { location.replace("/"); return; }
    if (!r.ok) throw new Error("HTTP " + r.status);
  } catch (e) { S.err = "couldn't send: " + (e.message || e); }
  load();
}

// ---------- sheets ----------
// Team colours that would vanish on the current background fall back to mint.
function chartColor(c) {
  const m = /^#?([0-9a-f]{6})$/i.exec(c || ""); if (!m) return "#3ee0a1";
  const n = parseInt(m[1], 16), lum = (0.2126 * (n >> 16) + 0.7152 * ((n >> 8) & 255) + 0.0722 * (n & 255)) / 255;
  const dark = matchMedia("(prefers-color-scheme: dark)").matches;
  return (dark ? lum < .35 : lum > .8) ? (dark ? "#3ee0a1" : "#0a9f6a") : "#" + m[1];
}
async function drawChart(svg, ticker, color) {
  try {
    if (!ticker) return;
    const c = S.hist[ticker];
    const pts = c && Date.now() - c.at < 60000 ? c.pts : await (await fetch(`/api/history?ticker=${encodeURIComponent(ticker)}&hours=24`, { cache: "no-store" })).json();
    S.hist[ticker] = { at: c && c.pts === pts ? c.at : Date.now(), pts };
    if (!svg.isConnected) return;
    if (pts.length < 2) { svg.parentElement.outerHTML = `<div class="small mut" style="margin-top:8px">Price chart appears once there's a few hours of prices.</div>`; return; }
    const W = svg.clientWidth || 320, H = svg.clientHeight || 130;
    const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
    const x0 = Math.min(...xs), x1 = Math.max(...xs), lo = Math.min(...ys) - .03, hi = Math.max(...ys) + .03;
    const X = (x) => 4 + (x - x0) / (x1 - x0 || 1) * (W - 52), Y = (y) => 8 + (hi - y) / (hi - lo || 1) * (H - 28);
    const d = pts.map((p, i) => `${i ? "L" : "M"}${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join("");
    const end = pts[pts.length - 1];
    svg.innerHTML = `<path d="${d} L${X(end[0])},${H - 20} L4,${H - 20}Z" fill="${color}" opacity=".18"/><path d="${d}" fill="none" stroke="${color}" stroke-width="2.5"/>
      <circle cx="${X(end[0])}" cy="${Y(end[1])}" r="4" fill="${color}"/><text x="${W - 2}" y="${Y(end[1]) + 5}" text-anchor="end" fill="currentColor" font-size="14" font-weight="700">${pc(end[1])}</text>
      <text x="4" y="${H - 4}" fill="#93a0b6" font-size="12">${esc(time(x0))}</text><text x="${W - 48}" y="${H - 4}" text-anchor="end" fill="#93a0b6" font-size="12">now</text>`;
  } catch { /* leave empty */ }
}
function playTitle(p) {
  const d = p.description || "";
  const m = d.match(/makes (?:a |an )?(.*?)(?: \(|\.|$)/i);
  if (/made$/.test(p.event_type) && m) return m[1].replace(/^./, (c) => c.toUpperCase());
  if (p.event_type === "rebound") return /offensive/i.test(d) ? "Offensive rebound" : "Defensive rebound";
  if (/block/i.test(d)) return "Block";
  if (/steal|stolen/i.test(d)) return "Steal";
  return d.replace(/\.$/, "");
}
const POINTS = { twopointmade: 2, threepointmade: 3, freethrowmade: 1 };
const notable = (p) => POINTS[p.event_type] || /block|stolen|steal/i.test(p.description || "");
function playsTab(g, det) {
  if (!det.plays.length) return `<div class="empty">${g.state === "pre" ? "Plays show up here once the game tips off." : "No play-by-play for this game."}</div>`;
  const byId = {}; Object.values(det.box).flat().forEach((p) => byId[p.player_id] = p);
  // running points and assists per player, oldest first
  const run = {}, ast = {};
  const asc = [...det.plays].reverse().map((p) => {
    const r = { ...p };
    if (p.player_id && POINTS[p.event_type]) { run[p.player_id] = (run[p.player_id] || 0) + POINTS[p.event_type]; r.pts = run[p.player_id]; }
    const am = (p.description || "").match(/\((.*?) assists\)/);
    if (am) { ast[am[1]] = (ast[am[1]] || 0) + 1; r.astBy = am[1]; r.ast = ast[am[1]]; }
    return r;
  });
  const teams = { [g.away.team.code]: g.away.team, [g.home.team.code]: g.home.team };
  let h = `<div class="toggle"><button id="allPlays">${S.allPlays ? "Show highlights only" : "Show every play"}</button></div>`, per = null;
  for (const p of asc.reverse()) {
    if (p.period !== per) {
      const s = `${p.away_score ?? ""}-${p.home_score ?? ""}`;
      h += `<div class="period">${per === null && g.state === "final" ? "Final" : p.period > 4 ? "Overtime" : ["", "1st", "2nd", "3rd", "4th"][p.period] + " quarter"} · ${esc(s)}</div>`;
      per = p.period;
    }
    if (!S.allPlays && !notable(p)) continue;
    const pl = byId[p.player_id], team = teams[p.team];
    const pic = pl ? photo({ ...pl, team, photo: pl.photo, initials: pl.initials }, 52) : team ? logo(team, 52) : "";
    h += `<div class="play${notable(p) ? "" : " minor"}">${pic}<div style="flex:1">
      <div class="meta">${logo(g.away.team, 18)}<b>${esc(p.away_score)}-${esc(p.home_score)}</b>${logo(g.home.team, 18)}<span>Q${esc(p.period)} ${esc(p.clock)}</span></div>
      <div class="what">${esc(playTitle(p))}</div>
      ${pl ? `<div class="by">${esc(pl.player_name)}${p.pts ? ` <span>· ${p.pts} pt</span>` : ""}</div>` : p.player ? `<div class="by">${esc(p.player)}</div>` : ""}
      ${p.astBy ? `<div class="by"><span>${esc(p.astBy)} · ${p.ast} ast</span></div>` : ""}</div></div>`;
  }
  return h;
}
function boxTab(team, det) {
  const ps = det.box[team.code] || [], t = det.totals[team.code];
  if (!ps.length) return `<div class="empty">Box score appears once the game starts.</div>`;
  const pct = (a, b) => b ? Math.round(100 * a / b) + "%" : "–";
  const cell = (v, k, cls = "") => `<div><div class="v ${cls}${String(v).includes("/") ? " frac" : ""}">${esc(v)}</div><div class="k">${k}</div></div>`;
  let h = `<div class="teamrow">${logo(team, 52)}<div style="flex:1"><div class="bxname">${esc(team.name)}</div><div class="statgrid">
    ${cell(t.points, "PTS")}${cell(t.rebounds, "REB")}${cell(t.assists, "AST")}${cell(t.turnovers, "TO")}${cell(`${t.fgm}/${t.fga}`, "FG " + pct(t.fgm, t.fga))}${cell(`${t.threes}/${t.threes_att}`, "3PT " + pct(t.threes, t.threes_att))}</div></div></div>`;
  for (const p of ps) {
    const dnp = !p.minutes;
    h += `<div class="teamrow${dnp ? " dnp" : ""}">${photo({ ...p, team }, 52)}<div style="flex:1">
      <div class="bxname">${esc(p.player_name)}${p.starter ? `<span class="sbadge">S</span>` : ""}${dnp ? " <span>· did not play</span>" : ""}</div>
      ${dnp ? "" : `<div class="statgrid">${cell(p.minutes, "MIN")}${cell(p.points, "PTS")}${cell(p.rebounds, "REB")}${cell(p.assists, "AST")}${cell(p.steals, "STL")}${cell(p.blocks, "BLK")}
        ${cell(`${p.fgm}/${p.fga}`, "FG")}${cell(`${p.threes}/${p.threes_att}`, "3PT")}${cell(p.turnovers, "TO")}${cell(p.fouls, "PF")}</div>`}</div></div>`;
  }
  return h;
}
function oddsTab(g) {
  const a = g.away, h = g.home;
  const row = (s) => `<div class="row">${logo(s.team, 26)}<span style="flex:1">${esc(s.team.name)}</span><span>${s.model != null ? `Model <b>${pc(s.model)}</b> · ` : ""}Kalshi <b>${pc(s.chance)}</b></span></div>`;
  return `${g.state === "pre" || g.state === "live" ? `<div class="box"><div class="row"><b>Chance to win</b><span class="mut small">${h.model != null ? "Model vs Kalshi" : "Kalshi price"}</span></div>${row(h)}${row(a)}
      <div class="fig"><svg id="chart"></svg></div><div class="small mut">${esc(h.team.name)} win chance on Kalshi</div></div>` : `<div class="empty">Betting on this game is closed.</div>`}
    ${g.spread || g.total ? `<div class="box"><b>Margin and total</b>
      ${g.spread ? `<div class="row"><span>${esc(g.spread.text)}</span><b>${pc(g.spread.chance)}</b></div>` : ""}
      ${g.total ? `<div class="row"><span>${esc(g.total.text)}</span><b>${pc(g.total.chance)}</b></div>` : ""}
      ${g.model_total != null ? `<div class="row mut"><span>Model projects</span><span>${Number(g.model_total).toFixed(1)} total points</span></div>` : ""}</div>` : ""}`;
}
function gameSheet(key) {
  const g = S.d.games.find((x) => x.key === key); if (!g) return "";
  const a = g.away, h = g.home, sc = g.score, det = S.detail && S.detail.key === key ? S.detail : null;
  const strip = dayGames(dkey(g.tip_ms || Date.now())).map((x) => {
    const st = x.state === "live" ? `<span class="live-s">${qtr(x)} ${esc(x.clock || "")}</span>` : x.state === "final" ? "Final" : x.state === "off" ? "Postponed" : esc(time(x.tip_ms));
    const mid = x.state === "pre" || x.state === "off" ? "vs" : `${x.score.away ?? 0}-${x.score.home ?? 0}`;
    return `<button data-game="${esc(x.key)}" class="${x.key === key ? "on" : ""}"><div class="s">${st}</div><div class="sc">${logo(x.away.team, 22)}${esc(mid)}${logo(x.home.team, 22)}</div></button>`;
  }).join("");
  const live = g.state === "live" || g.state === "final";
  const lostA = g.state === "final" && sc.away < sc.home, lostH = g.state === "final" && sc.home < sc.away;
  const mid = g.state === "live" ? `<span class="live">LIVE</span><b>${qtr(g)} · ${esc(g.clock || "")}</b>` : g.state === "final" ? `<b>Final</b>${esc(new Date(g.tip_ms).toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" }))}` : g.state === "off" ? `<b>Postponed</b>${esc(day(g.tip_ms))}` : `<b>${esc(time(g.tip_ms))}</b>${esc(day(g.tip_ms))}`;
  const pts = (s, k, lost) => `<div><div class="pts num${lost ? " lost" : ""}${live ? "" : " pct"}">${live ? esc(sc[k] ?? 0) : pc(s.chance)}</div><span class="tn">${esc(s.team.name)}</span></div>`;
  const tabs = [["plays", "Plays"], ["props", "Props"], ["odds", "Odds"], [a.team.code, a.team.code], [h.team.code, h.team.code]];
  let body;
  if (S.gtab === "props") {
    const props = S.d.props.filter((p) => p.game_key === key);
    body = `<div class="chips" style="margin-top:8px">${STATS.map(([k, l]) => `<button data-stat="${k}" class="${S.stat === k ? "on" : ""}">${l}</button>`).join("")}</div>${playerCards(props, S.stat, 60)}`;
  } else if (S.gtab === "odds") body = oddsTab(g);
  else if (!det) body = `<div class="empty">Loading…</div>`;
  else if (S.gtab === "plays") body = playsTab(g, det);
  else body = boxTab(S.gtab === a.team.code ? a.team : h.team, det);
  const news = S.gtab === "plays" ? S.d.news.filter((n) => [a.team.code, h.team.code].includes(n.team)).slice(0, 2) : [];
  return `<div class="strip">${strip}</div>
    <div class="board" style="--ca:${esc(a.team.color || "#334155")};--ch:${esc(h.team.color || "#334155")}">${logo(a.team, 48)}${pts(a, "away", lostA)}<div class="mid">${mid}</div>${pts(h, "home", lostH)}${logo(h.team, 48)}</div>
    ${myBets(key)}
    <div class="tabs2">${tabs.map(([k, l]) => `<button data-gtab="${esc(k)}" class="${S.gtab === k ? "on" : ""}">${esc(l)}</button>`).join("")}</div>
    ${g.state === "pre" && news.length ? news.map(newsCard).join("") : ""}${body}`;
}
// The paper bot's bets on one game (game lines and that game's player props).
function myBets(key) {
  const pp = S.d.paper && S.d.paper.exists ? S.d.paper : null;
  if (!pp) return "";
  const open = (pp.open || []).filter((b) => b.game_key === key), wait = (pp.orders || []).filter((o) => o.game_key === key);
  const done = (pp.settled || []).filter((b) => b.game_key === key);
  if (!open.length && !wait.length && !done.length) return "";
  const n = open.length + wait.length, pnl = done.reduce((x, b) => x + (b.pnl || 0), 0);
  return `<div class="mybets"><h2>Your bets on this game ${n ? `<span class="count">${n}</span>` : ""}</h2>
    <div class="tks">${open.map(ticket).join("")}${wait.map(waitTicket).join("")}${done.map(doneTicket).join("")}</div>
    ${done.length > 1 ? `<div class="small mut" style="margin:-2px 2px 6px">Settled on this game: <b class="${tone(pnl)}">${susd(pnl)}</b></div>` : ""}</div>`;
}
async function loadDetail(key) {
  try {
    const r = await fetch(`/api/game?key=${encodeURIComponent(key)}`, { cache: "no-store" });
    if (r.ok && S.openGame === key) { S.detail = await r.json(); renderSheet(); }
  } catch { /* keep what we have */ }
}
function srcName(s) { return { kalshi: "Kalshi", espn: "ESPN", nba_injury_report: "NBA injury report" }[s] || String(s || "").replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase()); }
function systemSheet() {
  const hl = S.d.health, lg = hl.logger, st = hl.storage, g = st.growth;
  const feeds = (hl.live_feed || []).map((f) => `<div class="row"><span class="mut">${esc(srcName(f.source))}</span><span style="color:${f.last_error && (!f.last_ok_ms || f.last_error_ms > f.last_ok_ms) ? "var(--bad)" : "var(--good)"}">${f.last_ok_ms ? "OK · " + ago(f.last_ok_ms) : "waiting"}</span></div>`).join("");
  const news = (hl.news_sources || []).map((s) => `<div class="row"><span class="mut">${esc(srcName(s.source))}</span><span style="color:${s.last_error && (!s.last_ok_ms || (s.last_error_ms || 0) > s.last_ok_ms) ? "var(--bad)" : "var(--good)"}">${s.last_ok_ms ? ago(s.last_ok_ms) : "waiting"}</span></div>`).join("");
  const pp = hl.prop_prices || {}, pa = S.d.paper && S.d.paper.exists ? S.d.paper.account : null;
  return `<h1 style="margin:6px 0 14px">System</h1>
    ${hl.alerts.map((a) => `<div class="alert ${a.level}">${esc(a.text)}</div>`).join("")}
    <div class="box"><div class="row"><b>Price logger</b><span style="color:${lg.heartbeat_age_s != null && lg.heartbeat_age_s < 90 ? "var(--good)" : "var(--bad)"}">${lg.heartbeat_age_s != null && lg.heartbeat_age_s < 90 ? "Running" : "Not responding"}</span></div>
      <div class="row"><span class="mut">Markets watched</span><span>${lg.tracked_markets ?? "–"}</span></div>
      <div class="row"><span class="mut">Last price update</span><span>${ago(lg.last_event_ms)}</span></div>
      <div class="row"><span class="mut">Prop prices</span><span>${pp.markets || 0} lines · ${ago(pp.last_ok_ms)}</span></div></div>
    <div class="box"><b>Live scores feed</b>${feeds || `<div class="row mut small"><span>Starts 20 minutes before the first tip.</span></div>`}</div>
    <div class="box"><div class="row"><b>Storage</b><span>${gb(st.disk_used_bytes)} of ${gb(st.disk_total_bytes)}</span></div><div class="disk"><i style="width:${Math.min(100, st.disk_used_pct)}%;background:${st.disk_used_pct > 85 ? "var(--bad)" : st.disk_used_pct > 70 ? "var(--warn)" : "var(--good)"}"></i></div>
      <div class="row"><span class="mut">Fills up in</span><span>${st.days_until_full != null ? (st.days_until_full > 365 ? "over a year" : st.days_until_full + " days") : st.daily_growth && st.daily_growth.basis === "after_cleanup" ? "not filling" : "known after 2 nightly cleanups"}</span></div>
      ${st.daily_growth ? `<div class="row"><span class="mut">${st.daily_growth.basis === "after_cleanup" ? "Net a day, after cleanup" : "Written a day, before cleanup"}</span><span>${st.daily_growth.bytes_per_day >= 0 ? "+" : "−"}${gb(Math.abs(st.daily_growth.bytes_per_day))}</span></div>` : ""}
      ${g ? `<div class="row"><span class="mut">Growing now</span><span>${(g.bytes_per_hour / 1048576).toFixed(0)} MB an hour</span></div>` : ""}
      ${(() => { const a = st.archive, r = a && a.last_run; if (!a) return "";
        const when = r ? ago(r.finished_ms || r.started_ms) : "";
        const txt = !r ? "not run yet · 4:15 AM" : r.error ? `<span style="color:var(--bad)">failed ${when}</span>` : `${when} · ${(r.rows_pruned / 1e6).toFixed(1)}M rows moved`;
        return `<div class="row"><span class="mut">Nightly cleanup</span><span>${txt}</span></div>` + (a.files ? `<div class="row"><span class="mut">Archived</span><span>${gb(a.bytes)} compressed</span></div>` : ""); })()}</div>
    ${news ? `<div class="box"><b>News sources</b>${news}</div>` : ""}
    ${hl.kalshi_key_expires_ms ? `<div class="box"><div class="row"><b>Kalshi location check</b><span>Renew by ${new Date(hl.kalshi_key_expires_ms).toLocaleDateString([], { month: "short", day: "numeric" })}</span></div></div>` : ""}
    <div class="box"><div class="row"><b>Paper betting bot</b>${(() => { const stale = pa && pa.status !== "paused" && pa.updated_ms && Date.now() - pa.updated_ms > 10 * 60e3;
        return `<span style="color:${!pa ? "var(--mut)" : stale ? "var(--bad)" : pa.status === "paused" ? "var(--warn)" : "var(--good)"}">${!pa ? "Not started" : stale ? "Not responding" : pa.status === "paused" ? "Paused" : "Running"}</span>`; })()}</div>
      ${pa ? `<div class="row"><span class="mut">Last update</span><span>${ago(pa.updated_ms)}</span></div>` : ""}
      <p class="mut small" style="margin:8px 0 0">Bets fake money only. The Kalshi key is read-only, so nothing real can be bet.</p></div>
    <div class="box"><div class="row"><b>This phone</b><button class="btn" id="lockNow" style="width:auto;padding:8px 16px">Lock app</button></div>
      <p class="mut small" style="margin:8px 0 0">Signs this phone out. You'll need your PIN to get back in.</p></div>`;
}
function openSheet(kind, key, noPush) {
  if (kind === "game" && key !== S.openGame) { S.detail = null; S.gtab = S.gtab === "props" || S.gtab === "odds" ? S.gtab : "plays"; S.stripScrolled = false; loadDetail(key); }
  // One history entry per open sheet, so the phone's back gesture closes it.
  if (!S.sheet && !noPush) { try { history.pushState({ sheet: 1 }, ""); } catch {} }
  S.sheet = kind; S.openGame = key || null;
  const el = document.getElementById("sheet");
  el.hidden = false; el.scrollTop = 0; document.body.classList.add("noscroll");
  renderSheet();
}
function closeSheet(viaHistory) {
  S.sheet = null; S.openGame = null; S.stripScrolled = false;
  document.getElementById("sheet").hidden = true; document.body.classList.remove("noscroll");
  if (!viaHistory && history.state && history.state.sheet) { try { history.back(); } catch {} }
}
window.addEventListener("popstate", () => { if (S.sheet) closeSheet(true); });
function renderSheet() {
  const el = document.getElementById("sheet");
  if (!S.sheet || !S.d) { el.hidden = true; return; }
  const y = el.scrollTop;
  el.innerHTML = `<div class="bar"><button class="back" id="close"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m15 18-6-6 6-6"/></svg>Back</button></div><div class="wrap">${S.sheet === "game" ? gameSheet(S.openGame) : systemSheet()}</div>`;
  fitBars(); el.scrollTop = y;
  const on = el.querySelector(".strip .on"); if (on && !S.stripScrolled) { on.scrollIntoView({ inline: "center", block: "nearest" }); S.stripScrolled = true; }
  document.getElementById("close").onclick = () => closeSheet(false);
  const lk = document.getElementById("lockNow");
  if (lk) lk.onclick = () => fetch("/api/logout", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }).finally(() => location.replace("/"));
  const ap = document.getElementById("allPlays"); if (ap) ap.onclick = () => { S.allPlays = !S.allPlays; renderSheet(); };
  const svg = document.getElementById("chart");
  if (svg) { const g = S.d.games.find((x) => x.key === S.openGame); if (g) drawChart(svg, g.home.ticker, chartColor(g.home.team.color)); }
}

// ---------- render ----------
const VIEWS = { today: viewToday, games: viewGames, players: viewPlayers, bets: viewBets, news: viewNews };
const TITLES = { today: "Tonight", games: "Games", players: "Players", bets: "Bets", news: "News" };
function render() {
  if (S.scrubbing) { S.needRender = true; return; }  // don't redraw under a finger
  CHARTS.length = 0;
  document.querySelectorAll("nav button").forEach((b) => b.classList.toggle("on", b.dataset.t === S.tab));
  document.getElementById("ttl").textContent = TITLES[S.tab];
  const view = document.getElementById("view"), d = S.d;
  if (!d) { view.innerHTML = S.err ? `<div class="alert bad">Can't reach your server (${esc(S.err)}). Check your connection.</div>` : `<div class="skel" style="height:92px"></div><div class="skel" style="height:190px"></div><div class="skel" style="height:190px"></div>`; return; }
  const lv = d.health.alerts.map((a) => a.level), live = d.games.filter((g) => g.state === "live").length;
  const lvl = S.err || lv.includes("bad") ? "bad" : lv.includes("warn") ? "warn" : "good";
  document.getElementById("dot").className = "dot " + lvl;
  document.getElementById("sysTxt").textContent = S.err ? "Offline" : lvl === "good" ? "All good" : lvl === "warn" ? "Check" : "Problem";
  document.getElementById("sub").textContent = new Date().toLocaleDateString([], { weekday: "long", month: "long", day: "numeric" }) + (live ? ` · ${live} live` : ` · updated ${ago(S.at)}`);
  const focused = document.activeElement && document.activeElement.id === "q";
  view.innerHTML = (S.err ? `<div class="alert warn">Couldn't refresh (${esc(S.err)}). Showing data from ${ago(S.at)}.</div>` : "") + VIEWS[S.tab](d);
  const pb = document.getElementById("pauseBtn");
  if (pb) pb.onclick = () => { pb.disabled = true; paperAction(d.paper.account.status === "paused" ? "resume" : "pause"); };
  const rb = document.getElementById("resetBtn");
  if (rb) rb.onclick = () => {
    if (!S.confirmReset) { S.confirmReset = true; render(); setTimeout(() => { S.confirmReset = false; if (S.tab === "bets") render(); }, 4000); return; }
    S.confirmReset = false; rb.disabled = true; paperAction("reset");
  };
  const ms = document.getElementById("moreSettled"); if (ms) ms.onclick = () => { S.allSettled = !S.allSettled; render(); };
  const ml = document.getElementById("moreLog"); if (ml) ml.onclick = () => { S.allLog = !S.allLog; render(); };
  const q = document.getElementById("q");
  if (q) { q.oninput = (e) => { S.q = e.target.value; render(); }; if (focused) { q.focus(); q.setSelectionRange(q.value.length, q.value.length); } }
  const newest = Math.max(0, ...d.news.map((n) => n.detected_ms || n.ts_ms || 0));
  if (S.tab === "news" && newest > S.seenNews) { S.seenNews = newest; put("seenNews", String(newest)); }
  const unseen = d.news.filter((n) => (n.detected_ms || n.ts_ms || 0) > S.seenNews).length, b = document.getElementById("newsBadge");
  b.hidden = !unseen; b.textContent = unseen > 9 ? "9+" : unseen;
  if (S.sheet) renderSheet();
  if (S.pop) renderPop();
}

let timer = null, inflight = null, fails = 0;
// Refresh /api/app. A newer call cancels an older one, so a request iOS froze
// while the app was in the background can't block (or fail) the refresh you
// get on coming back. One failed refresh is retried after 3 s; "Offline" only
// shows after two in a row, or when what's on screen is over 2 minutes old.
async function load() {
  clearTimeout(timer);
  if (inflight) inflight.abort();
  const ac = typeof AbortController === "function" ? new AbortController() : null;
  const me = (inflight = ac || {}), kill = ac && setTimeout(() => ac.abort("timeout"), 15000);
  let failed = false;
  try {
    const r = await fetch("/api/app", { cache: "no-store", signal: ac && ac.signal });
    if (r.status === 401) { location.replace("/"); return; }
    if (!r.ok) throw new Error(r.status >= 500 ? "server error " + r.status : "HTTP " + r.status);
    const d = await r.json();
    if (inflight !== me) return;  // superseded by a newer refresh
    S.d = d; S.at = Date.now(); S.err = null; fails = 0;
  } catch (e) {
    if (inflight !== me) return;  // cancelled on purpose by a newer refresh
    failed = true; fails += 1;
    const why = e.name === "AbortError" ? "timed out" : /fetch|load failed|network/i.test(String(e.message)) ? "no connection" : String(e.message || e);
    if (fails >= 2 || !S.d || Date.now() - (S.at || 0) > 120000) S.err = why;
  } finally { clearTimeout(kill); if (inflight === me) inflight = null; }
  render();
  if (S.sheet === "game" && S.openGame) { const og = S.d && S.d.games.find((x) => x.key === S.openGame); if (og && og.state === "live") loadDetail(S.openGame); }
  const live = S.d && S.d.games.some((g) => g.state === "live");
  timer = setTimeout(() => { if (!document.hidden) load(); }, failed ? 3000 : live ? 10000 : 30000);
}

function goTab(t) {
  if (S.sheet) closeSheet(false);
  S.tab = t; put("tab", S.tab); render(); window.scrollTo(0, 0);
  // Fade the new tab in (only on a tab change, never on the 10-second refresh).
  const v = document.getElementById("view"); v.classList.remove("enter"); void v.offsetWidth; v.classList.add("enter");
  clearTimeout(S.enterT); S.enterT = setTimeout(() => v.classList.remove("enter"), 600);
}
document.querySelectorAll("nav button").forEach((b) => b.onclick = () => goTab(b.dataset.t));
document.getElementById("sysBtn").onclick = () => S.d && openSheet("system");
// Manual refresh: reload everything now (and the open game's plays).
document.getElementById("refreshBtn").onclick = async (e) => {
  const btn = e.currentTarget; if (btn.classList.contains("spin")) return;
  btn.classList.add("spin");
  try { await load(); if (S.sheet === "game" && S.openGame) await loadDetail(S.openGame); } finally { setTimeout(() => btn.classList.remove("spin"), 400); }
};
document.addEventListener("click", (e) => {
  const pop = document.getElementById("pop");
  if (pop && e.target.closest("#pop")) {
    if (e.target === pop || e.target.closest("[data-popclose]")) { closePop(false); return; }
    const rg = e.target.closest("[data-range]"); if (rg) { S.popRange = rg.dataset.range; renderPop(); return; }
    const cm = e.target.closest("[data-cmd]");
    const pg = e.target.closest("[data-popgame]"); if (pg) { const k = pg.dataset.popgame; S.pop = null; S.confirmVeto = false; renderPop(); try { history.replaceState({ sheet: 1 }, ""); } catch {} openSheet("game", k, true); return; }
    if (cm && !cm.disabled && S.pop && (S.pop.kind === "order" || S.pop.kind === "pos")) {
      if ((cm.dataset.cmd === "veto" || cm.dataset.cmd === "sell") && !S.confirmVeto) { S.confirmVeto = true; renderPop(); setTimeout(() => { if (S.confirmVeto) { S.confirmVeto = false; renderPop(); } }, 4000); return; }
      cm.disabled = true; orderCmd(cm.dataset.cmd, S.pop.key);
    }
    return;
  }
  const fs = e.target.closest("[data-sec]"); if (fs) { const k = fs.dataset.sec; if (S.closed[k]) delete S.closed[k]; else S.closed[k] = 1; put("closedSecs", JSON.stringify(S.closed)); render(); return; }
  const sp = e.target.closest("[data-pop]"); if (sp) { openPop(sp.dataset.pop); return; }
  const od = e.target.closest("[data-order]"); if (od) { openPop("order", od.dataset.order); return; }
  const ps = e.target.closest("[data-pos]"); if (ps) { openPop("pos", ps.dataset.pos); return; }
  const tb = e.target.closest("[data-tab]"); if (tb) { goTab(tb.dataset.tab); return; }
  const st = e.target.closest("[data-stat]"); if (st) { S.stat = st.dataset.stat; render(); return; }
  const dy = e.target.closest("[data-day]"); if (dy) { if (dy.dataset.day) { S.day = dy.dataset.day; render(); } return; }
  const gt = e.target.closest("[data-gtab]"); if (gt) { S.gtab = gt.dataset.gtab; renderSheet(); return; }
  const g = e.target.closest("[data-game]"); if (g) { const inSheet = !!e.target.closest("#sheet"); openSheet("game", g.dataset.game); if (inSheet) document.getElementById("sheet").scrollTop = 0; }
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) { S.hiddenAt = Date.now(); return; }
  if (S.hiddenAt && Date.now() - S.hiddenAt > 5 * 60000 && S.tab !== "today") { if (S.pop) closePop(false); goTab("today"); }
  load();
});
window.addEventListener("pageshow", (e) => { if (e.persisted) load(); });
// The app always opens on Tonight, and goes back there after 5+ minutes away.
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
// Keep content clear of the fixed top bars, whatever their height on this phone.
function fitBars() {
  const r = document.documentElement.style, h = document.querySelector("header"), b = document.querySelector("#sheet .bar");
  if (h) r.setProperty("--hh", h.offsetHeight + "px");
  if (b && b.offsetHeight) r.setProperty("--bh", b.offsetHeight + "px");
}
window.addEventListener("resize", fitBars); window.addEventListener("orientationchange", fitBars);
if ("ResizeObserver" in window) new ResizeObserver(fitBars).observe(document.querySelector("header"));
render(); load(); fitBars();
}

// No pinch zoom (iOS ignores user-scalable=no in Safari); double-tap zoom is off via touch-action.
["gesturestart", "gesturechange"].forEach((ev) => document.addEventListener(ev, (e) => e.preventDefault(), { passive: false }));
