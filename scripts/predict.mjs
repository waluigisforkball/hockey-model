#!/usr/bin/env node
/**
 * Automatic predictions + grading for hockey-model. Runs in GitHub Actions.
 *
 *   node scripts/predict.mjs save     save tonight's predictions (before puck drop)
 *   node scripts/predict.mjs settle   grade finished games and logged plays
 *
 * One copy of the model: this loads index.html's own script into a sandbox and
 * calls the same functions the page uses. Nothing here calls The Odds API — it only
 * reads the odds already cached in the Worker by your manual pulls (free).
 */
import fs from 'node:fs';
import vm from 'node:vm';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const mode = process.argv[2];
if (!['save', 'settle'].includes(mode)) { console.error('usage: predict.mjs save|settle'); process.exit(2); }

const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
const m = html.match(/<script>([\s\S]*?)<\/script>/);
if (!m) throw new Error('could not find the page script in index.html');
const ctx = { fetch, console, URL, URLSearchParams, setTimeout, Intl, Date, Math, JSON, Promise };
vm.createContext(ctx);
vm.runInContext(m[1] + `\n;globalThis.__hm = { S, CFG, hmInit, compute, loadSlate, snapshot, settleAll, jget, jpost, started };`, ctx,
                { filename: 'index.html' });
ctx.render = () => {};                                          // no page here
ctx.toast = (msg, bad) => console.log((bad ? 'ERROR ' : '') + msg);
const H = ctx.__hm;
if (process.env.WORKER_URL) H.CFG.WORKER = process.env.WORKER_URL;

const read = f => JSON.parse(fs.readFileSync(path.join(ROOT, 'data', f), 'utf8'));
const opt = f => { try { return read(f); } catch { return {}; } };

if (mode === 'save') {
  const d = { teams: read('teams.json'), goalies: read('goalies.json'), skaters: read('skaters.json'),
              starters: read('starters.json'), meta: read('meta.json'), ratings: read('ratings.json'), lineups: opt('lineups.json') };
  H.hmInit(d);
  H.S.odds = await H.jget('/odds');                             // cached odds: free
  await H.loadSlate();
  H.compute();
  const games = H.S.games.filter(g => !H.started(g)).map(H.snapshot).filter(Boolean);
  console.log(`${H.S.date}: ${H.S.games.length} games on the slate, ${games.length} not started yet`);
  if (games.length) {
    const r = await H.jpost('/games', { games });
    console.log(`saved ${r.saved} predictions`);
  }
} else {
  H.S.log = await H.jget('/log');
  H.S.gl = await H.jget('/games');
  await H.settleAll();
}
