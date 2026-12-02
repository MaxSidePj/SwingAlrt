"use strict";
// BTC Astro web app. Reads the bot's state file from this repo, live price from Binance (Coinbase as fallback).
let ST = null, PX = null, CHG = null;
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (v) => (v == null || isNaN(v) ? "–" : Math.round(v).toLocaleString("en-US"));
const pct = (a, b) => { const v = ((b - a) / a) * 100; return (v > 0 ? "+" : "") + v.toFixed(1) + "%"; };
const sgn = (v, d = 2) => (v > 0 ? "+" : "") + v.toFixed(d);
const when = (ms) => new Date(ms).toLocaleString(undefined, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
function ago(ms) {
  const m = (Date.now() - ms) / 60000;
  if (m < 1) return "just now";
  if (m < 60) return Math.round(m) + " min ago";
  if (m < 48 * 60) return Math.round(m / 60) + " h ago";
  return Math.round(m / 1440) + " d ago";
}
function until(ms) {
  const m = (ms - Date.now()) / 60000;
  if (m < 0) return "now";
  if (m < 60) return "in " + Math.round(m) + " min";
  if (m < 48 * 60) return "in " + Math.round(m / 60) + " h";
  return "in " + Math.round(m / 1440) + " days";
}

// ---------------------------------------------------------------- data
function repo() {
  const owner = location.hostname.endsWith(".github.io") ? location.hostname.split(".")[0] : "MaxSidePj";
  const name = location.pathname.split("/").filter(Boolean)[0] || "BtcAstro";
  return [owner, name];
}
async function loadState() {
  if (window.__STATE__) return window.__STATE__;
  const [o, r] = repo();
  const tries = [
    [`https://api.github.com/repos/${o}/${r}/contents/state/btc_state.json`, { headers: { Accept: "application/vnd.github.raw+json" } }],
    [`https://raw.githubusercontent.com/${o}/${r}/main/state/btc_state.json?t=${Date.now()}`, {}],
    [`state/btc_state.json?t=${Date.now()}`, {}],
  ];
  for (const [url, opt] of tries) {
    try {
      const res = await fetch(url, { ...opt, cache: "no-store" });
      if (res.ok) return await res.json();
    } catch (e) { /* next source */ }
  }
  return null;
}
async function loadPrice() {
  try {
    const r = await fetch("https://data-api.binance.vision/api/v3/ticker/24hr?symbol=BTCUSDT", { cache: "no-store" });
    const j = await r.json();
    return [parseFloat(j.lastPrice), parseFloat(j.priceChangePercent)];
  } catch (e) {
    try {
      const r = await fetch("https://api.exchange.coinbase.com/products/BTC-USD/stats", { cache: "no-store" });
      const j = await r.json();
      return [parseFloat(j.last), ((j.last - j.open) / j.open) * 100];
    } catch (e2) { return [null, null]; }
  }
}

// ---------------------------------------------------------------- Now tab
function botStatus() {
  if (!ST) return `<span class="dot bad"></span>no data yet`;
  const hb = ST.heartbeat || ST.last_eval_t || 0;
  const m = (Date.now() - hb) / 60000;
  if (ST.fails >= 3) return `<span class="dot bad"></span>scans failing`;
  if (m < 6) return `<span class="dot good"></span>bot live · ${ago(hb)}`;
  if (m < 60) return `<span class="dot mid"></span>bot restarting · ${ago(hb)}`;
  return `<span class="dot bad"></span>bot offline · ${ago(hb)}`;
}

function liveR(tr, px) {
  const s = tr.side === "long" ? 1 : -1;
  return tr.realized + tr.remaining * (s * (px - tr.entry)) / tr.risk;
}

function track(tr, px) {
  const pts = [["SL", tr.orig_stop, "sl"], ["Entry", tr.entry, ""]].concat(
    tr.tps.map((t, i) => [`TP${i + 1}`, t, tr.hit.includes(i) ? "hit" : ""]));
  const vals = pts.map((p) => p[1]);
  const lo = Math.min(...vals), hi = Math.max(...vals);
  const pos = (v) => {
    const f = (v - lo) / (hi - lo);
    return Math.max(0, Math.min(100, (tr.side === "long" ? f : 1 - f) * 100));
  };
  const marks = pts.map(([n, v, c]) => `<em class="${c}" style="left:${pos(v)}%"><b>${n}</b></em>`).join("");
  return `<div class="track">${marks}${px ? `<i style="left:${pos(px)}%"></i>` : ""}</div>`;
}

function tradeCard(tr) {
  const px = PX;
  const R = px ? liveR(tr, px) : null;
  const risk = (ST.dash && ST.dash.risk_pct) || 1;
  const stopNote = tr.stop === tr.entry ? " (break-even)" : tr.stop !== tr.orig_stop ? " (trailing)" : "";
  const tps = tr.tps.map((t, i) => `${tr.hit.includes(i) ? "✅" : "▫️"} TP${i + 1} ${fmt(t)} <span class="muted">${pct(tr.entry, t)} · ${["30%", "40%", "30% runner"][i]}</span>`).join("<br>");
  return `<div class="card">
    <div class="head"><h3>Open trade</h3><span class="pill ${tr.side}">${tr.side.toUpperCase()} · ${esc(tr.kind)} · score ${tr.score}</span></div>
    <div class="grid">
      <div><span>Entry</span>${fmt(tr.entry)}</div>
      <div><span>Stop${stopNote}</span>${fmt(tr.stop)}</div>
      <div><span>Now</span>${R == null ? "–" : `<b class="${R >= 0 ? "up" : "down"}">${sgn(R)}R</b>`}</div>
    </div>
    ${track(tr, px)}
    <p>${tps}</p>
    <p class="muted">Opened ${when(tr.opened_t)} (${ago(tr.opened_t)}) · at ${risk}% risk that is ${R == null ? "–" : sgn(R * risk, 1) + "%"} of your balance right now${tr.remaining < 1 ? ` · ${Math.round(tr.remaining * 100)}% still open` : ""}</p>
    ${tr.why && tr.why.length ? `<ul class="why">${tr.why.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>` : ""}
  </div>`;
}

function blockNow(d) {
  const now = Date.now();
  for (const e of d.events || []) {
    const [pre, post] = (d.block || {})[e.name] || [0, 0];
    if (now >= e.t - pre * 3600e3 && now <= e.t + post * 3600e3) return e;
  }
  return null;
}

function fibZone(side, leg) {
  if (!leg) return null;
  const span = leg.H - leg.L;
  return side === "long" ? [leg.H - 0.886 * span, leg.H - 0.618 * span] : [leg.L + 0.618 * span, leg.L + 0.886 * span];
}

function setupCard(side, sg, d) {
  const px = PX || d.close;
  let status, cls;
  if (sg.off) [status, cls] = ["off in config", ""];
  else if (sg.alert) [status, cls] = ["alert", side === "long" ? "good" : "bad"];
  else if (sg.watch) [status, cls] = ["zone in play", "mid"];
  else if (sg.score) [status, cls] = [`forming ${sg.score}/${d.min_score}`, ""];
  else [status, cls] = ["no setup", ""];
  const max = 10, score = sg.score || 0;
  const bar = `<div class="score">Score<i><em style="width:${Math.min(100, (score / max) * 100)}%"></em><s style="left:${(d.min_score / max) * 100}%"></s></i>${score}/${d.min_score}</div>`;
  const lines = [];
  if (sg.leg) {
    const [a, b] = side === "long" ? [sg.leg.L, sg.leg.H] : [sg.leg.H, sg.leg.L];
    const z = fibZone(side, sg.leg);
    lines.push(`Leg ${fmt(a)} → ${fmt(b)} (${pct(a, b)}). Fib zone 0.618–0.886: <b>${fmt(z[0])}–${fmt(z[1])}</b> ` +
      `<span class="muted">(${px >= z[0] && px <= z[1] ? "price is in it" : pct(px, side === "long" ? z[1] : z[0]) + " away"})</span>`);
  } else lines.push(`<span class="muted">No 7.12%+ ${side === "long" ? "up" : "down"} leg to retrace.</span>`);
  if (sg.alert && sg.stop) lines.push(`Stop ${fmt(sg.stop)} · TPs ${sg.tps.map(fmt).join(" / ")} · R:R ${sg.rr.toFixed(1)}`);
  return `<div class="card">
    <div class="head"><h3>${side === "long" ? "📈 Long" : "📉 Short"} setup</h3><span class="pill ${cls}">${status}${sg.kind ? " · " + esc(sg.kind) : ""}</span></div>
    ${bar}
    <p style="font-size:13px">${lines.join("<br>")}</p>
    ${sg.why && sg.why.length ? `<ul class="why">${sg.why.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>` : ""}
  </div>`;
}

function levelsCard(d) {
  const px = PX || d.close;
  const rows = Object.entries(d.levels || {}).map(([k, v]) => [k, v]);
  rows.push(["BTC now", px]);
  rows.sort((a, b) => b[1] - a[1]);
  return `<div class="card"><h3>Key levels (magnets)</h3>
    ${rows.map(([k, v]) => k === "BTC now"
      ? `<div class="lv now"><span>▶ BTC now</span><span>${fmt(v)}</span></div>`
      : `<div class="lv"><span>${esc(k)} <b>${fmt(v)}</b></span><span>${pct(px, v)}</span></div>`).join("")}
  </div>`;
}

function flowCard(d) {
  const f = d.flow || {};
  const item = (label, val, txt, cls) => `<div><span>${label}</span><b class="${cls}">${val}</b><br><span>${txt}</span></div>`;
  const out = [];
  if (f.fng != null) out.push(item("Fear & Greed", f.fng, f.fng <= 25 ? "extreme fear: longs" : f.fng >= 75 ? "extreme greed: shorts" : "neutral",
    f.fng <= 25 ? "up" : f.fng >= 75 ? "down" : ""));
  if (f.funding != null) out.push(item("Funding /8h", sgn(f.funding, 4) + "%", f.funding < 0 ? "shorts crowded" : f.funding > 0.03 ? "longs crowded" : "normal",
    f.funding < 0 ? "up" : f.funding > 0.03 ? "down" : ""));
  if (f.premium != null) out.push(item("Coinbase prem.", sgn(f.premium, 3) + "%", f.premium > 0.03 ? "US buying" : f.premium < -0.05 ? "US selling" : "neutral",
    f.premium > 0.03 ? "up" : f.premium < -0.05 ? "down" : ""));
  if (!out.length) return "";
  return `<div class="card"><h3>Flow</h3><div class="grid">${out.join("")}</div>
    <p class="muted">Context only, not part of the score. Updated ${ago(d.eval_t)}.</p></div>`;
}

function eventsCard(d) {
  const ev = (d.events || []).filter((e) => e.t > Date.now() - 3600e3);
  if (!ev.length) return "";
  return `<div class="card"><h3>📅 Macro events</h3>
    ${ev.map((e) => `<div class="lv"><span><b>${e.name.toUpperCase()}</b> ${when(e.t)}</span><span>${until(e.t)}</span></div>`).join("")}
    <p class="muted">No new entries from ${((d.block || {}).cpi || [2])[0]}h before CPI and ${((d.block || {}).fomc || [6])[0]}h before FOMC. After FOMC the bot looks for a reversal of the pre-FOMC move.</p></div>`;
}

function positionCard() {
  const p = ST && ST.position;
  if (!p) return "";
  const tr = p.open, context = p.context || {};
  if (p.error) return `<div class="card"><h3>🧭 Position ideas</h3><p class="down">Position checks unavailable: ${esc(p.error)}</p><p class="muted">Normal alerts run separately.</p></div>`;
  if (!tr) return `<div class="card"><h3>🧭 Position ideas · weeks/months</h3><p>Context: <b>${esc(context.regime || "warming up")}</b>. Waiting for a major-area setup with 4h confirmation.</p><p class="muted">Experimental; separate from normal trades. ${context.confirmed_t ? "Last confirmation check: " + when(context.confirmed_t) : ""}</p></div>`;
  const px = PX || (ST.dash && ST.dash.close), s = tr.side === "long" ? 1 : -1;
  const r = px ? tr.realized + tr.remaining * s * (px - tr.entry) / tr.risk : null;
  const move = tr.big_move;
  const moveLine = move && Number.isFinite(move.move_pct) ? `<br>Prior ${tr.side === "long" ? "drop" : "rally"}: ${move.move_pct.toFixed(1)}% · entry ${move.retrace_atr.toFixed(1)} daily ATR from its recent extreme.` : "";
  const structure = tr.monthly_structure;
  const level = structure && (tr.side === "long" ? structure.previous_month : structure.major_resistance);
  const structureLine = structure ? `<br>Faster daily direction: ${esc(structure.daily_direction || "unavailable")}.${level ? ` ${tr.side === "long" ? "Previous-month low" : "Prior major high"}: ${fmt(tr.side === "long" ? level.low : level.high)} (${esc(level.month)}).` : ""}` : "";
  const structureCaution = structure && structure.allowed === false ? `<br><span class="muted">Structure caution: ${esc(structure.reason)}</span>` : "";
  return `<div class="card"><div class="head"><h3>🧭 Position idea · weeks/months</h3><span class="pill ${tr.side}">${esc(tr.side.toUpperCase())}</span></div>
    <div class="grid"><div><span>Reference entry</span>${fmt(tr.entry)}</div><div><span>Structural stop</span>${fmt(tr.stop)}</div><div><span>Model before costs</span>${r == null ? "–" : sgn(r) + "R"}</div></div>
    <p>${esc(tr.kind)} · context at entry: ${esc(tr.regime)}.${moveLine}${structureLine}${structureCaution}<br>First review ${fmt(tr.review)} · larger range objective ${fmt(tr.objective)}.</p>
    <p class="muted">Confirmed ${when(tr.signal_t)} · ${Math.round(tr.remaining * 100)}% model exposure remains. Experimental, tracked separately from your normal trade; check combined exposure.</p></div>`;
}

function renderNow() {
  const el = $("#now");
  if (!ST || !ST.dash) {
    el.innerHTML = `<div class="empty">No data yet. The first scan saves it a few minutes after the bot starts.</div>`;
    return;
  }
  const d = ST.dash, parts = [];
  if (ST.open) parts.push(tradeCard(ST.open));
  else {
    const b = blockNow(d);
    parts.push(`<div class="card"><div class="head"><h3>No trade open</h3><span class="pill">scanning</span></div>
      <p>${b ? `⏸ <b>Paused</b> around ${b.name.toUpperCase()} (${when(b.t)}): no new entries.` :
        `Waiting for a setup with score <b>${d.min_score}+</b> and R:R <b>${d.min_rr}+</b>. You get a push the moment one appears.`}</p>
      <p class="muted">Last 1h candle judged: ${when(d.eval_t + 1)}</p></div>`);
  }
  parts.push(positionCard());
  for (const side of ["long", "short"]) if (d.sides && d.sides[side]) parts.push(setupCard(side, d.sides[side], d));
  parts.push(levelsCard(d), flowCard(d), eventsCard(d));
  el.innerHTML = parts.join("");
}

// ---------------------------------------------------------------- Alerts + Trades
function icon(tags) {
  const m = { chart_with_upwards_trend: "📈", chart_with_downwards_trend: "📉", white_check_mark: "✅", x: "❌", eyes: "👀",
    calendar: "📅", thinking_face: "🤔", warning: "⚠️", satellite: "📡", bell: "🔔", compass: "🧭" };
  return (tags || []).map((t) => m[t] || "").join("") || "🔔";
}
function renderAlerts() {
  const list = ((ST && ST.alerts) || []).slice().reverse();
  $("#alerts").innerHTML = list.length ? list.map((a) => `<div class="card tap" onclick="this.classList.toggle('open')">
      <div class="head"><b>${icon(a.tags)} ${esc(a.title)}</b></div>
      <div class="muted">${when(a.t)} · ${ago(a.t)} · tap for details</div>
      <div class="alert">${esc(a.body)}</div></div>`).join("")
    : `<div class="empty">No alerts yet. Every push the bot sends also shows up here.</div>`;
}
function renderTrades() {
  const h = ((ST && ST.history) || []).slice();
  const risk = (ST && ST.dash && ST.dash.risk_pct) || 1;
  if (!h.length) {
    $("#trades").innerHTML = `<div class="empty">No closed trades yet.<br><br>Backtest for comparison: 34% wins, +0.21R per trade, ~7 trades a month.</div>`;
    return;
  }
  const n = h.length, wins = h.filter((t) => t.realized > 0.001).length, tot = h.reduce((a, t) => a + t.realized, 0);
  let cum = 0;
  const rows = h.map((t) => { cum += t.realized; return [t, cum]; }).reverse();
  $("#trades").innerHTML = `<div class="stat">
      <div><b>${n}</b><span>trades</span></div>
      <div><b>${Math.round((wins / n) * 100)}%</b><span>winners</span></div>
      <div><b class="${tot >= 0 ? "up" : "down"}">${sgn(tot, 1)}R</b><span>total</span></div>
      <div><b class="${tot >= 0 ? "up" : "down"}">${sgn(tot * risk, 1)}%</b><span>at ${risk}% risk</span></div>
    </div>
    ${rows.map(([t, c]) => `<div class="card"><div class="head">
        <span><span class="pill ${t.side}">${t.side.toUpperCase()}</span> ${esc(t.kind)} · ${fmt(t.entry)}</span>
        <b class="${t.realized > 0.001 ? "up" : t.realized < -0.001 ? "down" : "muted"}">${Math.abs(t.realized) < 0.001 ? "break-even" : sgn(t.realized) + "R"}</b></div>
        <div class="muted">${when(t.opened_t)} · ${t.hit.length ? t.hit.map((i) => "TP" + (i + 1)).join(" ") + " hit" : "stopped"} · running total ${sgn(c, 1)}R</div>
      </div>`).join("")}
    <p class="muted" style="text-align:center">Backtest: 34% winners, +0.21R per trade. A lower win rate is normal: the runners pay for the small losses.</p>`;
}

// ---------------------------------------------------------------- Size tab
function renderSize() {
  const v = (id) => parseFloat($("#" + id).value);
  const bal = v("bal"), risk = v("risk"), e = v("entry"), s = v("stop");
  localStorage.setItem("astro_bal", $("#bal").value);
  localStorage.setItem("astro_risk", $("#risk").value);
  if (!(bal > 0 && risk > 0 && e > 0 && s > 0) || e === s) {
    $("#sizeOut").innerHTML = `<p class="muted">Fill in entry and stop.</p>`;
    return;
  }
  const stopPct = Math.abs(e - s) / e, lossEur = (bal * risk) / 100, pos = lossEur / stopPct, lev = pos / bal;
  const liqPct = 100 / lev, side = s < e ? "long" : "short";
  const fee = pos * 0.001;
  $("#sizeOut").innerHTML = `<div class="grid">
      <div><span>Position</span><b>€${fmt(pos)}</b></div>
      <div><span>Leverage on balance</span><b>${lev.toFixed(1)}x</b></div>
      <div><span>Loss if stopped</span><b class="down">€${(lossEur + fee).toFixed(2)}</b></div>
    </div>
    <p>${side.toUpperCase()}: stop is ${(stopPct * 100).toFixed(2)}% away. ${lev <= 1 ? "No leverage needed: a spot buy (or 1x) of this size does it." :
      `Liquidation (isolated, full balance as margin) is about ${liqPct.toFixed(0)}% away: ${liqPct > stopPct * 100 * 1.5
        ? `<span class="up">safely beyond the stop</span>` : `<span class="down">too close to the stop, lower the risk</span>`}.`}</p>
    <p class="muted">Includes ~0.10% fees (€${fee.toFixed(2)}). Using limit orders roughly halves that.</p>`;
}
function fillSize() {
  $("#bal").value = localStorage.getItem("astro_bal") || "100";
  $("#risk").value = localStorage.getItem("astro_risk") || ((ST && ST.dash && ST.dash.risk_pct) || 1);
  const tr = ST && ST.open;
  if (tr) { $("#entry").value = Math.round(tr.entry); $("#stop").value = Math.round(tr.stop === tr.entry ? tr.orig_stop : tr.stop); }
  else if (PX && !$("#entry").value) $("#entry").value = Math.round(PX);
  renderSize();
}

// ---------------------------------------------------------------- wiring
function renderAll() {
  $("#bot").innerHTML = botStatus();
  if (ST && ST.dash) { $("#minScore").textContent = ST.dash.min_score; $("#minRR").textContent = ST.dash.min_rr; }
  renderNow(); renderAlerts(); renderTrades();
}
async function refreshState() { ST = (await loadState()) || ST; renderAll(); }
async function refreshPrice() {
  const [p, c] = await loadPrice();
  if (p == null) return;
  PX = p; CHG = c;
  $("#px").textContent = "$" + fmt(PX);
  $("#chg").innerHTML = `<span class="${CHG >= 0 ? "up" : "down"}">${sgn(CHG, 1)}% 24h</span>`;
  renderNow();
  $("#bot").innerHTML = botStatus();
}
document.querySelectorAll("#tabs button").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll("#tabs button").forEach((x) => x.classList.toggle("on", x === b));
  document.querySelectorAll("main section").forEach((s) => (s.hidden = s.id !== b.dataset.tab));
  if (b.dataset.tab === "size") fillSize();
}));
["bal", "risk", "entry", "stop"].forEach((id) => $("#" + id).addEventListener("input", renderSize));
document.addEventListener("visibilitychange", () => { if (!document.hidden) { refreshState(); refreshPrice(); } });
setInterval(() => { if (!document.hidden) refreshPrice(); }, 15000);
setInterval(() => { if (!document.hidden) refreshState(); }, 120000);
refreshState().then(refreshPrice);
