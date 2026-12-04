// SBM phone app. Plain JS, no build step. Reads /api/app and refreshes
// every 10 s while a game is live, every 30 s otherwise.
"use strict";
{
const S = { tab: "today", d: null, at: 0, err: null, stat: "all", q: "", openGame: null, sheet: null,
            day: null, gtab: "plays", detail: null, allPlays: false,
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
  return `<div class="days"><button class="arrow" data-day="${esc(days[i - 1] || "")}" ${i > 0 ? "" : "disabled"} aria-label="Previous day">‹</button>
    <div class="lbl">${esc(day(ms))}<small>${new Date(ms).toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" })} · ${n} game${n === 1 ? "" : "s"}</small></div>
    <button class="arrow" data-day="${esc(days[i + 1] || "")}" ${i >= 0 && i < days.length - 1 ? "" : "disabled"} aria-label="Next day">›</button></div>`;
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
  return `<span>${g.tip_ms ? day(g.tip_ms) + " · " + time(g.tip_ms) : ""}</span>`;
}
function verdict(g) {
  const h = g.home, a = g.away;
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
  const live = g.state !== "pre", sc = g.score;
  const side = (s, k) => {
    const lost = g.state === "final" && sc[k] != null && sc[k] < sc[k === "home" ? "away" : "home"];
    const big = live && sc[k] != null ? `${sc[k]}<small>${g.state === "live" ? pc(s.chance) + " to win" : "&nbsp;"}</small>` : `${pc(s.chance)}<small>to win</small>`;
    return `<div class="team${lost ? " lost" : ""}">${logo(s.team)}<div class="nm cond">${esc(s.team.name)}<small>${esc(s.team.city || "")}${k === "home" ? " · home" : ""}</small></div><div class="big num">${big}</div></div>`;
  };
  const pa = g.away.chance, ph = g.home.chance;
  const tug = pa != null && ph != null && g.state !== "final" ? `<div class="tug"><i style="width:${(pa / (pa + ph)) * 100}%;background:${esc(g.away.team.color || "#888")}"></i><i style="flex:1;background:${esc(g.home.team.color || "#888")}"></i></div>` : "";
  return `<button class="game" data-game="${esc(g.key)}">
    <div class="top">${stateTag(g)}<span>${g.state === "pre" ? "Kalshi odds" : ""}</span></div>
    ${side(g.away, "away")}${side(g.home, "home")}${tug}
    <div class="say"><span>${esc(verdict(g))}</span><b>Details ›</b></div></button>`;
}

// One card per player, lines for the chosen stat (or each stat's main line).
function playerCards(props, statFilter, limit = 80) {
  const by = new Map();
  for (const p of props) {
    if (statFilter !== "all" && p.stat !== statFilter) continue;
    const k = p.player_id || p.player;
    if (!by.has(k)) by.set(k, { p, lines: [] });
    by.get(k).lines.push(p);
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
    lines.sort((a, b) => a.stat.localeCompare(b.stat) || a.line - b.line);
    return { p, lines, game: g[p.game_key] };
  });
  const rank = { live: 0, pre: 1, final: 2 };
  cards.sort((a, b) => (rank[a.p.game_state] - rank[b.p.game_state]) || ((a.game || {}).tip_ms - (b.game || {}).tip_ms) || String(a.p.player).localeCompare(String(b.p.player)));
  return cards.slice(0, limit).map(({ p, lines, game }) => {
    const sl = p.stat_label;
    const now = p.current != null && p.game_state !== "pre" ? `<div class="now">${p.game_state === "live" ? "Now" : "Final"}<b class="num">${statFilter === "all" ? (p.minutes ?? 0) + " min" : esc(p.current) + " " + esc(sl)}</b></div>` : "";
    const opp = game ? (game.home.team.code === (p.team || {}).code ? "vs " + game.away.team.name : "at " + game.home.team.name) : "";
    const chips = lines.map((l) => {
      const fin = l.game_state === "final", cls = l.hit ? "hit" : fin && l.hit === false ? "miss" : "";
      const prog = l.current != null && l.line && !l.hit && l.game_state === "live" ? `<span class="bar" style="width:${Math.min(100, (l.current / l.line) * 100)}%"></span>` : "";
      const label = l.stat.endsWith("double") ? l.stat_label : `${l.line}+ ${l.stat_label}`;
      const status = l.current != null && l.game_state !== "pre" && !l.stat.endsWith("double") ? `${l.current} of ${l.line}` : `Kalshi ${pc(l.chance)}`;
      const edge = l.edge != null && l.edge >= .03 ? `<div class="edge">Model ${pc(l.model)} · +${Math.round(l.edge * 100)}¢</div>` : "";
      return `<div class="ln ${cls}"><div class="l">${esc(label)}</div><div class="p">${esc(status)}</div>${edge}${prog}</div>`;
    }).join("");
    return `<div class="player"><div class="hd">${photo(p)}<div class="who"><div class="name cond">${esc(p.player || "Unknown player")}</div>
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
    <div class="d">${n.prev_status ? `Was ${esc(n.prev_status)} · ` : ""}${esc(n.source || "")} · ${ago(n.detected_ms || n.ts_ms)}${link}</div></div></div>`;
}

// ---------- tabs ----------
function viewToday(d) {
  const live = d.games.filter((g) => g.state === "live"), pre = d.games.filter((g) => g.state === "pre"), fin = d.games.filter((g) => g.state === "final");
  let h = "";
  // Best spots: only where a model has a real edge after the price.
  const spots = [];
  d.games.filter((g) => g.state === "pre").forEach((g) => ["home", "away"].forEach((k) => {
    const s = g[k]; if (s.edge != null && s.edge >= .03) spots.push({ e: s.edge, html: `<button class="pick" data-game="${esc(g.key)}">${logo(s.team, 44)}<div class="what"><div class="t">${esc(s.team.name)} to win</div><div class="d">Model ${pc(s.model)} · Kalshi ${pc(s.ask)}</div></div><span class="val good">+${Math.round(s.edge * 100)}¢</span></button>` });
  }));
  d.props.filter((p) => p.game_state === "pre" && p.edge != null && p.edge >= .03).forEach((p) => spots.push({ e: p.edge, html: `<button class="pick" data-game="${esc(p.game_key)}">${photo(p, 44)}<div class="what"><div class="t">${esc(p.player)} ${p.line}+ ${esc(p.stat_label)}</div><div class="d">${p.projection != null ? "Projects " + Number(p.projection).toFixed(1) + " · " : ""}Model ${pc(p.model)} · Kalshi ${pc(p.ask)}</div></div><span class="val good">+${Math.round(p.edge * 100)}¢</span></button>` }));
  if (live.length) h += `<h2>Live now <span class="count">${live.length}</span></h2>${live.map(gameCard).join("")}`;
  const close = d.props.filter((p) => p.game_state === "live" && p.current != null && p.line && !p.hit && !p.stat.endsWith("double") && p.current / p.line >= .6)
    .sort((a, b) => b.current / b.line - a.current / a.line).slice(0, 6);
  if (close.length) h += `<h2>Props close to hitting</h2>` + close.map((p) => `<button class="pick" data-game="${esc(p.game_key)}">${photo(p, 44)}<div class="what"><div class="t">${esc(p.player)} ${p.line}+ ${esc(p.stat_label)}</div><div class="d">Has ${p.current} · needs ${p.line - p.current} more · Kalshi ${pc(p.chance)}</div><div class="prog"><i style="width:${(p.current / p.line) * 100}%"></i></div></div></button>`).join("");
  if (spots.length) h += `<h2>Best spots right now</h2>${spots.sort((a, b) => b.e - a.e).slice(0, 5).map((s) => s.html).join("")}`;
  const news = d.news.slice(0, 2);
  if (news.length) h += `<h2>Latest news</h2>${news.map(newsCard).join("")}`;
  const soon = pre.filter((g) => g.tip_ms && g.tip_ms - Date.now() < 30 * 3600e3);
  if (soon.length) h += `<h2>Coming up</h2>${soon.map(gameCard).join("")}`;
  else if (pre.length) h += `<h2>Next games</h2>${pre.filter((g) => dkey(g.tip_ms) === dkey(pre[0].tip_ms)).map(gameCard).join("")}`;
  if (fin.length) h += `<h2>Final</h2>${fin.map(gameCard).join("")}`;
  return h || `<div class="empty">No games right now.</div>`;
}
function viewGames(d) {
  if (!d.games.length) return `<div class="empty">No NBA games this week.</div>`;
  return daySwitcher() + (dayGames(currentDay()).map(gameCard).join("") || `<div class="empty">No games this day.</div>`);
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
  return d.news.length ? d.news.map(newsCard).join("") : `<div class="empty">No injury or lineup news yet.</div>`;
}

// ---------- sheets ----------
async function drawChart(svg, ticker, color) {
  try {
    const pts = await (await fetch(`/api/history?ticker=${encodeURIComponent(ticker)}&hours=24`)).json();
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
  const pct = (a, b) => b ? (100 * a / b).toFixed(1) + "%" : "–";
  const cell = (v, k, cls = "") => `<div><div class="v ${cls}${String(v).includes("/") ? " frac" : ""}">${esc(v)}</div><div class="k">${k}</div></div>`;
  let h = `<div class="teamrow">${logo(team, 52)}<div style="flex:1"><div class="bxname">${esc(team.name)}</div><div class="statgrid">
    ${cell(`${t.fgm}/${t.fga}`, "FG")}${cell(`${t.threes}/${t.threes_att}`, "3PT")}${cell(t.ftm, "FTM")}${cell(t.turnovers, "TO")}${cell(t.rebounds, "REB")}${cell(t.assists, "AST")}
    <div class="k">${pct(t.fgm, t.fga)}</div><div class="k">${pct(t.threes, t.threes_att)}</div></div></div></div>`;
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
  return `${g.state !== "final" ? `<div class="box"><div class="row"><b>Chance to win</b><span class="mut small">${h.model != null ? "Model vs Kalshi" : "Kalshi price"}</span></div>${row(h)}${row(a)}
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
    const st = x.state === "live" ? `<span class="live-s">${qtr(x)} ${esc(x.clock || "")}</span>` : x.state === "final" ? "Final" : esc(time(x.tip_ms));
    const mid = x.state === "pre" ? "vs" : `${x.score.away ?? 0}-${x.score.home ?? 0}`;
    return `<button data-game="${esc(x.key)}" class="${x.key === key ? "on" : ""}"><div class="s">${st}</div><div class="sc">${logo(x.away.team, 22)}${esc(mid)}${logo(x.home.team, 22)}</div></button>`;
  }).join("");
  const live = g.state !== "pre";
  const lostA = g.state === "final" && sc.away < sc.home, lostH = g.state === "final" && sc.home < sc.away;
  const mid = g.state === "live" ? `<span class="live">LIVE</span><b>${qtr(g)} · ${esc(g.clock || "")}</b>` : g.state === "final" ? `<b>Final</b>${esc(new Date(g.tip_ms).toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" }))}` : `<b>${esc(time(g.tip_ms))}</b>${esc(day(g.tip_ms))}`;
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
    <div class="board">${logo(a.team, 48)}${pts(a, "away", lostA)}<div class="mid">${mid}</div>${pts(h, "home", lostH)}${logo(h.team, 48)}</div>
    <div class="tabs2">${tabs.map(([k, l]) => `<button data-gtab="${esc(k)}" class="${S.gtab === k ? "on" : ""}">${esc(l)}</button>`).join("")}</div>
    ${g.state === "pre" && news.length ? news.map(newsCard).join("") : ""}${body}`;
}
async function loadDetail(key) {
  try {
    const r = await fetch(`/api/game?key=${encodeURIComponent(key)}`, { cache: "no-store" });
    if (r.ok && S.openGame === key) { S.detail = await r.json(); renderSheet(); }
  } catch { /* keep what we have */ }
}
function systemSheet() {
  const hl = S.d.health, lg = hl.logger, st = hl.storage, g = st.growth;
  const feeds = (hl.live_feed || []).map((f) => `<div class="row"><span class="mut">${esc(f.source)}</span><span style="color:${f.last_error && (!f.last_ok_ms || f.last_error_ms > f.last_ok_ms) ? "var(--bad)" : "var(--good)"}">${f.last_ok_ms ? "OK · " + ago(f.last_ok_ms) : "waiting"}</span></div>`).join("");
  const news = (hl.news_sources || []).map((s) => `<div class="row"><span class="mut">${esc(s.source)}</span><span style="color:${s.last_error && (!s.last_ok_ms || (s.last_error_ms || 0) > s.last_ok_ms) ? "var(--bad)" : "var(--good)"}">${s.last_ok_ms ? ago(s.last_ok_ms) : "waiting"}</span></div>`).join("");
  const pp = hl.prop_prices || {};
  return `<h1 style="margin:6px 0 14px">System</h1>
    ${hl.alerts.map((a) => `<div class="alert ${a.level}">${esc(a.text)}</div>`).join("")}
    <div class="box"><div class="row"><b>Price logger</b><span style="color:${lg.heartbeat_age_s != null && lg.heartbeat_age_s < 90 ? "var(--good)" : "var(--bad)"}">${lg.heartbeat_age_s != null && lg.heartbeat_age_s < 90 ? "Running" : "Not responding"}</span></div>
      <div class="row"><span class="mut">Markets watched</span><span>${lg.tracked_markets ?? "–"}</span></div>
      <div class="row"><span class="mut">Last price update</span><span>${ago(lg.last_event_ms)}</span></div>
      <div class="row"><span class="mut">Prop prices</span><span>${pp.markets || 0} lines · ${ago(pp.last_ok_ms)}</span></div></div>
    <div class="box"><b>Live scores feed</b>${feeds || `<div class="row mut small"><span>Starts 20 minutes before the first tip.</span></div>`}</div>
    <div class="box"><div class="row"><b>Storage</b><span>${gb(st.disk_used_bytes)} of ${gb(st.disk_total_bytes)}</span></div><div class="disk"><i style="width:${Math.min(100, st.disk_used_pct)}%;background:${st.disk_used_pct > 85 ? "var(--bad)" : st.disk_used_pct > 70 ? "var(--warn)" : "var(--good)"}"></i></div>
      <div class="row"><span class="mut">Fills up in</span><span>${st.days_until_full == null ? "measuring…" : st.days_until_full > 365 ? "over a year" : st.days_until_full + " days"}</span></div>
      ${g ? `<div class="row"><span class="mut">Growing</span><span>${(g.bytes_per_hour / 1048576).toFixed(0)} MB an hour</span></div>` : ""}</div>
    ${news ? `<div class="box"><b>News sources</b>${news}</div>` : ""}
    ${hl.kalshi_key_expires_ms ? `<div class="box"><div class="row"><b>Kalshi location check</b><span>Renew by ${new Date(hl.kalshi_key_expires_ms).toLocaleDateString([], { month: "short", day: "numeric" })}</span></div></div>` : ""}
    <div class="box"><div class="row"><b>Betting bot</b><span class="mut">Not built yet</span></div>
      <p class="mut small" style="margin:8px 0 12px">Your bets, open orders and a pause button will live here. The current Kalshi key is read-only, so nothing can place a bet yet.</p>
      <button class="btn" disabled>Pause all betting</button></div>
    <div class="box"><div class="row"><b>This phone</b><button class="btn" id="lockNow" style="width:auto;padding:8px 16px">Lock app</button></div>
      <p class="mut small" style="margin:8px 0 0">Signs this phone out. You'll need your PIN to get back in.</p></div>`;
}
function openSheet(kind, key) {
  if (kind === "game" && key !== S.openGame) { S.detail = null; S.gtab = S.gtab === "props" || S.gtab === "odds" ? S.gtab : "plays"; loadDetail(key); }
  S.sheet = kind; S.openGame = key || null;
  const el = document.getElementById("sheet");
  el.hidden = false; el.scrollTop = 0;
  renderSheet();
}
function renderSheet() {
  const el = document.getElementById("sheet");
  if (!S.sheet || !S.d) { el.hidden = true; return; }
  const y = el.scrollTop;
  el.innerHTML = `<div class="bar"><button class="back" id="close">‹ Back</button></div><div class="wrap">${S.sheet === "game" ? gameSheet(S.openGame) : systemSheet()}</div>`;
  fitBars(); el.scrollTop = y;
  const on = el.querySelector(".strip .on"); if (on && !S.stripScrolled) { on.scrollIntoView({ inline: "center", block: "nearest" }); S.stripScrolled = true; }
  document.getElementById("close").onclick = () => { S.sheet = null; S.openGame = null; S.stripScrolled = false; el.hidden = true; };
  const lk = document.getElementById("lockNow");
  if (lk) lk.onclick = () => fetch("/api/logout", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }).finally(() => location.replace("/"));
  const ap = document.getElementById("allPlays"); if (ap) ap.onclick = () => { S.allPlays = !S.allPlays; renderSheet(); };
  const svg = document.getElementById("chart");
  if (svg) { const g = S.d.games.find((x) => x.key === S.openGame); drawChart(svg, g.home.ticker, g.home.team.color === "#000000" ? "#3ee0a1" : g.home.team.color); }
}

