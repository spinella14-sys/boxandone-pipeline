#!/usr/bin/env python3
"""
ingest_college.py — men's Division I college basketball, from ESPN.

Every D-I game since 2008-09: the game, both teams' box scores, every
player's line, and the play-by-play (with shot locations from about 2012-13
on). ESPN answers from GitHub as well as the Mac, needs no key, and its
athlete ids are stable, so a player is matched once and stays matched.

Three steps, kept apart so the long backfill never touches the database:

  fetch     ESPN -> R2. A season's scoreboards (every date, November to
            mid-April) and each final game's summary, parsed into season
            files. Resumable: games already held are not fetched again.
            No database; safe to run on several machines at once.
  resolve   ESPN athletes -> our players. Needs the working database, so it
            runs inside the nightly (or on the Mac with the lock held).
              - an ESPN id we already know: that player
              - a name shared with someone on file who has no ESPN id yet:
                linked when his school matches the team, otherwise staged for
                the Review tool (most share a name with an NBA player)
              - anyone else on a Division I team: a new player
            Opponents from outside Division I keep their lines but get no
            player record.
  export    season files + the id map -> what the site reads: each season's
            player totals, every college player's career file, the player and
            team lists. No database.

Files on R2, under v2/college/:
  seasons/{s}/games.parquet         one row per game
  seasons/{s}/teams.parquet         teams seen that season (name, colours, conference)
  seasons/{s}/team_game.parquet     each team's box score
  seasons/{s}/player_game.parquet   each player's line, by ESPN athlete id
  seasons/{s}/pbp/{YYYY-MM}.parquet the play-by-play, a month per file
  seasons/{s}/player_season.parquet season totals by player and team (export)
  players.parquet                   every college player we hold: our id, ESPN id,
                                    name, teams, seasons (resolve + export)
  ../players/{player_id}/college.parquet   his college game log (export)

    python3 ingest_college.py fetch --season 2008-09          # a whole season
    python3 ingest_college.py fetch --season 2026-27 --recent # the nightly: last 4 days
    python3 ingest_college.py resolve --seasons 2008-09:2026-27
    python3 ingest_college.py export --seasons 2008-09:2026-27
    python3 ingest_college.py nightly                         # all three: this season, plus up to
                                                              # three seasons a backfill added
    python3 ingest_college.py sample --game 401925704         # one game, parsed, nothing written
"""
import argparse
import csv
import os
import re
import sys
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
os.chdir(HOME)

ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball"
PREFIX = "v2/college"
FIRST = "2008-09"
WORKERS = 4
D1_MIN_GAMES = 8          # a team seen this often in a season is Division I
TYPES = {1: "preseason", 2: "regular", 3: "postseason", 4: "offseason"}

# ---------------------------------------------------------------------------
# plumbing
# ---------------------------------------------------------------------------


def load_env():
    path = os.path.join(HOME, ".env")
    if os.path.exists(path):
        for line in open(path):
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.strip().split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def s3c():
    import boto3
    load_env()
    return boto3.client("s3", endpoint_url=os.environ["R2_ENDPOINT_URL"],
                        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
                        region_name="auto"), os.environ["R2_BUCKET_NAME"]


def season_label(y):
    return "%d-%02d" % (y, (y + 1) % 100)


def seasons_from(spec):
    lo, hi = spec.split(":") if ":" in spec else (spec, spec)
    return [season_label(y) for y in range(int(lo[:4]), int(hi[:4]) + 1)]


def current_season():
    d = date.today()
    return season_label(d.year if d.month >= 7 else d.year - 1)


def season_dates(season):
    y = int(season[:4])
    d, end = date(y, 11, 1), date(y + 1, 4, 12)
    while d <= end:
        yield d
        d += timedelta(days=1)


_local = threading.local()


def http():
    if not hasattr(_local, "s"):
        from curl_cffi import requests as cr
        _local.s = cr.Session(impersonate="chrome")
    return _local.s


def get_json(url, tries=4):
    for i in range(tries):
        try:
            r = http().get(url, timeout=25)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (400, 404):
                return None
        except Exception:
            pass
        time.sleep(2 * (i + 1) ** 2)
    return None


def norm(s):
    """Lower case, accents folded, punctuation and suffixes (Jr., III) dropped."""
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z ]+", " ", s.replace("'", "").replace(".", ""))
    return " ".join(w for w in s.split() if w not in ("jr", "sr", "ii", "iii", "iv", "v"))


