#!/usr/bin/env python3
"""
ingest_torvik.py — Barttorvik's season stats for every Division I player.

Barttorvik (barttorvik.com) publishes each season's player stats as a CSV,
2007-08 on: tempo-free rates, offensive rating, usage, class, height,
hometown, and his BPM family. They sit beside our own ESPN box scores; the
value is what we don't compute ourselves yet — opponent-adjusted ratings and
the bio fields (class year above all).

Barttorvik refuses GitHub's machines, so this runs from the Mac: inside the
Mac nightly, and by hand. A run from GitHub notices the refusal and skips.

The CSV has no header row. The first 34 columns are named here (checked
against real rows); the rest are kept as c34, c35, … until `columns` has
shown what they hold.

Players are matched to ours through the season's college player totals
(ingest_college.py export): his name within his team, else his name alone if
only one player that season has it. A season is re-matched every run, so a
season the college nightly has not resolved yet matches once it has.

    python3 ingest_torvik.py run                         # this season (the nightly step)
    python3 ingest_torvik.py run --seasons 2008-09:2026-27
    python3 ingest_torvik.py columns --season 2024-25    # every column for a few known players

Writes v2/college/torvik/{season}.parquet.
"""
import argparse
import csv
import io
import os
import sys
import tempfile

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
os.chdir(HOME)
import ingest_college as C  # noqa: E402

URL = "https://barttorvik.com/getadvstats.php?year=%d&csv=1"
FIRST = "2008-09"

NAMED = [("name", "VARCHAR"), ("team", "VARCHAR"), ("conf", "VARCHAR"), ("gp", "INTEGER"),
         ("min_pct", "DOUBLE"), ("ortg", "DOUBLE"), ("usg", "DOUBLE"), ("efg", "DOUBLE"), ("ts", "DOUBLE"),
         ("orb_pct", "DOUBLE"), ("drb_pct", "DOUBLE"), ("ast_pct", "DOUBLE"), ("tov_pct", "DOUBLE"),
         ("ftm", "INTEGER"), ("fta", "INTEGER"), ("ft_pct", "DOUBLE"), ("fg2m", "INTEGER"), ("fg2a", "INTEGER"),
         ("fg2_pct", "DOUBLE"), ("fg3m", "INTEGER"), ("fg3a", "INTEGER"), ("fg3_pct", "DOUBLE"),
         ("blk_pct", "DOUBLE"), ("stl_pct", "DOUBLE"), ("ftr", "DOUBLE"), ("class", "VARCHAR"),
         ("height", "VARCHAR"), ("jersey", "VARCHAR"), ("porpag", "DOUBLE"), ("adj_oe", "DOUBLE"),
         ("pfr", "DOUBLE"), ("year", "INTEGER"), ("torvik_id", "VARCHAR"), ("hometown", "VARCHAR"),
         ("rec_rank", "DOUBLE"), ("ast_tov", "DOUBLE"), ("rim_m", "INTEGER"), ("rim_a", "INTEGER"),
         ("mid_m", "INTEGER"), ("mid_a", "INTEGER"), ("rim_pct", "DOUBLE"), ("mid_pct", "DOUBLE"),
         ("dunk_m", "INTEGER"), ("dunk_a", "INTEGER"), ("dunk_pct", "DOUBLE"), ("pick", "INTEGER"),
         ("drtg", "DOUBLE"), ("adj_drtg", "DOUBLE"), ("dporpag", "DOUBLE"), ("stops", "DOUBLE"),
         ("bpm", "DOUBLE"), ("obpm", "DOUBLE"), ("dbpm", "DOUBLE"), ("gbpm", "DOUBLE"), ("mpg", "DOUBLE"),
         ("ogbpm", "DOUBLE"), ("dgbpm", "DOUBLE"), ("orb_pg", "DOUBLE"), ("drb_pg", "DOUBLE"),
         ("trb_pg", "DOUBLE"), ("ast_pg", "DOUBLE"), ("stl_pg", "DOUBLE"), ("blk_pg", "DOUBLE"),
         ("pts_pg", "DOUBLE"), ("role", "VARCHAR"), ("c65", "VARCHAR"), ("dob", "VARCHAR")]
WIDTH = 90          # raw columns kept past the named ones, up to this many in all
EXTRA = [("player_id", "VARCHAR"), ("espn_id", "VARCHAR"), ("matched", "VARCHAR"), ("season", "VARCHAR"),
         ("height_in", "INTEGER")]
COLS = NAMED + [("c%d" % i, "VARCHAR") for i in range(len(NAMED), WIDTH)] + EXTRA


def fetch(year):
    from curl_cffi import requests as cr
    try:
        r = cr.get(URL % year, impersonate="chrome", timeout=60)
    except Exception as e:
        return None, "failed: %s" % str(e)[:80]
    if r.status_code != 200:
        return None, "HTTP %s" % r.status_code
    if "<html" in r.text[:500].lower():
        return None, "an HTML page, not CSV"
    return list(csv.reader(io.StringIO(r.text))), None