// ---------- render ----------
const VIEWS = { today: viewToday, games: viewGames, players: viewPlayers, news: viewNews };
const TITLES = { today: "Tonight", games: "Games", players: "Players", news: "News" };
function render() {
  document.querySelectorAll("nav button").forEach((b) => b.classList.toggle("on", b.dataset.t === S.tab));
  document.getElementById("ttl").textContent = TITLES[S.tab];
  const view = document.getElementById("view"), d = S.d;
  if (!d) { view.innerHTML = S.err ? `<div class="alert bad">Can't reach your server (${esc(S.err)}). Is Tailscale on?</div>` : `<div class="empty">Loading…</div>`; return; }
  const lv = d.health.alerts.map((a) => a.level), live = d.games.filter((g) => g.state === "live").length;
  const lvl = S.err || lv.includes("bad") ? "bad" : lv.includes("warn") ? "warn" : "good";
  document.getElementById("dot").className = "dot " + lvl;
  document.getElementById("sysTxt").textContent = S.err ? "Offline" : lvl === "good" ? "All good" : lvl === "warn" ? "Check" : "Problem";
  document.getElementById("sub").textContent = new Date().toLocaleDateString([], { weekday: "long", month: "long", day: "numeric" }) + (live ? ` · ${live} live` : ` · updated ${ago(S.at)}`);
  const focused = document.activeElement && document.activeElement.id === "q";
  view.innerHTML = (S.err ? `<div class="alert warn">Couldn't refresh (${esc(S.err)}). Showing data from ${ago(S.at)}.</div>` : "") + VIEWS[S.tab](d);
  const q = document.getElementById("q");
  if (q) { q.oninput = (e) => { S.q = e.target.value; render(); }; if (focused) { q.focus(); q.setSelectionRange(q.value.length, q.value.length); } }
  const newest = Math.max(0, ...d.news.map((n) => n.detected_ms || n.ts_ms || 0));
  if (S.tab === "news" && newest > S.seenNews) { S.seenNews = newest; put("seenNews", String(newest)); }
  const unseen = d.news.filter((n) => (n.detected_ms || n.ts_ms || 0) > S.seenNews).length, b = document.getElementById("newsBadge");
  b.hidden = !unseen; b.textContent = unseen > 9 ? "9+" : unseen;
  if (S.sheet) renderSheet();
}

