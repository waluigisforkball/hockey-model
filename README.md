# Hockey Model

NHL betting model: slate board, game drill-down, team ratings, and a record that tracks closing lines. Sister app to the baseball model and football-model.

## Setup (one time)

1. **Repo:** create `hockey-model` on GitHub and upload everything in this folder. Turn on GitHub Pages (main branch, root).
2. **Worker:** create a Worker named `nhl-data`, paste in `worker/worker.js`.
   - Create a KV namespace, bind it as `HOCKEY_KV`.
   - Add secrets `ODDS_KEY_1` through `ODDS_KEY_4` (the same keys you already use).
   - If the Worker URL isn't `nhl-data.billywitchdoctordfs.workers.dev`, update `CFG.WORKER` at the top of the script in `index.html`.
3. **First data build:** in the repo, go to Actions → "Nightly data build" → Run workflow. After that it runs on its own every morning around 5am ET.

## Odds credits

Odds are **only** pulled when you press **Pull lines** (about 3 credits) or **Pull props** (about 3 per game). Each one asks you to confirm first.

- Page loads, the nightly build, and settling results never touch The Odds API.
- The Worker refuses any pull that doesn't come from those buttons.
- Pulls have a 90-second cooldown, so a double-tap can't spend credits twice.

## What's new in v1.1

- **Football look:** same layout, colors and tabs as the NFL model (Edges / Slate / Team Ratings / Record).
- **Team Ratings:** Grid, Table, Cards and Matchups views, built from Last 5 / Last 10 / Season. Every number is goals per game vs average.
- **Penalties:** power-play tiles count how often each team draws and takes penalties.
- **Model + penalties:** a second version of the model runs alongside the normal one. Picks use the normal model unless you flip "Use penalties in picks" on the Edges tab.
- **Is it helping?** (Record tab): each time you open the app before puck drop, it saves both models' predictions, the market's and the tile leans (free, no credits). "Settle finished games" scores them all against real results.

## Files

- `index.html`: the app
- `worker/worker.js`: NHL proxy, odds cache, play log
- `scripts/build_data.py` and `.github/workflows/nightly.yml`: the nightly stats build (MoneyPuck + NHL)
- `data/`: written by the nightly build. Don't edit by hand.

Data credit: MoneyPuck.com (free for non-commercial use, with credit).