def inches(h):
    try:
        f, i = str(h).split("-")
        return int(f) * 12 + int(i)
    except Exception:
        return None


def to_rows(raw, season):
    out = []
    for vals in raw:
        if len(vals) < len(NAMED):
            continue
        r = {}
        for i, v in enumerate(vals[:WIDTH]):
            key = NAMED[i][0] if i < len(NAMED) else "c%d" % i
            r[key] = v.strip() if isinstance(v, str) else v
        for k, t in NAMED:
            if t in ("INTEGER", "DOUBLE"):
                v = C.num(r.get(k))
                r[k] = None if v is None else (int(v) if t == "INTEGER" else float(v))
        r["season"] = season
        r["height_in"] = inches(r.get("height"))
        out.append(r)
    return out


def team_key(s):
    """A team name reduced to the words that tell teams apart (Barttorvik writes "St.", "N.C.")."""
    s = str(s or "").replace("St.", "State").replace("N.C.", "NC").replace("Connecticut", "UConn")
    return C.school_tokens(s)


def match(rows, season, s3, bucket, tmp):
    """Fill player_id / espn_id from that season's college player totals."""
    ps = C.r2_rows(s3, bucket, "%s/seasons/%s/player_season.parquet" % (C.PREFIX, season), tmp)
    if not ps:
        return 0
    by_name = {}
    for p in ps:
        if p.get("player_id"):
            by_name.setdefault(C.norm(p.get("name")), []).append(p)
    n = 0
    for r in rows:
        cands = by_name.get(C.norm(r.get("name")), [])
        pick, how = None, None
        if cands:
            tk = team_key(r.get("team"))
            same = [p for p in cands if tk and (tk <= team_key(p.get("team")) or team_key(p.get("team")) <= tk)]
            if len(same) == 1:
                pick, how = same[0], "team"
            elif len({p["player_id"] for p in cands}) == 1:
                pick, how = cands[0], "name"
        r["player_id"] = pick and pick["player_id"]
        r["espn_id"] = pick and pick.get("espn_id")
        r["matched"] = how
        n += bool(pick)
    return n


def cmd_run(seasons):
    s3, bucket = C.s3c()
    with tempfile.TemporaryDirectory() as tmp:
        for s in seasons:
            raw, why = fetch(int(s[:4]) + 1)
            key = "%s/torvik/%s.parquet" % (C.PREFIX, s)
            if raw is None:
                # Barttorvik refused (GitHub's machines are refused): re-match what we hold, if anything
                rows = C.r2_rows(s3, bucket, key, tmp)
                if not rows:
                    print("  %s: Barttorvik %s — skipped" % (s, why))
                    continue
                print("  %s: Barttorvik %s — re-matching the %d rows held" % (s, why, len(rows)))
            else:
                rows = to_rows(raw, s)
            n = match(rows, s, s3, bucket, tmp)
            C.r2_put_rows(s3, bucket, key, rows, COLS, tmp)
            print("  %s: %d players, %d matched to ours%s" % (s, len(rows), n,
                  "" if n else " (the college nightly hasn't exported this season yet)"))


def cmd_columns(season):
    raw, why = fetch(int(season[:4]) + 1)
    if raw is None:
        sys.exit("  Barttorvik %s" % why)
    want = ["cooper flagg", "johni broome", "walter clayton", "zach edey", "ryan kalkbrenner"]
    shown = 0
    for vals in raw:
        if any(w in C.norm(vals[0]) for w in want):
            print("\n  %s, %s — %d columns" % (vals[0], vals[1], len(vals)))
            for i, v in enumerate(vals):
                print("    %2d  %-10s %s" % (i, NAMED[i][0] if i < len(NAMED) else "", v))
            shown += 1
            if shown == 2:
                break
    if not shown:
        print("  none of the sample players in %s; first row:" % season)
        for i, v in enumerate(raw[0]):
            print("    %2d  %s" % (i, v))


def cmd_rematch():
    """Past seasons held with under 80% matched: match again (cheap — no fetching)."""
    s3, bucket = C.s3c()
    keys = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="%s/torvik/" % C.PREFIX):
        keys += [o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".parquet")]
    cur = C.current_season()
    with tempfile.TemporaryDirectory() as tmp:
        for key in sorted(keys):
            season = key.rsplit("/", 1)[-1][:-8]
            if season == cur:
                continue
            rows = C.r2_rows(s3, bucket, key, tmp)
            if not rows or sum(1 for r in rows if r.get("player_id")) >= 0.8 * len(rows):
                continue
            before = sum(1 for r in rows if r.get("player_id"))
            n = match(rows, season, s3, bucket, tmp)
            if n > before:
                C.r2_put_rows(s3, bucket, key, rows, COLS, tmp)
                print("  %s: %d matched to ours (was %d)" % (season, n, before))


