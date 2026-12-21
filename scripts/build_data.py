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
    lineups = {}
    for t, games in team_games.items():
        # who dressed in each of the team's last 3 games (for the "probably out" check)
        lu = []
        for gid, gdate in games[-3:]:
            b = box.get(gid)
            if not b:
                continue
            side = "homeTeam" if canon(b.get("homeTeam", {}).get("abbrev")) == t else "awayTeam"
            pb = b.get("playerByGameStats", {}).get(side, {})
            sk = [p for k in ("forwards", "defense") for p in pb.get(k, []) if p.get("playerId")]
            ids = [str(p["playerId"]) for p in sk]
            toi = {}
            for p in sk:   # "15:32" -> 15.53 minutes
                try:
                    mm, ss = str(p.get("toi", "")).split(":")
                    toi[str(p["playerId"])] = round(int(mm) + int(ss) / 60, 2)
                except ValueError:
                    pass
            if ids:
                lu.append({"date": gdate, "ids": ids, "toi": toi})
        lineups[t] = lu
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
    return out, lineups


# ---------------------------------------------------------------- ratings
# Team Ratings (display) + penalty rates. Built from MoneyPuck's per-team
# game-by-game files so we can offer Last 5 / Last 10 windows and adjust each
# game for the opponent's full-season level. Falls back to the season summary
# (no windows, no opponent adjustment) if those files can't be fetched.
MP_GBG = "https://moneypuck.com/moneypuck/playerData/careers/gameByGame/regular/teams/{abbr}.csv"
MP_FILE_ABBR = {"LAK": "L.A", "NJD": "N.J", "SJS": "S.J", "TBL": "T.B"}
SITS = ("5on5", "5on4", "4on5")


def fetch_team_games(season: int) -> tuple[dict, list]:
    games: dict[str, list] = {}
    fails = []
    req = ["season", "gameId", "opposingTeam", "gameDate", "situation", "iceTime", "xGoalsFor", "xGoalsAgainst"]
    for t in TEAMS:
        # Try the plain abbreviation first, then MoneyPuck's dotted one (L.A, N.J, S.J, T.B).
        # Keep whichever file actually has this season's games: an old file under the
        # other spelling can exist and silently hold nothing for the current season.
        best, errs = [], []
        for abbr in dict.fromkeys([t, MP_FILE_ABBR.get(t, t)]):
            try:
                rows = read_csv(MP_GBG.format(abbr=abbr), req)
            except RuntimeError as e:
                errs.append(str(e)[:80])
                continue
            by: dict[str, dict] = {}
            for r in rows:
                if int(f(r["season"])) != season or r["situation"] not in SITS:
                    continue
                g = by.setdefault(r["gameId"], {"gid": r["gameId"], "date": r["gameDate"], "opp": canon(r["opposingTeam"])})
                g[r["situation"]] = [f(r["iceTime"]) / 60.0, f(r["xGoalsFor"]), f(r["xGoalsAgainst"])]
            gl = sorted((g for g in by.values() if g["opp"] and all(s in g for s in SITS)), key=lambda g: g["date"])
            if len(gl) > len(best):
                best = gl
            time.sleep(0.1)
        if best:
            games[t] = best
        else:
            fails.append(f"{t}: no {season} games ({'; '.join(errs) or 'files empty for this season'})")
    return games, fails


def raw_rates(glist: list) -> dict:
    s = {k: [0.0, 0.0, 0.0] for k in SITS}
    for g in glist:
        for k in SITS:
            for i in range(3):
                s[k][i] += g[k][i]
    n = len(glist)
    p60 = lambda num, mins: num / mins * 60 if mins > 0 else 0.0
    return {
        "gp": n,
        "es_off": p60(s["5on5"][1], s["5on5"][0]), "es_def": p60(s["5on5"][2], s["5on5"][0]),
        "pp": p60(s["5on4"][1], s["5on4"][0]), "pk": p60(s["4on5"][2], s["4on5"][0]),
        "drawn": s["5on4"][0] / n if n else 0.0, "taken": s["4on5"][0] / n if n else 0.0,
        "es_min": s["5on5"][0] / n if n else 0.0,
    }