def num(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None


def split(v):
    try:
        a, b = str(v).split("-")
        return int(a), int(b)
    except Exception:
        return None, None


def clock_secs(c):
    try:
        if ":" in c:
            m, s = c.split(":")
            return int(m) * 60 + float(s)
        return float(c)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# parquet in and out (through DuckDB, by way of CSV)
# ---------------------------------------------------------------------------

COLS = {
    "games": [("game_id", "VARCHAR"), ("season", "VARCHAR"), ("game_date", "DATE"), ("season_type", "VARCHAR"),
              ("note", "VARCHAR"), ("neutral", "BOOLEAN"), ("conf_game", "BOOLEAN"),
              ("home_id", "VARCHAR"), ("away_id", "VARCHAR"), ("home_score", "INTEGER"), ("away_score", "INTEGER"),
              ("periods", "INTEGER"), ("final", "BOOLEAN"), ("venue", "VARCHAR"), ("attendance", "INTEGER"),
              ("has_box", "BOOLEAN"), ("plays", "INTEGER"), ("shots_located", "INTEGER")],
    "teams": [("team_id", "VARCHAR"), ("season", "VARCHAR"), ("location", "VARCHAR"), ("name", "VARCHAR"),
              ("display_name", "VARCHAR"), ("abbr", "VARCHAR"), ("color", "VARCHAR"), ("alt_color", "VARCHAR"),
              ("logo", "VARCHAR"), ("conference_id", "VARCHAR")],
    "team_game": [("game_id", "VARCHAR"), ("season", "VARCHAR"), ("game_date", "DATE"), ("team_id", "VARCHAR"),
                  ("opp_id", "VARCHAR"), ("home", "BOOLEAN"), ("pts", "INTEGER"), ("fgm", "INTEGER"),
                  ("fga", "INTEGER"), ("fg3m", "INTEGER"), ("fg3a", "INTEGER"), ("ftm", "INTEGER"),
                  ("fta", "INTEGER"), ("orb", "INTEGER"), ("drb", "INTEGER"), ("trb", "INTEGER"),
                  ("ast", "INTEGER"), ("stl", "INTEGER"), ("blk", "INTEGER"), ("tov", "INTEGER"),
                  ("team_tov", "INTEGER"), ("pf", "INTEGER"), ("largest_lead", "INTEGER")],
    "player_game": [("game_id", "VARCHAR"), ("season", "VARCHAR"), ("game_date", "DATE"),
                    ("team_id", "VARCHAR"), ("opp_id", "VARCHAR"), ("home", "BOOLEAN"),
                    ("espn_id", "VARCHAR"), ("name", "VARCHAR"), ("pos", "VARCHAR"), ("jersey", "VARCHAR"),
                    ("starter", "BOOLEAN"), ("dnp", "BOOLEAN"), ("mp", "DOUBLE"), ("pts", "INTEGER"),
                    ("fgm", "INTEGER"), ("fga", "INTEGER"), ("fg3m", "INTEGER"), ("fg3a", "INTEGER"),
                    ("ftm", "INTEGER"), ("fta", "INTEGER"), ("orb", "INTEGER"), ("drb", "INTEGER"),
                    ("trb", "INTEGER"), ("ast", "INTEGER"), ("tov", "INTEGER"), ("stl", "INTEGER"),
                    ("blk", "INTEGER"), ("pf", "INTEGER")],
    "pbp": [("game_id", "VARCHAR"), ("season", "VARCHAR"), ("game_date", "DATE"), ("seq", "INTEGER"),
            ("period", "INTEGER"), ("clock", "VARCHAR"), ("secs_left", "DOUBLE"), ("team_id", "VARCHAR"),
            ("type", "VARCHAR"), ("text", "VARCHAR"), ("scoring", "BOOLEAN"), ("shooting", "BOOLEAN"),
            ("value", "INTEGER"), ("home_score", "INTEGER"), ("away_score", "INTEGER"),
            ("x", "DOUBLE"), ("y", "DOUBLE"), ("p1", "VARCHAR"), ("p2", "VARCHAR")],
}


def write_parquet(rows, cols, path):
    import duckdb
    tmp = path + ".csv"
    names = [c for c, _ in cols]
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(names)
        for r in rows:
            w.writerow(["" if r.get(c) is None else r.get(c) for c in names])
    types = ", ".join("'%s': '%s'" % (c, t) for c, t in cols)
    duckdb.connect().execute(
        "COPY (SELECT * FROM read_csv('%s', header=true, columns={%s}, nullstr='', quote='\"', escape='\"')) "
        "TO '%s' (FORMAT PARQUET, COMPRESSION ZSTD)" % (tmp, types, path))
    os.remove(tmp)


def read_parquet(path):
    import duckdb
    c = duckdb.connect()
    cur = c.execute("SELECT * FROM read_parquet(?)", [path])
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def r2_get(s3, bucket, key, path):
    try:
        s3.download_file(bucket, key, path)
        return True
    except Exception:
        return False


def r2_rows(s3, bucket, key, tmp):
    p = os.path.join(tmp, key.replace("/", "_"))
    return read_parquet(p) if r2_get(s3, bucket, key, p) else []


def r2_put_rows(s3, bucket, key, rows, cols, tmp):
    p = os.path.join(tmp, "out_" + key.replace("/", "_"))
    write_parquet(rows, cols, p)
    s3.upload_file(p, bucket, key)


# ---------------------------------------------------------------------------
# ESPN -> rows
# ---------------------------------------------------------------------------

def scoreboard(day):
    j = get_json("%s/scoreboard?dates=%s&groups=50&limit=500" % (ESPN, day.strftime("%Y%m%d")))
    out, teams = [], {}
    for e in (j or {}).get("events") or []:
        comp = (e.get("competitions") or [{}])[0]
        h = next((c for c in comp.get("competitors", []) if c.get("homeAway") == "home"), {})
        a = next((c for c in comp.get("competitors", []) if c.get("homeAway") == "away"), {})
        for c in (h, a):
            t = c.get("team") or {}
            if t.get("id"):
                teams[t["id"]] = {"team_id": t["id"], "location": t.get("location"), "name": t.get("name"),
                                  "display_name": t.get("displayName"), "abbr": t.get("abbreviation"),
                                  "color": t.get("color"), "alt_color": t.get("alternateColor"),
                                  "logo": t.get("logo"), "conference_id": t.get("conferenceId")}
        st = (e.get("status") or {}).get("type") or {}
        notes = comp.get("notes") or []
        out.append({
            "game_id": e["id"], "game_date": day.isoformat(),
            "season_type": TYPES.get((e.get("season") or {}).get("type"), "regular"),
            "note": notes[0].get("headline") if notes else None,
            "neutral": comp.get("neutralSite"), "conf_game": comp.get("conferenceCompetition"),
            "home_id": (h.get("team") or {}).get("id"), "away_id": (a.get("team") or {}).get("id"),
            "home_score": num(h.get("score")), "away_score": num(a.get("score")),
            "periods": (e.get("status") or {}).get("period"), "final": bool(st.get("completed")),
            "venue": (comp.get("venue") or {}).get("fullName"), "attendance": comp.get("attendance"),
        })
    return out, teams


BOXMAP = {"MIN": "mp", "PTS": "pts", "REB": "trb", "AST": "ast", "TO": "tov", "STL": "stl",
          "BLK": "blk", "OREB": "orb", "DREB": "drb", "PF": "pf"}
TEAMSTAT = {"totalRebounds": "trb", "offensiveRebounds": "orb", "defensiveRebounds": "drb", "assists": "ast",
            "steals": "stl", "blocks": "blk", "turnovers": "tov", "totalTurnovers": "tov",
            "teamTurnovers": "team_tov", "fouls": "pf", "largestLead": "largest_lead"}
PAIRS = {"fieldGoalsMade-fieldGoalsAttempted": ("fgm", "fga"),
         "threePointFieldGoalsMade-threePointFieldGoalsAttempted": ("fg3m", "fg3a"),
         "freeThrowsMade-freeThrowsAttempted": ("ftm", "fta")}


def parse_summary(j, g, season):
    """(team_game rows, player_game rows, pbp rows) for one game."""
    base = {"game_id": g["game_id"], "season": season, "game_date": g["game_date"]}
    opp = {g["home_id"]: g["away_id"], g["away_id"]: g["home_id"]}
    tg, pg, pbp = [], [], []
    box = j.get("boxscore") or {}
    for t in box.get("teams") or []:
        tid = (t.get("team") or {}).get("id")
        r = dict(base, team_id=tid, opp_id=opp.get(tid), home=tid == g["home_id"],
                 pts=g["home_score"] if tid == g["home_id"] else g["away_score"])
        for s in t.get("statistics") or []:
            n, v = s.get("name"), s.get("displayValue")
            if n in PAIRS:
                r[PAIRS[n][0]], r[PAIRS[n][1]] = split(v)
            elif n == "totalTurnovers":
                r["tov"] = num(v)
            elif n in TEAMSTAT and r.get(TEAMSTAT[n]) is None:
                r[TEAMSTAT[n]] = num(v)
        tg.append(r)
    for t in box.get("players") or []:
        tid = (t.get("team") or {}).get("id")
        for st in t.get("statistics") or []:
            keys = [k.upper() for k in (st.get("names") or st.get("labels") or [])]
            for a in st.get("athletes") or []:
                ath = a.get("athlete") or {}
                if not ath.get("id"):
                    continue
                r = dict(base, team_id=tid, opp_id=opp.get(tid), home=tid == g["home_id"],
                         espn_id=ath["id"], name=ath.get("displayName"),
                         pos=(ath.get("position") or {}).get("abbreviation"), jersey=ath.get("jersey"),
                         starter=bool(a.get("starter")), dnp=bool(a.get("didNotPlay")))
                for k, v in zip(keys, a.get("stats") or []):
                    if k == "FG":
                        r["fgm"], r["fga"] = split(v)
                    elif k == "3PT":
                        r["fg3m"], r["fg3a"] = split(v)
                    elif k == "FT":
                        r["ftm"], r["fta"] = split(v)
                    elif k in BOXMAP:
                        r[BOXMAP[k]] = num(v)
                if not a.get("stats"):
                    r["dnp"] = True
                pg.append(r)
    located = 0
    for i, p in enumerate(j.get("plays") or []):
        c = p.get("coordinate") or {}
        x, y = c.get("x"), c.get("y")
        if x is not None and (abs(x) > 1000 or abs(y or 0) > 1000):
            x = y = None
        if x is not None and p.get("shootingPlay"):
            located += 1
        parts = [((q.get("athlete") or {}).get("id")) for q in p.get("participants") or []]
        clk = (p.get("clock") or {}).get("displayValue")
        pbp.append(dict(base, seq=num(p.get("sequenceNumber")) or i, period=(p.get("period") or {}).get("number"),
                        clock=clk, secs_left=clock_secs(clk), team_id=(p.get("team") or {}).get("id"),
                        type=(p.get("type") or {}).get("text"), text=p.get("text"),
                        scoring=bool(p.get("scoringPlay")), shooting=bool(p.get("shootingPlay")),
                        value=p.get("scoreValue"), home_score=p.get("homeScore"), away_score=p.get("awayScore"),
                        x=x, y=y, p1=parts[0] if parts else None, p2=parts[1] if len(parts) > 1 else None))
    return tg, pg, pbp, located


# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------

def cmd_fetch(season, recent=False):
    s3, bucket = s3c()
    key = lambda name: "%s/seasons/%s/%s.parquet" % (PREFIX, season, name)
    t0 = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        games = {g["game_id"]: g for g in r2_rows(s3, bucket, key("games"), tmp)}
        for g in games.values():
            g["game_date"] = str(g["game_date"])[:10]
        teams = {t["team_id"]: t for t in r2_rows(s3, bucket, key("teams"), tmp)}
        done = {gid for gid, g in games.items() if g.get("has_box")}
        days = list(season_dates(season))
        if recent:
            today = date.today()
            days = [d for d in days if today - timedelta(days=4) <= d <= today]
        print("  %s: %d games held; scanning %d dates" % (season, len(done), len(days)))
        with ThreadPoolExecutor(WORKERS) as ex:
            for listed, tms in ex.map(scoreboard, days):
                for g in listed:
                    old = games.get(g["game_id"], {})
                    g.update({k: old[k] for k in ("has_box", "plays", "shots_located") if old.get(k) is not None})
                    games[g["game_id"]] = dict(g, season=season)
                for tid, t in tms.items():
                    teams[tid] = dict(t, season=season)
        todo = [g for g in games.values() if g["final"] and g["game_id"] not in done]
        print("  %d final games to fetch" % len(todo))
        new_tg, new_pg, new_pbp = [], [], []
        lock = threading.Lock()
        n = [0]

        def one(g):
            j = get_json("%s/summary?event=%s" % (ESPN, g["game_id"]))
            if not j:
                return
            tg, pg, pbp, located = parse_summary(j, g, season)
            with lock:
                new_tg.extend(tg)
                new_pg.extend(pg)
                new_pbp.extend(pbp)
                g["has_box"] = bool(pg)
                g["plays"] = len(pbp)
                g["shots_located"] = located
                n[0] += 1
                if n[0] % 250 == 0:
                    print("    %d/%d games (%.0fs)" % (n[0], len(todo), time.time() - t0), end="\r")
        with ThreadPoolExecutor(WORKERS) as ex:
            list(ex.map(one, todo))
        print("    fetched %d of %d games in %.0fs          " % (n[0], len(todo), time.time() - t0))
        if not n[0] and games and not todo:
            r2_put_rows(s3, bucket, key("games"), list(games.values()), COLS["games"], tmp)
            return
        fetched = {g["game_id"] for g in todo if g.get("has_box") is not None}

        def merge(name, new):
            old = [r for r in r2_rows(s3, bucket, key(name), tmp) if r["game_id"] not in fetched]
            for r in old:
                r["game_date"] = str(r["game_date"])[:10]
            r2_put_rows(s3, bucket, key(name), old + new, COLS[name], tmp)
            return len(old) + len(new)
        if new_pg or not recent:
            print("  team_game %d rows, player_game %d rows" % (merge("team_game", new_tg), merge("player_game", new_pg)))
        # play-by-play, a month per file: only the months touched are rewritten
        months = sorted({r["game_date"][:7] for r in new_pbp})
        for m in months:
            k = "%s/seasons/%s/pbp/%s.parquet" % (PREFIX, season, m)
            old = [r for r in r2_rows(s3, bucket, k, tmp) if r["game_id"] not in fetched]
            for r in old:
                r["game_date"] = str(r["game_date"])[:10]
            r2_put_rows(s3, bucket, k, old + [r for r in new_pbp if r["game_date"][:7] == m], COLS["pbp"], tmp)
        r2_put_rows(s3, bucket, key("games"), list(games.values()), COLS["games"], tmp)
        r2_put_rows(s3, bucket, key("teams"), list(teams.values()), COLS["teams"], tmp)
        held = [g for g in games.values() if g.get("has_box")]
        loc = sum(1 for g in held if (g.get("shots_located") or 0) > 0)
        print("  %s: %d games with box scores (%d with shot locations), %d teams, %d play-by-play rows added"
              % (season, len(held), loc, len(teams), len(new_pbp)))


# ---------------------------------------------------------------------------
# resolve
# ---------------------------------------------------------------------------

STOP = {"university", "of", "the", "college", "at", "u", "st", "state"}


def school_tokens(s):
    return {w for w in norm(s).split() if w not in STOP}


def school_match(school, team):
    a = school_tokens(school)
    if not a:
        return False
    for t in (team.get("location"), team.get("display_name"), team.get("abbr")):
        b = school_tokens(t)
        if b and (a <= b or b <= a):
            return True
    return False


def d1_athletes(s3, bucket, seasons, tmp):
    """{espn_id: {name, teams, seasons, last team row}} for players on Division I teams."""
    import duckdb
    out = {}
    for s in seasons:
        p = os.path.join(tmp, "pg_%s.parquet" % s)
        tp = os.path.join(tmp, "tm_%s.parquet" % s)
        if not r2_get(s3, bucket, "%s/seasons/%s/player_game.parquet" % (PREFIX, s), p):
            continue
        r2_get(s3, bucket, "%s/seasons/%s/teams.parquet" % (PREFIX, s), tp)
        teams = {t["team_id"]: t for t in read_parquet(tp)} if os.path.exists(tp) else {}
        c = duckdb.connect()
        d1 = {t for (t,) in c.execute("SELECT team_id FROM read_parquet(?) GROUP BY 1 HAVING COUNT(DISTINCT game_id) >= ?",
                                      [p, D1_MIN_GAMES]).fetchall()}
        for eid, name, tid, gp, last in c.execute(
                "SELECT espn_id, arg_max(name, game_date), arg_max(team_id, game_date), COUNT(*), MAX(game_date) "
                "FROM read_parquet(?) WHERE NOT dnp GROUP BY 1", [p]).fetchall():
            if tid not in d1:
                continue
            a = out.setdefault(eid, {"espn_id": eid, "seasons": [], "teams": []})
            a["name"], a["seasons"] = name, a["seasons"] + [s]
            a["team"] = teams.get(tid, {"team_id": tid})
            if a["team"].get("display_name") and a["team"]["display_name"] not in a["teams"]:
                a["teams"].append(a["team"]["display_name"])
    return out


def cmd_resolve(seasons):
    import duckdb
    import nightly2 as N
    import ingest_rosters as R
    s3, bucket = s3c()
    with tempfile.TemporaryDirectory() as tmp:
        ath = d1_athletes(s3, bucket, seasons, tmp)
        print("  %d Division I players in %s" % (len(ath), seasons[0] if len(seasons) == 1 else
                                                   "%s to %s" % (seasons[0], seasons[-1])))
        # schools (and when each NBA player started), from the published registry
        reg = {}
        rp = os.path.join(tmp, "registry.parquet")
        if r2_get(s3, bucket, "v2/registry/players.parquet", rp):
            for r in read_parquet(rp):
                reg[r.get("player_id")] = r
        con = duckdb.connect(N.DB_PATH)
        try:
            espn = dict(con.execute("SELECT source_id, player_id FROM player_identifiers WHERE source = 'espn'").fetchall())
            has_espn = set(espn.values())
            staged = {sid for (sid,) in con.execute(
                "SELECT source_id FROM staging_players WHERE source = 'espn'").fetchall()}
            pending = {sid for (sid,) in con.execute(
                "SELECT source_id FROM staging_players WHERE source = 'espn' AND match_status = 'pending'").fetchall()}
            by_name = {}
            for pid, nm in con.execute("SELECT player_id, name_normalized FROM players").fetchall():
                by_name.setdefault(norm(nm), set()).add(pid)
            for pid, nm in con.execute("SELECT player_id, alias_normalized FROM player_aliases").fetchall():
                by_name.setdefault(norm(nm), set()).add(pid)
            create, link, stage, unstage = [], [], [], []
            for eid, a in ath.items():
                if eid in espn or (eid in staged and eid not in pending):
                    continue
                waiting = eid in pending          # in the Review tool: link if his school now settles it
                cands = [p for p in by_name.get(norm(a["name"]), ()) if p not in has_espn]
                if not cands:
                    if not waiting:
                        create.append(a)
                    continue
                # STRICT: a shared name is never linked here; college_match_apply.py
                # decides on evidence (birthdate, era, school, height), not on a name
                if not waiting:
                    school = [p for p in cands
                              if school_match((reg.get(p) or {}).get("college") or (reg.get(p) or {}).get("school"), a["team"])]
                    stage.append((a, (school or cands)[0]))
            for a, pid in link:
                con.execute("INSERT INTO player_identifiers (player_id, source, source_id) VALUES (?, 'espn', ?) "
                            "ON CONFLICT DO NOTHING", [pid, a["espn_id"]])
                has_espn.add(pid)
            for eid in unstage:
                con.execute("DELETE FROM staging_players WHERE source = 'espn' AND source_id = ? "
                            "AND match_status = 'pending'", [eid])
            if unstage:
                print("  %d players waiting in the Review tool linked by school and taken out of it" % len(unstage))
            for a, pid in zip(create, R.next_ids(con, len(create)) if create else []):
                n = norm(a["name"])
                con.execute("""INSERT INTO players (player_id, full_name, display_name, name_normalized,
                                   birthdate, birthdate_status, status, provenance, created_at, updated_at, created_by)
                               VALUES (?, ?, ?, ?, NULL, 'missing', 'active', 'scraped',
                                       current_timestamp, current_timestamp, 'ingest_college')""",
                            [pid, a["name"], a["name"], n])
                con.execute("INSERT INTO player_identifiers (player_id, source, source_id) VALUES (?, 'espn', ?)",
                            [pid, a["espn_id"]])
                con.execute("""INSERT INTO player_aliases (player_id, alias, alias_normalized, source, first_seen)
                               VALUES (?, ?, ?, 'espn', current_timestamp) ON CONFLICT DO NOTHING""",
                            [pid, a["name"], n])
            for a, pid in stage:
                con.execute("""INSERT INTO staging_players (source, source_id, raw_name, raw_name_norm, raw_team,
                                   raw_league, first_seen, last_seen, occurrences, match_status,
                                   proposed_player_id, match_score, match_reasons)
                               VALUES ('espn', ?, ?, ?, ?, 'NCAA D-I', current_timestamp, current_timestamp, 1,
                                       'pending', ?, NULL, ?) ON CONFLICT DO NOTHING""",
                            [a["espn_id"], a["name"], norm(a["name"]), a["team"].get("display_name"), pid,
                             "same name as a player on file; %s, %s" % (", ".join(a["teams"]),
                                                                        "-".join([a["seasons"][0], a["seasons"][-1][-2:]]))])
            con.commit()
            espn = dict(con.execute("SELECT source_id, player_id FROM player_identifiers WHERE source = 'espn'").fetchall())
        finally:
            con.close()
        print("  %d new players, %d linked to a player on file by name and school, %d staged for review"
              % (len(create), len(link), len(stage)))
        # the college player list: every ESPN id we can name, merged with what's held
        held = {r["espn_id"]: r for r in r2_rows(s3, bucket, "%s/players.parquet" % PREFIX, tmp)}
        for eid, a in ath.items():
            pid = espn.get(eid)
            if not pid:
                continue
            h = held.get(eid) or {}
            seasons_all = sorted(set((h.get("seasons") or "").split(",")) - {""} | set(a["seasons"]))
            teams_all = list(dict.fromkeys([t for t in (h.get("teams") or "").split("|") if t] + a["teams"]))
            held[eid] = {"player_id": pid, "espn_id": eid, "name": a["name"],
                         "team_id": a["team"].get("team_id"), "team": a["team"].get("display_name"),
                         "teams": "|".join(teams_all), "seasons": ",".join(seasons_all),
                         "first_season": seasons_all[0], "last_season": seasons_all[-1]}
        for eid, h in held.items():           # an id since merged or relinked
            if espn.get(eid):
                h["player_id"] = espn[eid]
        r2_put_rows(s3, bucket, "%s/players.parquet" % PREFIX, list(held.values()), PLAYER_COLS, tmp)
        print("  %s/players.parquet: %d players" % (PREFIX, len(held)))


PLAYER_COLS = [("player_id", "VARCHAR"), ("espn_id", "VARCHAR"), ("name", "VARCHAR"), ("team_id", "VARCHAR"),
               ("team", "VARCHAR"), ("teams", "VARCHAR"), ("seasons", "VARCHAR"),
               ("first_season", "VARCHAR"), ("last_season", "VARCHAR")]


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------

STAT = ["mp", "pts", "fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "orb", "drb", "trb", "ast", "tov", "stl", "blk", "pf"]


def cmd_export(seasons, recent=False, merge=None):
    merge = recent if merge is None else merge
    import duckdb
    s3, bucket = s3c()
    with tempfile.TemporaryDirectory() as tmp:
        mp = os.path.join(tmp, "players.parquet")
        if not r2_get(s3, bucket, "%s/players.parquet" % PREFIX, mp):
            sys.exit("  no college players yet — run resolve first")
        c = duckdb.connect()
        c.execute("CREATE TABLE ids AS SELECT espn_id, player_id FROM read_parquet(?)", [mp])
        paths = []
        for s in seasons:
            p = os.path.join(tmp, "pg_%s.parquet" % s)
            tp = os.path.join(tmp, "tm_%s.parquet" % s)
            gp = os.path.join(tmp, "g_%s.parquet" % s)
            if not r2_get(s3, bucket, "%s/seasons/%s/player_game.parquet" % (PREFIX, s), p):
                continue
            r2_get(s3, bucket, "%s/seasons/%s/teams.parquet" % (PREFIX, s), tp)
            r2_get(s3, bucket, "%s/seasons/%s/games.parquet" % (PREFIX, s), gp)
            paths.append(p)
            # season totals, by player and team, regular season and postseason together
            out = os.path.join(tmp, "ps_%s.parquet" % s)
            c.execute("""COPY (
                SELECT i.player_id, g.espn_id, arg_max(g.name, g.game_date) AS name, g.season, g.team_id,
                       ANY_VALUE(t.display_name) AS team, ANY_VALUE(t.abbr) AS team_abbr,
                       ANY_VALUE(t.conference_id) AS conference_id,
                       arg_max(g.pos, g.game_date) AS pos,
                       COUNT(*) FILTER (WHERE NOT g.dnp) AS gp, COUNT(*) FILTER (WHERE g.starter) AS gs,
                       COUNT(*) FILTER (WHERE NOT g.dnp AND gm.season_type = 'postseason') AS gp_post,
                       %s
                FROM read_parquet('%s') g
                LEFT JOIN ids i USING (espn_id)
                LEFT JOIN read_parquet('%s') t ON t.team_id = g.team_id
                LEFT JOIN read_parquet('%s') gm ON gm.game_id = g.game_id
                GROUP BY 1, 2, 4, 5
                HAVING COUNT(*) FILTER (WHERE NOT g.dnp) > 0
            ) TO '%s' (FORMAT PARQUET)""" % (", ".join("SUM(g.%s) AS %s" % (k, k) for k in STAT), p, tp, gp, out))
            s3.upload_file(out, bucket, "%s/seasons/%s/player_season.parquet" % (PREFIX, s))
            n = c.execute("SELECT COUNT(*), COUNT(player_id) FROM read_parquet(?)", [out]).fetchone()
            print("  %s: %d player-season rows (%d with a player id)" % (s, n[0], n[1]))
        if not paths:
            return
        # career files: every college game a player has, all seasons
        c.execute("CREATE TABLE pg AS SELECT i.player_id, g.* FROM read_parquet(%s, union_by_name=true) g "
                  "JOIN ids i USING (espn_id)" % repr(paths))
        if recent:
            c.execute("DELETE FROM pg WHERE player_id NOT IN (SELECT player_id FROM pg WHERE game_date >= current_date - 4)")
        part = os.path.join(tmp, "careers")
        c.execute("COPY (SELECT * FROM pg ORDER BY player_id, game_date) TO '%s' "
                  "(FORMAT PARQUET, PARTITION_BY (player_id), OVERWRITE_OR_IGNORE)" % part)
        who = sorted(d.split("=", 1)[1] for d in os.listdir(part) if d.startswith("player_id="))

        def upload(pid):
            src = os.path.join(part, "player_id=%s" % pid)
            f = os.path.join(src, sorted(os.listdir(src))[0])
            key = "v2/players/%s/college.parquet" % pid
            if merge:
                # these seasons' games, plus the other seasons already in his file
                old = f + ".old"
                if r2_get(s3, bucket, key, old):
                    merged = f + ".merged"
                    duckdb.connect().execute(
                        "COPY (SELECT * FROM read_parquet('%s') UNION ALL BY NAME SELECT * FROM read_parquet('%s') "
                        "WHERE season NOT IN (SELECT DISTINCT season FROM read_parquet('%s')) ORDER BY game_date) "
                        "TO '%s' (FORMAT PARQUET)" % (f, old, f, merged))
                    f = merged
            s3.upload_file(f, bucket, key)
        done = 0
        with ThreadPoolExecutor(8) as ex:
            for _ in ex.map(upload, who):
                done += 1
                if done % 1000 == 0:
                    print("    career files %d/%d" % (done, len(who)), end="\r")
        print("  career files: %d written              " % len(who))
        # every college team we have seen, with its seasons
        tps = [os.path.join(tmp, "tm_%s.parquet" % s) for s in seasons if os.path.exists(os.path.join(tmp, "tm_%s.parquet" % s))]
        if tps and not recent:
            out = os.path.join(tmp, "teams_all.parquet")
            c.execute("COPY (SELECT * FROM read_parquet(%s, union_by_name=true)) TO '%s' (FORMAT PARQUET)" % (repr(tps), out))
            s3.upload_file(out, bucket, "%s/teams.parquet" % PREFIX)


SHORT = {"Atlantic Coast Conference": "ACC", "Southeastern Conference": "SEC", "Big Ten Conference": "Big Ten",
         "Big 12 Conference": "Big 12", "Big East Conference": "Big East", "Atlantic 10 Conference": "A-10",
         "West Coast Conference": "WCC", "Mountain West Conference": "Mountain West",
         "American Athletic Conference": "American", "Missouri Valley Conference": "MVC",
         "Mid-American Conference": "MAC", "Southwestern Athletic Conference": "SWAC",
         "Mid-Eastern Athletic Conference": "MEAC", "Coastal Athletic Association": "CAA",
         "Colonial Athletic Association": "CAA", "Conference USA": "C-USA", "Western Athletic Conference": "WAC",
         "Northeast Conference": "NEC", "Ohio Valley Conference": "OVC", "Metro Atlantic Athletic Conference": "MAAC",
         "ASUN Conference": "ASUN", "Atlantic Sun Conference": "ASUN", "Pac-12 Conference": "Pac-12",
         "Big West Conference": "Big West", "Big Sky Conference": "Big Sky", "Big South Conference": "Big South",
         "Horizon League": "Horizon", "Ivy League": "Ivy", "Patriot League": "Patriot", "Southern Conference": "SoCon",
         "Southland Conference": "Southland", "Summit League": "Summit", "Sun Belt Conference": "Sun Belt",
         "America East Conference": "America East"}


# ESPN's conference ids are fixed; a conference keeps its id through realignment
KNOWN_CONF = {
    "1": ("America East Conference", "America East"), "2": ("Atlantic Coast Conference", "ACC"),
    "3": ("Atlantic 10 Conference", "A-10"), "4": ("Big East Conference", "Big East"),
    "5": ("Big Sky Conference", "Big Sky"), "6": ("Big South Conference", "Big South"),
    "7": ("Big Ten Conference", "Big Ten"), "8": ("Big 12 Conference", "Big 12"),
    "9": ("Big West Conference", "Big West"), "10": ("Coastal Athletic Association", "CAA"),
    "11": ("Conference USA", "C-USA"), "12": ("Ivy League", "Ivy"),
    "13": ("Metro Atlantic Athletic Conference", "MAAC"), "14": ("Mid-American Conference", "MAC"),
    "16": ("Mid-Eastern Athletic Conference", "MEAC"), "18": ("Missouri Valley Conference", "MVC"),
    "19": ("Northeast Conference", "NEC"), "20": ("Ohio Valley Conference", "OVC"),
    "21": ("Pac-12 Conference", "Pac-12"), "22": ("Patriot League", "Patriot"),
    "23": ("Southeastern Conference", "SEC"), "24": ("Southern Conference", "SoCon"),
    "25": ("Southland Conference", "Southland"), "26": ("Southwestern Athletic Conference", "SWAC"),
    "27": ("Sun Belt Conference", "Sun Belt"), "29": ("West Coast Conference", "WCC"),
    "30": ("Western Athletic Conference", "WAC"), "43": ("Great West Conference", "Great West"),
    "44": ("Mountain West Conference", "Mountain West"), "45": ("Horizon League", "Horizon"),
    "46": ("ASUN Conference", "ASUN"), "49": ("Summit League", "Summit"),
    "62": ("American Athletic Conference", "American"),
}


def cmd_conferences():
    """Every Division I conference's name, by the id its teams carry (conferences by membership)."""
    s3, bucket = s3c()
    raw = get_json("%s/groups" % ESPN) or {}
    member = {}                                   # ESPN team id -> conference name

    def walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("teams"), list) and node.get("name"):
                for t in node["teams"]:
                    if isinstance(t, dict) and t.get("id"):
                        member[str(t["id"])] = node["name"]
            for k, v in node.items():
                if k != "teams":
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(raw)
    if not member:
        print("  ESPN's conference list held no teams — nothing written")
        return
    votes = {}
    with tempfile.TemporaryDirectory() as tmp:
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="%s/seasons/" % PREFIX):
            for o in page.get("Contents", []):
                if not o["Key"].endswith("/teams.parquet"):
                    continue
                for t in r2_rows(s3, bucket, o["Key"], tmp):
                    name = member.get(str(t.get("team_id")))
                    if name and t.get("conference_id") not in (None, ""):
                        v = votes.setdefault(str(t["conference_id"]), {})
                        v[name] = v.get(name, 0) + 1
        out = []
        for cid in sorted(set(votes) | set(KNOWN_CONF)):
            if cid in KNOWN_CONF:
                name, short = KNOWN_CONF[cid]
            else:
                v = votes[cid]
                name = max(v, key=v.get)
                short = SHORT.get(name) or name.replace(" Conference", "").replace(" League", "")
            out.append({"conference_id": cid, "name": name, "short_name": short})
        r2_put_rows(s3, bucket, "%s/conferences.parquet" % PREFIX, out,
                    [("conference_id", "VARCHAR"), ("name", "VARCHAR"), ("short_name", "VARCHAR")], tmp)
    print("  %d teams in %d conferences on ESPN's list; %d conference ids named:"
          % (len(member), len(set(member.values())), len(out)))
    print("    " + ", ".join("%s %s" % (r["conference_id"], r["short_name"])
                             for r in sorted(out, key=lambda r: int(r["conference_id"]) if r["conference_id"].isdigit() else 0)))


