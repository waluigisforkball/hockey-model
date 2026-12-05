#!/usr/bin/env python3
"""
Nightly data build for hockey-model.

Pulls MoneyPuck season-summary CSVs (teams, skaters, goalies) and recent
starting goalies from the NHL's free API, then writes small JSON files the
app reads. Never touches The Odds API -- odds are manual-pull only.

Fails loudly (non-zero exit, nothing written) if a source is missing columns
or comes back short, so a bad night never silently overwrites good data.
"""
from __future__ import annotations

import csv
import io
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone, date

OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
UA = "hockey-model nightly build (github.com/waluigisforkball/hockey-model)"
MP_BASE = "https://moneypuck.com/moneypuck/playerData/seasonSummary/{season}/regular/{kind}.csv"
NHL = "https://api-web.nhle.com/v1"

# One canonical abbreviation per team (NHL API style). Every source gets
# mapped through this -- the MLB TEAM_MAP lesson.
TEAMS = ["ANA","BOS","BUF","CGY","CAR","CHI","COL","CBJ","DAL","DET","EDM","FLA",
         "LAK","MIN","MTL","NSH","NJD","NYI","NYR","OTT","PHI","PIT","SJS","SEA",
         "STL","TBL","TOR","UTA","VAN","VGK","WSH","WPG"]
ALIASES = {"L.A": "LAK", "N.J": "NJD", "S.J": "SJS", "T.B": "TBL",
           "LA": "LAK", "NJ": "NJD", "SJ": "SJS", "TB": "TBL", "ARI": "UTA"}

warnings: list[str] = []


def canon(abbr: str) -> str | None:
    a = (abbr or "").strip().upper()
    a = ALIASES.get(a, a)
    return a if a in TEAMS else None


def get(url: str, tries: int = 3) -> bytes:
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"fetch failed: {url} ({last})")


def get_json(url: str):
    return json.loads(get(url).decode("utf-8"))


def read_csv(url: str, required: list[str]) -> list[dict]:
    rows = list(csv.DictReader(io.StringIO(get(url).decode("utf-8-sig"))))
    if not rows:
        raise RuntimeError(f"empty CSV: {url}")
    missing = [c for c in required if c not in rows[0]]
    if missing:
        raise RuntimeError(f"{url} missing columns {missing}; has {list(rows[0])[:40]}")
    return rows