def build_ratings(season: int, teams_summary: dict) -> dict:
    games, fails = fetch_team_games(season)
    if len(games) < 28:
        warnings.append(f"game-by-game files unavailable for {len(fails)} teams; ratings use season totals, no windows")
        out = {}
        for t, d in teams_summary.items():
            g = [{"5on5": [d["5on5"]["min"], d["5on5"]["xgf"], d["5on5"]["xga"]],
                  "5on4": [d["5on4"]["min"], d["5on4"]["xgf"], d["5on4"]["xga"]],
                  "4on5": [d["4on5"]["min"], d["4on5"]["xgf"], d["4on5"]["xga"]]}] if all(s in d for s in SITS) else []
            r = raw_rates(g)
            gp = d["all"]["gp"] if "all" in d else 0
            r.update(gp=gp, drawn=(d.get("5on4", {}).get("min", 0) / gp) if gp else 0,
                     taken=(d.get("4on5", {}).get("min", 0) / gp) if gp else 0,
                     es_min=(d.get("5on5", {}).get("min", 0) / gp) if gp else 0)
            out[t] = r
        return {"opp_adjusted": False, "windows": {"season": out}, "league": league_of(out)}
    if fails:
        warnings.append(f"game-by-game missing for: {', '.join(x.split(':')[0] for x in fails)} — their ratings use season totals")
    typical = sorted(len(gl) for gl in games.values())[len(games) // 2]
    short = [t for t, gl in games.items() if len(gl) < typical - 6]
    if short:
        warnings.append(f"game-by-game looks short for: {', '.join(short)} (vs ~{typical} games for most teams)")

    season_raw = {t: raw_rates(gl) for t, gl in games.items()}
    lg = league_of(season_raw)

    def adjusted(glist: list) -> dict:
        # Each game is judged against what that opponent usually does (full season).
        a = {"es_f": 0.0, "es_a": 0.0, "es_m": 0.0, "pp_f": 0.0, "pp_m": 0.0, "pk_a": 0.0, "pk_m": 0.0, "dr": 0.0, "tk": 0.0}
        for g in glist:
            o = season_raw.get(g["opp"])
            if not o:
                continue
            es, pp, pk = g["5on5"], g["5on4"], g["4on5"]
            a["es_m"] += es[0]
            a["es_f"] += es[1] - es[0] / 60 * (o["es_def"] - lg["es"])
            a["es_a"] += es[2] - es[0] / 60 * (o["es_off"] - lg["es"])
            a["pp_m"] += pp[0]; a["pp_f"] += pp[1] - pp[0] / 60 * (o["pk"] - lg["pp"])
            a["pk_m"] += pk[0]; a["pk_a"] += pk[2] - pk[0] / 60 * (o["pp"] - lg["pp"])
            a["dr"] += pp[0] - (o["taken"] - lg["pp_min"])
            a["tk"] += pk[0] - (o["drawn"] - lg["pp_min"])
        n = len(glist)
        p60 = lambda x, m: x / m * 60 if m > 0 else 0.0
        return {"gp": n, "es_off": p60(a["es_f"], a["es_m"]), "es_def": p60(a["es_a"], a["es_m"]),
                "pp": p60(a["pp_f"], a["pp_m"]), "pk": p60(a["pk_a"], a["pk_m"]),
                "drawn": a["dr"] / n if n else 0.0, "taken": a["tk"] / n if n else 0.0,
                "es_min": a["es_m"] / n if n else 0.0,
                "from": glist[0]["date"] if glist else None, "to": glist[-1]["date"] if glist else None}

    windows = {"season": {t: adjusted(gl) for t, gl in games.items()}}
    for t in TEAMS:
        if t not in windows["season"] and t in teams_summary and all(s in teams_summary[t] for s in SITS):
            d = teams_summary[t]
            r = raw_rates([{s: [d[s]["min"], d[s]["xgf"], d[s]["xga"]] for s in SITS}])
            gp = d["all"]["gp"]
            r.update(gp=gp, drawn=d["5on4"]["min"] / gp, taken=d["4on5"]["min"] / gp, es_min=d["5on5"]["min"] / gp, fallback=True)
            windows["season"][t] = r
    for n in (5, 10):
        if min(len(gl) for gl in games.values()) > n:   # before that, a window IS the season
            windows[str(n)] = {t: adjusted(gl[-n:]) for t, gl in games.items()}
    through = max(gl[-1]["date"] for gl in games.values() if gl)
    return {"opp_adjusted": True, "windows": windows, "league": lg, "through": through}


def league_of(rates: dict) -> dict:
    v = [r for r in rates.values() if r.get("gp")]
    if not v:
        raise RuntimeError("no team rates to build a league average from")
    avg = lambda k: sum(r[k] for r in v) / len(v)
    return {"es": avg("es_off"), "pp": avg("pp"), "pp_min": avg("drawn"), "es_min": avg("es_min")}


# ---------------------------------------------------------------- names
def fix_names(skaters: dict, goalies: dict) -> dict:
    """MoneyPuck drops accented letters (Välimäki -> 'Vlimki', Stützle -> 'Sttzle').
    The NHL's own rosters keep them, and both sources use the same NHL player IDs,
    so names are replaced by ID. Also catches trades: the roster team wins.
    Fail-soft: a roster that won't load leaves MoneyPuck's name in place."""
    roster: dict[str, tuple[str, str]] = {}
    fails = []
    for t in TEAMS:
        try:
            r = get_json(f"{NHL}/roster/{t}/current")
        except RuntimeError:
            fails.append(t)
            continue
        for grp in ("forwards", "defensemen", "goalies"):
            for p in r.get(grp, []):
                first = (p.get("firstName") or {}).get("default", "")
                last = (p.get("lastName") or {}).get("default", "")
                if p.get("id") and (first or last):
                    roster[str(p["id"])] = (f"{first} {last}".strip(), t)
        time.sleep(0.1)
    if fails:
        warnings.append(f"NHL rosters unavailable for {', '.join(fails)}: their names may be missing accents")
    renamed, moved = [], []
    for book in (skaters, goalies):
        for pid, rec in book.items():
            hit = roster.get(str(pid))
            if not hit:
                continue
            name, team = hit
            if name and name != rec["name"]:
                renamed.append(f"{rec['name']} -> {name}")
                rec["name"] = name
            if team != rec.get("team"):
                moved.append(f"{name} {rec.get('team')}->{team}")
                rec["team"] = team
    if moved:
        warnings.append(f"team changed per NHL roster (trades/waivers): {', '.join(moved[:8])}")
    return {"rostered": len(roster), "renamed": len(renamed), "renamed_sample": renamed[:12], "moved": moved[:20]}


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
    starters, lineups = build_starters()
    names = fix_names(skaters, goalies)
    ratings = build_ratings(season, teams)
    meta = {
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "season": season,
        "counts": {"teams": len(teams), "goalies": len(goalies),
                   "skaters": len(skaters), "starter_teams": len(starters)},
        "pos_means": pos_means,
        "names": names,
        "warnings": warnings[:50],
        "credit": "Shot and expected-goals data from MoneyPuck.com",
    }
    write("teams.json", teams)
    write("goalies.json", goalies)
    write("skaters.json", skaters)
    write("starters.json", starters)
    write("ratings.json", ratings)
    write("lineups.json", lineups)
    write("meta.json", meta)
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RuntimeError as e:
        print(f"BUILD FAILED: {e}", file=sys.stderr)
        sys.exit(1)