def cmd_load(folder):
    """Season CSVs saved from a browser: the season is read from the rows, not the name."""
    folder = os.path.expanduser(folder)
    if not os.path.isdir(folder):
        sys.exit("  no folder %s" % folder)
    by_season = {}
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        if not os.path.isfile(path) or name.startswith("."):
            continue
        try:
            text = open(path, encoding="utf-8", errors="replace").read()
        except Exception as e:
            print("  %s: unreadable (%s) — skipped" % (name, e))
            continue
        if "<html" in text[:500].lower():
            print("  %s: a web page, not the CSV (the bot check?) — skipped" % name)
            continue
        raw = [r for r in csv.reader(io.StringIO(text)) if len(r) >= len(NAMED)]
        years = {C.num(r[31]) for r in raw if C.num(r[31])}
        if len(years) != 1:
            print("  %s: not one Barttorvik season (%s) — skipped" % (name, sorted(years)[:4] or "no rows"))
            continue
        y = int(years.pop())
        season = C.season_label(y - 1)
        if season in by_season:
            print("  %s: %s again — the later file wins" % (name, season))
        by_season[season] = raw
        print("  %s: %s, %d players" % (name, season, len(raw)))
    if not by_season:
        sys.exit("  nothing to load")
    s3, bucket = C.s3c()
    with tempfile.TemporaryDirectory() as tmp:
        for season in sorted(by_season):
            rows = to_rows(by_season[season], season)
            n = match(rows, season, s3, bucket, tmp)
            C.r2_put_rows(s3, bucket, "%s/torvik/%s.parquet" % (C.PREFIX, season), rows, COLS, tmp)
            print("  %s: %d players stored, %d matched to ours%s" % (season, len(rows), n,
                  "" if n else " (matches once the college nightly reaches this season)"))


def cmd_bio(every=False):
    """Barttorvik's claims (birthday, height, school) into player_bio, source 'barttorvik'."""
    import re
    import duckdb
    import nightly2 as N
    s3, bucket = C.s3c()
    keys = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="%s/torvik/" % C.PREFIX):
        keys += [o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".parquet")]
    if not every:
        keys = [k for k in keys if k.endswith("/%s.parquet" % C.current_season())]
    latest, dobs = {}, {}
    with tempfile.TemporaryDirectory() as tmp:
        for key in sorted(keys):                       # oldest first: the last season seen wins
            for r in C.r2_rows(s3, bucket, key, tmp):
                pid = r.get("player_id")
                if not pid:
                    continue
                latest[pid] = r
                d = str(r.get("dob") or "")[:10]
                if re.match(r"^(19|20)\d\d-\d\d-\d\d$", d):
                    dobs.setdefault(pid, set()).add(d)
    rows = []
    for pid, r in latest.items():
        d = dobs.get(pid, set())
        h = r.get("height_in")
        rows.append((pid, d.pop() if len(d) == 1 else None,
                     int(h) if h and 60 <= h <= 96 else None, r.get("team")))
    con = duckdb.connect(N.DB_PATH)
    try:
        before = con.execute("SELECT COUNT(*) FROM player_bio WHERE source = 'barttorvik'").fetchone()[0]
        con.executemany("""INSERT INTO player_bio (player_id, source, birthdate, height_in, college, fetched_at)
                           VALUES (?, 'barttorvik', CAST(? AS DATE), ?, ?, current_timestamp)
                           ON CONFLICT (player_id, source) DO UPDATE SET
                               birthdate = excluded.birthdate, height_in = excluded.height_in,
                               college = excluded.college, fetched_at = excluded.fetched_at""", rows)
        con.commit()
        n, nb = con.execute("SELECT COUNT(*), COUNT(birthdate) FROM player_bio WHERE source = 'barttorvik'").fetchone()
        gap = con.execute("""SELECT COUNT(*) FROM players p JOIN player_bio b
                               ON b.player_id = p.player_id AND b.source = 'barttorvik'
                             WHERE p.birthdate IS NULL AND b.birthdate IS NOT NULL""").fetchone()[0]
    finally:
        con.close()
    print("  player_bio (barttorvik): %d players (%d new), %d with a birthday — %d of them have none in the registry"
          % (n, n - before, nb, gap))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "columns", "load", "bio"])
    ap.add_argument("--dir", default="~/Downloads/torvik")
    ap.add_argument("--all", action="store_true", help="bio: every season, not just this one")
    ap.add_argument("--season")
    ap.add_argument("--seasons")
    a = ap.parse_args()
    if a.cmd == "bio":
        return cmd_bio(a.all)
    if a.cmd == "load":
        return cmd_load(a.dir)
    if a.cmd == "columns":
        return cmd_columns(a.season or "2024-25")
    if a.seasons or a.season:
        return cmd_run(C.seasons_from(a.seasons or a.season))
    cmd_run([C.current_season()])
    cmd_rematch()


if __name__ == "__main__":
    main()
