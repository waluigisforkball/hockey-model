// hockey-model data worker
// - Proxies the NHL's free API (CORS) with short caching
// - Odds: GET only reads the KV cache (free). Spending credits requires a
//   POST with the X-Manual-Pull header, which only the app's buttons send.
//   A cooldown blocks double-taps. Nothing here runs on a schedule.
// - Play log in KV, with closing-line capture on each manual pull.
//
// Bindings: KV namespace HOCKEY_KV. Secrets: ODDS_KEY_1..ODDS_KEY_4.

const NHL = "https://api-web.nhle.com/v1";
const ODDS = "https://api.the-odds-api.com/v4/sports/icehockey_nhl";
const BOOKS = "draftkings,fanduel,betmgm,williamhill_us";
const LINE_MARKETS = "h2h,spreads,totals";
const PROP_MARKETS = "player_shots_on_goal,player_points,player_goal_scorer_anytime";
const COOLDOWN_SEC = 90;
// Simple write key so only your app and your GitHub Action can write the logs
// (same idea as the NFL worker's LOG_KEY). Reads stay open.
const LOG_KEY = "hockey-log-1";

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type,X-Manual-Pull,X-Log-Key",
};

const json = (obj, status = 200) =>
  new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json", ...CORS } });

export default {
  async fetch(req, env, ctx) {
    if (req.method === "OPTIONS") return new Response(null, { headers: CORS });
    const url = new URL(req.url);
    const p = url.pathname;
    try {
      if (req.method === "GET" && p === "/nhl/schedule") return nhlProxy(`/schedule/${date(url)}`, ctx);
      if (req.method === "GET" && p === "/nhl/score") return nhlProxy(`/score/${date(url)}`, ctx);
      if (req.method === "GET" && p === "/nhl/boxscore") {
        const id = url.searchParams.get("id") || "";
        if (!/^\d{10}$/.test(id)) return json({ error: "bad game id" }, 400);
        return nhlProxy(`/gamecenter/${id}/boxscore`, ctx);
      }
      if (req.method === "GET" && p === "/odds") return json(await readOdds(env));
      if (req.method === "POST" && p === "/odds/pull") return pullOdds(req, env);
      if (req.method === "GET" && p === "/log") return json(await getLog(env));
      const WRITES = ["/log", "/log/bet", "/log/settle", "/games", "/games/settle"];
      if (req.method === "POST" && WRITES.includes(p) && req.headers.get("X-Log-Key") !== LOG_KEY)
        return json({ error: "bad log key" }, 403);
      if (req.method === "POST" && p === "/log") return addPlays(req, env);
      if (req.method === "POST" && p === "/log/bet") return toggleBet(req, env);
      if (req.method === "POST" && p === "/log/settle") return settle(req, env);
      if (req.method === "GET" && p === "/games") return json(await getGames(env));
      if (req.method === "POST" && p === "/games") return saveGames(req, env);
      if (req.method === "POST" && p === "/games/settle") return settleGames(req, env);
      // Any GET to a pull path is refused outright -- odds can never be spent by a page load.
      if (p.startsWith("/odds/pull")) return json({ error: "Odds pulls must be a manual POST." }, 405);
      return json({ error: "not found" }, 404);
    } catch (e) {
      return json({ error: String(e && e.message || e) }, 500);
    }
  },
};

function date(url) {
  const d = url.searchParams.get("date") || new Date().toISOString().slice(0, 10);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(d)) throw new Error("bad date");
  return d;
}

async function nhlProxy(path, ctx) {
  const cache = caches.default;
  const key = new Request(`https://cache.local/nhl${path}`);
  const hit = await cache.match(key);
  if (hit) return new Response(hit.body, { headers: { "Content-Type": "application/json", ...CORS } });
  const r = await fetch(NHL + path, { headers: { "User-Agent": "hockey-model" } });
  if (!r.ok) return json({ error: `NHL API ${r.status}` }, 502);
  const body = await r.text();
  const res = new Response(body, { headers: { "Content-Type": "application/json", "Cache-Control": "max-age=120", ...CORS } });
  ctx.waitUntil(cache.put(key, res.clone()));
  return new Response(body, { headers: { "Content-Type": "application/json", ...CORS } });
}