# ---------------------------------------------------------------------------

def cmd_sample(game):
    j = get_json("%s/summary?event=%s" % (ESPN, game))
    if not j:
        sys.exit("  no summary for %s" % game)
    comp = (j.get("header") or {}).get("competitions", [{}])[0]
    cs = comp.get("competitors") or []
    h = next((c for c in cs if c.get("homeAway") == "home"), {})
    a = next((c for c in cs if c.get("homeAway") == "away"), {})
    g = {"game_id": game, "game_date": (comp.get("date") or "")[:10], "home_id": (h.get("team") or {}).get("id"),
         "away_id": (a.get("team") or {}).get("id"), "home_score": num(h.get("score")), "away_score": num(a.get("score"))}
    tg, pg, pbp, located = parse_summary(j, g, "sample")
    for r in tg:
        print("  team %s: %s" % (r["team_id"], {k: r.get(k) for k, _ in COLS["team_game"][6:]}))
    for t in {r["team_id"] for r in pg}:
        rows = [r for r in pg if r["team_id"] == t]
        tot = {k: sum((r.get(k) or 0) for r in rows) for k in ("pts", "fgm", "fga", "trb", "ast", "tov")}
        print("  players, team %s: %d lines, totals %s" % (t, len(rows), tot))
    for r in pg[:3]:
        print("   ", {k: r.get(k) for k, _ in COLS["player_game"][6:]})
    print("  play-by-play: %d rows, %d located shots; e.g." % (len(pbp), located))
    for r in [r for r in pbp if r["shooting"]][:3]:
        print("   ", {k: r.get(k) for k in ("period", "clock", "team_id", "type", "text", "value", "x", "y", "p1", "p2")})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["fetch", "resolve", "export", "nightly", "sample", "conferences"])
    ap.add_argument("--season")
    ap.add_argument("--seasons")
    ap.add_argument("--recent", action="store_true")
    ap.add_argument("--game")
    a = ap.parse_args()
    cur = current_season()
    if a.cmd == "sample":
        return cmd_sample(a.game)
    if a.cmd == "conferences":
        return cmd_conferences()
    if a.cmd == "fetch":
        for s in seasons_from(a.seasons or a.season or cur):
            cmd_fetch(s, a.recent)
    elif a.cmd == "resolve":
        cmd_resolve(seasons_from(a.seasons or a.season or cur))
    elif a.cmd == "export":
        cmd_export(seasons_from(a.seasons or a.season or cur), a.recent)
    elif a.cmd == "nightly":
        try:
            cmd_conferences()
        except Exception as e:
            print("  conferences skipped: %s" % e)
        cmd_fetch(cur, recent=True)
        # seasons a backfill has added since the last night are resolved and
        # exported whole, once; after that only this season is touched
        s3, bucket = s3c()
        held = set()
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="%s/seasons/" % PREFIX):
            for o in page.get("Contents", []):
                if o["Key"].endswith("/player_game.parquet"):
                    held.add(o["Key"].split("/")[-2])
        import json
        try:
            done = set(json.loads(s3.get_object(Bucket=bucket, Key="%s/resolved.json" % PREFIX)["Body"].read()))
        except Exception:
            done = set()
        # three a night, oldest first, so no night runs long
        new = sorted(held - done - {cur})[:3]
        # once: seasons resolved before schools were read correctly are checked again
        recheck = []
        try:
            s3.head_object(Bucket=bucket, Key="%s/recheck_school.done" % PREFIX)
        except Exception:
            recheck = sorted(done - {cur} - set(new))
        if new or recheck:
            if new:
                print("  first time for %s (%d more to come)" % (", ".join(new), len(held - done - {cur}) - len(new)))
            if recheck:
                print("  checking %s again, now with schools" % ", ".join(recheck))
            cmd_resolve(sorted(set(new) | set(recheck)))
            cmd_export(sorted(set(new) | set(recheck)), merge=True)
        s3.put_object(Bucket=bucket, Key="%s/recheck_school.done" % PREFIX, Body=b"1")
        cmd_resolve([cur])
        cmd_export([cur], recent=cur in done, merge=True)
        s3.put_object(Bucket=bucket, Key="%s/resolved.json" % PREFIX,
                      Body=json.dumps(sorted(done | set(new) | {cur})).encode(), ContentType="application/json")


if __name__ == "__main__":
    main()