let timer = null;
async function load() {
  clearTimeout(timer);
  try {
    const r = await fetch("/api/app", { cache: "no-store" });
    if (r.status === 401) { location.replace("/"); return; }
    if (!r.ok) throw new Error("HTTP " + r.status);
    S.d = await r.json(); S.at = Date.now(); S.err = null;
  } catch (e) { S.err = String(e.message || e); }
  render();
  if (S.sheet === "game" && S.openGame) { const og = S.d && S.d.games.find((x) => x.key === S.openGame); if (og && og.state === "live") loadDetail(S.openGame); }
  const live = S.d && S.d.games.some((g) => g.state === "live");
  timer = setTimeout(() => { if (!document.hidden) load(); }, live ? 10000 : 30000);
}

document.querySelectorAll("nav button").forEach((b) => b.onclick = () => { S.tab = b.dataset.t; put("tab", S.tab); S.sheet = null; document.getElementById("sheet").hidden = true; window.scrollTo(0, 0); render(); });
document.getElementById("sysBtn").onclick = () => S.d && openSheet("system");
document.addEventListener("click", (e) => {
  const st = e.target.closest("[data-stat]"); if (st) { S.stat = st.dataset.stat; render(); return; }
  const dy = e.target.closest("[data-day]"); if (dy) { if (dy.dataset.day) { S.day = dy.dataset.day; render(); } return; }
  const gt = e.target.closest("[data-gtab]"); if (gt) { S.gtab = gt.dataset.gtab; renderSheet(); return; }
  const g = e.target.closest("[data-game]"); if (g) { const inSheet = !!e.target.closest("#sheet"); openSheet("game", g.dataset.game); if (inSheet) document.getElementById("sheet").scrollTop = 0; }
});
document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
const saved = get("tab"); if (saved && VIEWS[saved]) S.tab = saved;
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