// ------------------------------------------------------------------ odds
async function readOdds(env) {
  const [lines, props, meta] = await Promise.all([
    env.HOCKEY_KV.get("odds:lines", "json"),
    env.HOCKEY_KV.get("odds:props", "json"),
    env.HOCKEY_KV.get("odds:meta", "json"),
  ]);
  return { lines: lines || null, props: props || {}, meta: meta || {} };
}

function keys(env) {
  return [env.ODDS_KEY_1, env.ODDS_KEY_2, env.ODDS_KEY_3, env.ODDS_KEY_4].filter(Boolean);
}

// Try keys in rotation; skip any that are out of credits or rejected.
async function oddsFetch(env, path, meta) {
  const ks = keys(env);
  if (!ks.length) throw new Error("No ODDS_KEY secrets set");
  const start = meta.keyIdx || 0;
  let lastErr = "";
  for (let i = 0; i < ks.length; i++) {
    const idx = (start + i) % ks.length;
    const sep = path.includes("?") ? "&" : "?";
    const r = await fetch(`${ODDS}${path}${sep}apiKey=${ks[idx]}`);
    const remaining = r.headers.get("x-requests-remaining");
    meta.remaining = meta.remaining || {};
    if (remaining !== null) meta.remaining[`key${idx + 1}`] = Number(remaining);
    if (r.ok) {
      meta.keyIdx = Number(remaining) < 20 ? (idx + 1) % ks.length : idx;
      meta.lastCost = (meta.lastCost || 0) + Number(r.headers.get("x-requests-last") || 0);
      return r.json();
    }
    lastErr = `key${idx + 1}: ${r.status}`;
    if (![401, 402, 429].includes(r.status)) break;
  }
  throw new Error(`Odds API failed (${lastErr})`);
}

async function pullOdds(req, env) {
  if (req.headers.get("X-Manual-Pull") !== "yes") {
    return json({ error: "Manual pull header missing -- refusing to spend credits." }, 403);
  }
  const body = await req.json().catch(() => ({}));
  const scope = body.scope === "props" ? "props" : "lines";
  const coolKey = `cooldown:${scope}`;
  const last = Number(await env.HOCKEY_KV.get(coolKey) || 0);
  const wait = COOLDOWN_SEC - Math.floor((Date.now() - last) / 1000);
  if (wait > 0) return json({ error: `Cooldown: wait ${wait}s before pulling ${scope} again.`, cooldown: wait }, 429);
  await env.HOCKEY_KV.put(coolKey, String(Date.now()), { expirationTtl: 3600 });

  const meta = (await env.HOCKEY_KV.get("odds:meta", "json")) || {};
  meta.lastCost = 0;
  const now = new Date().toISOString();

  if (scope === "lines") {
    const data = await oddsFetch(env, `/odds?bookmakers=${BOOKS}&markets=${LINE_MARKETS}&oddsFormat=american`, meta);
    await env.HOCKEY_KV.put("odds:lines", JSON.stringify({ pulled_at: now, events: data }));
    meta.lines_at = now;
    await captureClose(env, data, "lines");
  } else {
    let ids = Array.isArray(body.eventIds) ? body.eventIds.slice(0, 20) : [];
    if (!ids.length) {
      const evs = await oddsFetch(env, `/events`, meta); // events list is free
      // only the slate date the app is showing (ET), never tomorrow's games by accident
      const day = /^\d{4}-\d{2}-\d{2}$/.test(body.date || "") ? body.date : null;
      const etDate = iso => new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" }).format(new Date(iso));
      ids = evs.filter(e => new Date(e.commence_time).getTime() > Date.now() && (!day || etDate(e.commence_time) === day)).map(e => e.id).slice(0, 20);
    }
    const props = (await env.HOCKEY_KV.get("odds:props", "json")) || {};
    // drop stale events (already started more than 6h ago)
    for (const [id, ev] of Object.entries(props)) {
      if (new Date(ev.commence_time).getTime() < Date.now() - 6 * 3600 * 1000) delete props[id];
    }
    const pulled = [];
    for (const id of ids) {
      const ev = await oddsFetch(env, `/events/${id}/odds?bookmakers=${BOOKS}&markets=${PROP_MARKETS}&oddsFormat=american`, meta);
      ev.pulled_at = now;
      props[id] = ev;
      pulled.push(ev);
    }
    await env.HOCKEY_KV.put("odds:props", JSON.stringify(props));
    meta.props_at = now;
    await captureClose(env, pulled, "props");
  }
  await env.HOCKEY_KV.put("odds:meta", JSON.stringify(meta));
  return json({ ok: true, scope, cost: meta.lastCost, remaining: meta.remaining, ...(await readOdds(env)) });
}

