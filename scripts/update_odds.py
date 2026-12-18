"""Pull FantasyPros title odds and matchups for the league and write site/odds.json.

Needs the league key (Settings > Secrets > FP_LEAGUE_KEY). No FantasyPros login is used.
Lines are rebuilt from the latest FantasyPros numbers on every run.
"""
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

KEY = os.environ.get("FP_LEAGUE_KEY", "").strip()
PAGES_URL = os.environ.get("PAGES_URL", "").rstrip("/")
BOOK_URL = os.environ.get("BOOK_URL", "").rstrip("/")   # the bet server; it serves the odds to the site
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "site", "odds.json")
SEED = os.path.join(ROOT, "data", "seed.json")

FUTURES_CUT = 1.25    # estimated sportsbook futures overround
GAME_CUT = 1.0476     # -110 / -110 two-way market
OFF_BOARD = 0.985     # take a moneyline off the board past this chance (after the cut)

STANDINGS = "https://projected-standings.fantasypros.com/api/getProjectedStandings?key={key}&fast"
MATCHUP = ("https://mpbnfl.fantasypros.com/json/matchups?matchups=&key={key}"
           "&teamId={team}&includePropBet=true&from=web")


def get_json(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (league-odds updater)",
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def american(p):
    """Probability (cut included) -> American odds, rounded the way a book posts them."""
    if p >= 0.5:
        v = 100 * p / (1 - p)
        return -int(math.ceil(v / 5 - 1e-9) * 5)
    v = 100 * (1 - p) / p
    step = 50 if v >= 1000 else 5
    return int(math.floor(v / step + 1e-9) * step)


def half(x):
    return math.floor(x * 2 + 0.5) / 2


def pct(s):
    try:
        return float(str(s).strip().rstrip("%"))
    except ValueError:
        return 0.0


def load_seed():
    try:
        with open(SEED) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def load_previous():
    """Last published odds.json (to track line moves and keep the last good numbers).

    If it can't be read, stop without publishing so a hiccup never replaces the board
    with old seed numbers; the next run will try again.
    """
    source = f"{BOOK_URL}/odds" if BOOK_URL else (f"{PAGES_URL}/odds.json" if PAGES_URL else None)
    if not source:
        return load_seed()
    for attempt in range(3):
        try:
            return get_json(f"{source}?t={int(datetime.now().timestamp())}", timeout=20)
        except Exception as e:
            print(f"couldn't read the published odds.json ({e.__class__.__name__}), attempt {attempt + 1}")
            time.sleep(5)
    sys.exit("couldn't read the published odds.json; leaving the board as it is")


def build_futures(standings, prev):
    prev_by_team = {t["team"]: t for t in prev.get("champ", [])}
    live, out = [], []
    for s in standings:
        name = s["teamName"].strip()
        row = {
            "id": s["teamId"],
            "team": name,
            "record": f'{s["wins_current"]}-{s["losses_current"]}' + (f'-{s["ties_current"]}' if s.get("ties_current") else ""),
            "proj_record": f'{s["wins_proj"]}-{s["losses_proj"]}' + (f'-{s["ties_proj"]}' if s.get("ties_proj") else ""),
            "pct": pct(s["championship_odds"]),
        }
        if row["pct"] <= 0:
            out.append(name)
            continue
        row["line"] = american(row["pct"] / 100 * FUTURES_CUT)
        old = prev_by_team.get(name)
        if old and old.get("pct") is not None and old["pct"] != row["pct"]:
            row["prev_line"] = old.get("line")   # chance moved this run
        elif old:
            row["prev_line"] = old.get("prev_line")  # carry the last move forward
        live.append(row)
    live.sort(key=lambda r: -r["pct"])
    return live, out


def game_side(t, p):
    side = {"id": t["id"], "team": t["name"].strip(), "record": t.get("record", ""),
            "proj": round(float(t["new_proj"]), 2), "points": round(float(t.get("points") or 0), 2),
            "win": round(p * 100, 1)}
    pc = p * GAME_CUT
    side["ml"] = None if pc >= OFF_BOARD or pc <= (1 - OFF_BOARD) else american(pc)
    return side


def build_games(team_ids, champ_pct, alive, prev=None):
    """Matchups between playoff teams only; games involving an eliminated team are left off."""
    games, seen, failed = [], set(), set()
    for tid in team_ids:
        j = None
        for attempt in range(3):
            try:
                j = get_json(MATCHUP.format(key=urllib.parse.quote(KEY, safe=""), team=tid))
                break
            except Exception as e:
                print(f"matchup for team {tid} failed ({e.__class__.__name__}), attempt {attempt + 1}")
                time.sleep(2)
        if j is None:
            failed.add(tid)
            continue
        m = (j.get("matchups") or {}).get("optimized_optimized")
        if not m or not m.get("team1") or not m.get("team2"):
            continue
        pair = tuple(sorted([m["team1"]["id"], m["team2"]["id"]]))
        if pair in seen:
            continue
        seen.add(pair)
        if not (pair[0] in alive and pair[1] in alive):
            continue
        status = m.get("status", "")
        if status == "finished":
            state = "final"
        elif m.get("isPreGame") or status != "inProgress":
            state = "pregame"
        else:
            state = "live"
        wp = m.get("win_probability")
        p = 0.5 if wp is None else float(wp)
        a, b = game_side(m["team1"], p), game_side(m["team2"], 1 - p)
        if a["ml"] is None or b["ml"] is None:  # lopsided game: take both sides off the board
            a["ml"] = b["ml"] = None
        gap = half(abs(a["proj"] - b["proj"]))
        a["spread"] = 0 if gap == 0 else (-gap if a["proj"] > b["proj"] else gap)
        b["spread"] = -a["spread"]
        games.append({"state": state, "total": half(a["proj"] + b["proj"]), "a": a, "b": b,
                      "weight": max(champ_pct.get(a["team"], 0), champ_pct.get(b["team"], 0))})
    # If FantasyPros didn't answer for a team this run, keep that game's last lines instead of
    # dropping it from the board for a cycle.
    for g in (prev or {}).get("games", []):
        p = tuple(sorted([g["a"]["id"], g["b"]["id"]]))
        if p in seen or g.get("state") == "final" or not (p[0] in alive and p[1] in alive):
            continue
        if p[0] in failed or p[1] in failed:
            seen.add(p)
            keep = {k: v for k, v in g.items() if k != "gid"}
            keep["weight"] = max(champ_pct.get(g["a"]["team"], 0), champ_pct.get(g["b"]["team"], 0))
            games.append(keep)
            print(f"kept last lines for {g['a']['team']} vs {g['b']['team']} (no answer this run)")
    order = {"pregame": 0, "live": 1, "final": 2}
    games.sort(key=lambda g: (order[g["state"]], -g["weight"]))
    for g in games:
        g.pop("weight")
    return games


def pair_of(g):
    return tuple(sorted([g["a"]["id"], g["b"]["id"]]))


def assign_ids_and_results(games, prev, now):
    """Give each game a stable id (kept across runs while it is open) and save final scores.

    Final scores are kept in `results` so bets can still be graded after FantasyPros
    moves on to the next week.
    """
    open_ids, any_ids = {}, {}
    for g in prev.get("games", []):
        if g.get("gid"):
            any_ids[pair_of(g)] = g["gid"]
            if g.get("state") != "final":
                open_ids[pair_of(g)] = g["gid"]
    day = now[:10]
    for g in games:
        p = pair_of(g)
        if p in open_ids:
            g["gid"] = open_ids[p]
        elif g["state"] == "final" and p in any_ids:
            g["gid"] = any_ids[p]
        else:
            gid, n = f"{p[0]}-{p[1]}-{day}", 2
            while gid in (prev.get("results") or {}):  # never reuse the id of a finished game
                gid, n = f"{p[0]}-{p[1]}-{day}-{n}", n + 1
            g["gid"] = gid
    results = dict(prev.get("results") or {})
    for g in games:
        if g["state"] == "final":
            results[g["gid"]] = {"a": {"id": g["a"]["id"], "team": g["a"]["team"], "points": g["a"]["points"]},
                                 "b": {"id": g["b"]["id"], "team": g["b"]["team"], "points": g["b"]["points"]},
                                 "at": results.get(g["gid"], {}).get("at", now)}
    keep = sorted(results.items(), key=lambda kv: kv[1]["at"], reverse=True)[:60]
    return dict(keep)


def oidc_token():
    """GitHub-signed token proving this run comes from this repo's workflow (needs id-token: write)."""
    url, tok = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL"), os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not url or not tok:
        sys.exit("no GitHub OIDC token available; can't send the odds to the bet server")
    req = urllib.request.Request(url + "&audience=chud-book", headers={"Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))["value"]


def push_to_book(result):
    body = json.dumps(result, ensure_ascii=False).encode("utf-8")
    for attempt in range(3):
        try:
            req = urllib.request.Request(f"{BOOK_URL}/odds", data=body, method="POST", headers={
                "Authorization": f"Bearer {oidc_token()}", "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0 (league-odds updater)"})
            with urllib.request.urlopen(req, timeout=20) as r:
                print(f"sent the odds to the bet server ({r.status})")
                return
        except Exception as e:
            print(f"sending the odds to the bet server failed ({e}), attempt {attempt + 1}")
            time.sleep(3)
    sys.exit("couldn't send the odds to the bet server")


def main():
    if not KEY:
        sys.exit("FP_LEAGUE_KEY is not set: add it under Settings > Secrets and variables > Actions")
    prev = load_previous()
    data = get_json(STANDINGS.format(key=urllib.parse.quote(KEY, safe="")))
    standings = data.get("standings") or []
    if not standings:
        sys.exit("FantasyPros returned no standings; keeping the last published odds")
    if not all("championship_odds" in s for s in standings):
        # The quick feed sometimes answers before the title odds are ready; try the full feed.
        full = STANDINGS.replace("&fast", "").format(key=urllib.parse.quote(KEY, safe=""))
        for attempt in range(3):
            time.sleep(3)
            try:
                d2 = get_json(full, timeout=60)
            except Exception as e:
                print(f"full feed failed ({e.__class__.__name__}), attempt {attempt + 1}")
                continue
            s2 = d2.get("standings") or []
            if s2 and all("championship_odds" in s for s in s2):
                print("quick feed had no title odds; using the full feed")
                data, standings = d2, s2
                break

    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    changed = prev.get("changed")
    if all("championship_odds" in s for s in standings):
        champ, out = build_futures(standings, prev)
        if [(r["team"], r["pct"]) for r in champ] != [(r["team"], r.get("pct")) for r in prev.get("champ", [])]:
            changed = now
    else:
        # FantasyPros is mid-recalculation (title odds missing): keep the last good futures.
        # A posted board whose rows have no team ids is not trustworthy, so use the seed then.
        keep = prev.get("champ") or []
        if not keep or not all(r.get("id") for r in keep):
            keep = load_seed().get("champ") or []
        if not keep:
            sys.exit("FantasyPros returned no title odds and there is nothing good to fall back on")
        print("title odds missing from FantasyPros this run; keeping the last good futures")
        ids = {s["teamName"].strip(): s["teamId"] for s in standings}
        champ = [dict(r, id=r.get("id") or ids.get(r["team"])) for r in keep]
        live_ids = {r["id"] for r in champ}
        out = [s["teamName"].strip() for s in standings if s["teamId"] not in live_ids]
    champ_pct = {r["team"]: r["pct"] for r in champ}
    alive = {r.get("id") for r in champ}
    games = build_games([s["teamId"] for s in standings if s["teamId"] in alive], champ_pct, alive, prev)
    results = assign_ids_and_results(games, prev, now)
    sig = lambda d: ([(r.get("team"), r.get("pct")) for r in d.get("champ", [])],
                     [(g.get("gid"), g["a"].get("spread"), g["a"].get("ml"), g["b"].get("ml"), g.get("total"))
                      for g in d.get("games", [])])
    if sig({"champ": champ, "games": games}) != sig(prev):  # any futures or matchup line moved
        changed = now
    out_ids = [s["teamId"] for s in standings if s["teamId"] not in alive]

    result = {
        "checked": now,
        "changed": changed or now,
        "playoff_teams": data.get("playoffsTeam"),
        "champ": champ,
        "out": out,
        "out_ids": out_ids,
        "games": games,
        "results": results,
        "cuts": {"futures": FUTURES_CUT - 1, "games": round(GAME_CUT - 1, 4)},
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    if BOOK_URL:
        push_to_book(result)
    print(f"wrote {len(champ)} futures, {len(out)} eliminated, {len(games)} games")
    for r in champ:
        print(f'  {r["team"]:<24} {r["pct"]:>5.1f}%  {r["line"]:+d}')


if __name__ == "__main__":
    main()