def f(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def season_start_year(today: date) -> int:
    # NHL season starting in fall belongs to that calendar year (2026-27 -> 2026)
    return today.year if today.month >= 9 else today.year - 1


# ---------------------------------------------------------------- teams
def build_teams(season: int) -> dict:
    req = ["team", "situation", "games_played", "iceTime", "xGoalsFor", "xGoalsAgainst",
           "goalsFor", "goalsAgainst", "shotsOnGoalFor", "shotsOnGoalAgainst"]
    rows = read_csv(MP_BASE.format(season=season, kind="teams"), req)
    out: dict[str, dict] = {}
    for r in rows:
        t = canon(r["team"])
        if not t:
            warnings.append(f"teams.csv: unmapped team '{r['team']}'")
            continue
        sit = r["situation"]
        if sit not in ("all", "5on5", "5on4", "4on5"):
            continue
        mins = f(r["iceTime"]) / 60.0
        d = out.setdefault(t, {"team": t})
        d[sit] = {
            "gp": int(f(r["games_played"])),
            "min": round(mins, 1),
            "xgf": f(r["xGoalsFor"]), "xga": f(r["xGoalsAgainst"]),
            "gf": f(r["goalsFor"]), "ga": f(r["goalsAgainst"]),
            "sogf": f(r["shotsOnGoalFor"]), "soga": f(r["shotsOnGoalAgainst"]),
        }
    missing = [t for t in TEAMS if t not in out or "all" not in out[t]]
    if len(missing) > 2:
        raise RuntimeError(f"teams.csv short: missing {missing}")
    if missing:
        warnings.append(f"teams missing from MoneyPuck: {missing}")
    return out


# ---------------------------------------------------------------- players
def load_players(season: int, kind: str, req: list[str]) -> list[dict]:
    try:
        return [r for r in read_csv(MP_BASE.format(season=season, kind=kind), req)
                if r["situation"] == "all"]
    except RuntimeError as e:
        warnings.append(f"{kind} {season}: {e}")
        return []


def build_goalies(season: int) -> dict:
    req = ["playerId", "name", "team", "situation", "games_played", "icetime",
           "xGoals", "goals", "ongoal"]
    cur = load_players(season, "goalies", req)
    if len(cur) < 40:
        raise RuntimeError(f"goalies.csv {season} short ({len(cur)} rows)")
    prev = {r["playerId"]: r for r in load_players(season - 1, "goalies", req)}
    out = {}
    for r in cur:
        pid = r["playerId"]
        p = prev.get(pid)
        out[pid] = {
            "id": pid, "name": r["name"], "team": canon(r["team"]),
            "gp": int(f(r["games_played"])),
            # current season counts fully, last season at half weight
            "shots": f(r["ongoal"]) + (0.5 * f(p["ongoal"]) if p else 0.0),
            "gsax": (f(r["xGoals"]) - f(r["goals"]))
                    + (0.5 * (f(p["xGoals"]) - f(p["goals"])) if p else 0.0),
            "cur_shots": f(r["ongoal"]),
            "cur_gsax": round(f(r["xGoals"]) - f(r["goals"]), 2),
        }
    return out


def build_skaters(season: int) -> tuple[dict, dict]:
    req = ["playerId", "name", "team", "position", "situation", "games_played",
           "icetime", "I_F_shotsOnGoal", "I_F_goals", "I_F_points"]
    cur = load_players(season, "skaters", req)
    if len(cur) < 400:
        raise RuntimeError(f"skaters.csv {season} short ({len(cur)} rows)")
    prev = {r["playerId"]: r for r in load_players(season - 1, "skaters", req)}
    out = {}
    pos_tot = {"F": [0.0, 0.0, 0.0, 0.0], "D": [0.0, 0.0, 0.0, 0.0]}  # min, sog, g, pts
    for r in cur:
        pid = r["playerId"]
        gp = int(f(r["games_played"]))
        mins = f(r["icetime"]) / 60.0
        grp = "D" if r["position"] == "D" else "F"
        p = prev.get(pid)
        pm = 0.5 * f(p["icetime"]) / 60.0 if p else 0.0
        rec = {
            "id": pid, "name": r["name"], "team": canon(r["team"]), "pos": r["position"],
            "grp": grp, "gp": gp,
            "toi": round(mins / gp, 2) if gp else 0.0,   # current-season TOI per game
            "min": round(mins + pm, 1),                  # weighted minutes for rates
            "sog": f(r["I_F_shotsOnGoal"]) + (0.5 * f(p["I_F_shotsOnGoal"]) if p else 0.0),
            "g": f(r["I_F_goals"]) + (0.5 * f(p["I_F_goals"]) if p else 0.0),
            "pts": f(r["I_F_points"]) + (0.5 * f(p["I_F_points"]) if p else 0.0),
        }
        out[pid] = rec
        t = pos_tot[grp]
        t[0] += mins; t[1] += f(r["I_F_shotsOnGoal"]); t[2] += f(r["I_F_goals"]); t[3] += f(r["I_F_points"])
    means = {g: {"sog60": v[1] / v[0] * 60, "g60": v[2] / v[0] * 60, "pts60": v[3] / v[0] * 60}
             for g, v in pos_tot.items() if v[0] > 0}
    return out, means


# ---------------------------------------------------------------- starters
def build_starters() -> dict:
    """Last 10 completed games per team: who started in goal."""
    team_games: dict[str, list] = {}
    game_ids: set[int] = set()
    for t in TEAMS:
        try:
            sched = get_json(f"{NHL}/club-schedule-season/{t}/now")
        except RuntimeError as e:
            warnings.append(f"schedule {t}: {e}")
            continue
        done = [g for g in sched.get("games", [])
                if g.get("gameState") in ("OFF", "FINAL") and g.get("gameType") == 2]
        done = done[-10:]
        team_games[t] = [(g["id"], g.get("gameDate")) for g in done]
        game_ids.update(g["id"] for g in done)
        time.sleep(0.1)

    box: dict[int, dict] = {}
    for gid in sorted(game_ids):
        try:
            box[gid] = get_json(f"{NHL}/gamecenter/{gid}/boxscore")
        except RuntimeError as e:
            warnings.append(f"boxscore {gid}: {e}")
        time.sleep(0.1)

    out = {}
    for t, games in team_games.items():
        starts = []
        for gid, gdate in games:
            b = box.get(gid)
            if not b:
                continue
            side = "homeTeam" if canon(b.get("homeTeam", {}).get("abbrev")) == t else "awayTeam"
            goalies = b.get("playerByGameStats", {}).get(side, {}).get("goalies", [])
            if not goalies:
                continue
            st = [g for g in goalies if g.get("starter")]
            if not st:  # fallback: most ice time
                st = sorted(goalies, key=lambda g: g.get("toi", "00:00"), reverse=True)[:1]
            g = st[0]
            starts.append({"date": gdate, "id": str(g.get("playerId")),
                           "name": (g.get("name") or {}).get("default", "")})
        out[t] = starts
    if len(out) < 30:
        warnings.append(f"starters: only {len(out)} teams")
    return out


def write(name: str, obj) -> None:
    path = os.path.join(OUT_DIR, name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, separators=(",", ":"))
    os.replace(tmp, path)


def main() -> int:
    os.makedirs(OUT_DIR, exist_ok=True)
    season = int(os.environ.get("SEASON") or season_start_year(datetime.now(timezone.utc).date()))
    # Build everything in memory first; only write if all required pieces succeed.
    teams = build_teams(season)
    goalies = build_goalies(season)
    skaters, pos_means = build_skaters(season)
    starters = build_starters()
    meta = {
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "season": season,
        "counts": {"teams": len(teams), "goalies": len(goalies),
                   "skaters": len(skaters), "starter_teams": len(starters)},
        "pos_means": pos_means,
        "warnings": warnings[:50],
        "credit": "Shot and expected-goals data from MoneyPuck.com",
    }
    write("teams.json", teams)
    write("goalies.json", goalies)
    write("skaters.json", skaters)
    write("starters.json", starters)
    write("meta.json", meta)
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RuntimeError as e:
        print(f"BUILD FAILED: {e}", file=sys.stderr)
        sys.exit(1)