// For every logged, not-yet-started play, record the newest DraftKings price as its closing line.
async function captureClose(env, events, scope) {
  const log = await getLog(env);
  let changed = false;
  const nowMs = Date.now();
  for (const play of log.plays) {
    if (play.result || play.scope !== scope) continue;
    const ev = events.find(e => e.id === play.event_id);
    if (!ev || new Date(ev.commence_time).getTime() <= nowMs) continue;
    const dk = (ev.bookmakers || []).find(b => b.key === "draftkings");
    const mk = dk && dk.markets.find(m => m.key === play.market);
    if (!mk) continue;
    const o = mk.outcomes.find(o =>
      o.name === play.selection &&
      (play.player ? o.description === play.player : true) &&
      (play.point == null ? true : Number(o.point) === Number(play.point)));
    if (!o) continue;
    play.close_price = o.price;
    play.close_at = new Date().toISOString();
    changed = true;
  }
  if (changed) await env.HOCKEY_KV.put("log", JSON.stringify(log));
}

// ------------------------------------------------------------------ log
async function getLog(env) {
  return (await env.HOCKEY_KV.get("log", "json")) || { plays: [] };
}

async function addPlays(req, env) {
  const { plays = [] } = await req.json();
  const log = await getLog(env);
  const have = new Set(log.plays.map(p => p.id));
  let added = 0;
  for (const p of plays) {
    if (!p.id || have.has(p.id)) continue; // first sighting keeps the opening price
    log.plays.push({ ...p, bet: false, logged_at: new Date().toISOString() });
    have.add(p.id);
    added++;
  }
  if (added) await env.HOCKEY_KV.put("log", JSON.stringify(log));
  return json({ ok: true, added, total: log.plays.length });
}

async function toggleBet(req, env) {
  const { id, bet } = await req.json();
  const log = await getLog(env);
  const p = log.plays.find(x => x.id === id);
  if (!p) return json({ error: "no such play" }, 404);
  p.bet = !!bet;
  await env.HOCKEY_KV.put("log", JSON.stringify(log));
  return json({ ok: true });
}

async function settle(req, env) {
  const { results = [] } = await req.json();
  const log = await getLog(env);
  let n = 0;
  for (const r of results) {
    const p = log.plays.find(x => x.id === r.id);
    if (p && !p.result && ["win", "loss", "push"].includes(r.result)) {
      p.result = r.result;
      p.settled_at = new Date().toISOString();
      n++;
    }
  }
  if (n) await env.HOCKEY_KV.put("log", JSON.stringify(log));
  return json({ ok: true, settled: n });
}

// ------------------------------------------------------------------ game predictions
// One row per game: the normal model, the model + penalties, the market and the tile
// leans, as they stood at the last app visit before puck drop. Used by Record ->
// "Is it helping?". Free: no odds calls.
async function getGames(env) {
  return (await env.HOCKEY_KV.get("games", "json")) || { games: {} };
}
async function saveGames(req, env) {
  const { games = [] } = await req.json();
  const store = await getGames(env);
  const now = Date.now();
  let n = 0;
  for (const g of games) {
    if (!g.id || !g.start || new Date(g.start).getTime() <= now) continue; // frozen at puck drop
    const old = store.games[g.id];
    if (old && old.result) continue;
    store.games[g.id] = { ...g, saved_at: new Date().toISOString() };
    n++;
  }
  // keep the store small: drop settled games older than 400 days
  const cutoff = now - 400 * 86400000;
  for (const [id, g] of Object.entries(store.games)) if (new Date(g.start).getTime() < cutoff) delete store.games[id];
  if (n) await env.HOCKEY_KV.put("games", JSON.stringify(store));
  return json({ ok: true, saved: n });
}
async function settleGames(req, env) {
  const { results = [] } = await req.json();
  const store = await getGames(env);
  let n = 0;
  for (const r of results) {
    const g = store.games[r.id];
    if (g && !g.result && Number.isFinite(r.hs) && Number.isFinite(r.as)) { g.result = { hs: r.hs, as: r.as, ot: !!r.ot }; n++; }
  }
  if (n) await env.HOCKEY_KV.put("games", JSON.stringify(store));
  return json({ ok: true, settled: n });
}
