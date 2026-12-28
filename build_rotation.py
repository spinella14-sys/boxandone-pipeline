#!/usr/bin/env python3
"""
build_rotation.py — who is playing because others are hurt, and who is earning it.

Minutes are ROLE minutes: garbage time is taken out, using the lineup stints
(2019-20 on) — the fourth quarter with the margin 25+ in its first three
minutes, 20+ in the next three, or 10+ in the last six (Cleaning the Glass's
cut-offs), judged from the score when each lineup took the floor. First-half
minutes, before any coach waves the white flag, are tracked beside them. A game
whose substitutions don't reconcile falls back to its box-score minutes.

No catch-all metric goes in. The coach's own decisions are the evidence: how
many minutes each player gets when the rotation is healthy, and how that moves
when teammates are out. So there's no chicken-and-egg with JARED.

For every regular-season team-game:
  status     played / coach's decision (healthy scratch, 0 minutes) / out
             (injured, inactive, suspended — as export_availability.py decides,
             plus anyone missing from the box score in the middle of his time
             with the team)
  baseline   each player's average minutes over his last 10 active games
             before this one (a coach's-decision DNP counts as 0)
  freed      the minutes the injury list took away: the baselines of every
             rotation player (baseline 8+) who was out
  healthy    a game with fewer than 12 freed minutes

Season profile, per player and team (v2/rotation/{season}_players.parquet):
  h_g, h_min, h_sd     games, average minutes and their spread in healthy games
  f_g, f_min           the same in games with 20+ freed minutes
  fill_lift            f_min − h_min: how much his minutes depend on injuries
  absorb               minutes he gains per freed minute (a slope)
  dnp_cd               healthy scratches
  lifts                teammates whose absence raises his minutes most
                       ("A +12 in 6g": he's A's understudy)
  role                 Mainstay / Rotation / Situational / Fill-in / Fringe

Weekly report (v2/rotation/weekly/{week_end}.parquet, and weekly_latest.parquet):
the last complete Monday–Sunday week against everything before it. A player
with 2+ active games and a clear change lands in one class:
  earned      minutes up in HEALTHY games — a genuine role gain
  leapfrog    minutes up while a healthy teammate who normally plays lost his
              (DNP-CD or 8+ fewer minutes) in 2+ games — named
  fill        minutes up, but only because teammates are out — named
  up          minutes up with no clear cause yet (worth a look)
  lost        a healthy player losing minutes or getting DNP-CDs
  back        back from an absence (ramping up, not a role change)
  usage_up / usage_down   same minutes, a clearly bigger or smaller share of plays

    python3 build_rotation.py                    # current season (the nightly step)
    python3 build_rotation.py --seasons 2025-26
"""
import argparse
import os
import sys
import tempfile
from datetime import date, timedelta

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
os.chdir(HOME)
import parse_assists as PA  # noqa: E402

BASE_N = 10          # active games in a baseline
ROTATION_MIN = 8     # a baseline this high makes an absence count as freed minutes
HEALTHY_FREED = 12   # fewer freed minutes than this = a healthy game
HEAVY_FREED = 20     # this many or more = an injury-heavy game
DELTA = 5.0          # minutes per game that count as a change
LEAP_UP, LEAP_DOWN = 6.0, 8.0
USG_DELTA = 4.0      # usage points that count as a change
PRIOR_N = 15         # games in the "before" comparison
GARBAGE = ((0, 180, 25), (180, 360, 20), (360, 720, 10))   # 4th-quarter seconds elapsed, margin


def stint_minutes(con, season, s3):
    """sm(player_id, game_id, sec_all, sec_1h, sec_garb, first_in, rel) from the
    lineup stints, in our game and player ids. False when they can't be read."""
    if s3 is None:
        return False
    try:
        import build_onoff as BO
        import export_game_lineups as X
        import compute_rapm as RP
        gmap = X.maps()[0]               # NBA game id -> ours
        pmap = RP.nba_to_ours()          # NBA person id -> ours
        s3c, bucket = s3
        path = BO.stints_file(s3c, bucket, season)
    except Exception as e:
        print("    (stints unavailable: %s — box-score minutes only)" % str(e).split("\n")[0][:80])
        return False
    if not path:
        print("    (no stints for %s — box-score minutes only)" % season)
        return False
    con.execute("CREATE OR REPLACE TEMP TABLE gm (nba_game VARCHAR, game_id VARCHAR)")
    con.executemany("INSERT INTO gm VALUES (?, ?)", [(str(k), str(v)) for k, v in gmap.items()])
    con.execute("CREATE OR REPLACE TEMP TABLE idm (nba_id BIGINT, player_id VARCHAR)")
    con.executemany("INSERT INTO idm VALUES (?, ?)", [(int(k), v) for k, v in pmap.items() if str(k).isdigit()])
    ov = lambda a, b: "greatest(0, least(end_s, %d) - greatest(start_s, %d))" % (b, a)
    garb = " + ".join("CASE WHEN abs(m0) >= %d THEN %s ELSE 0 END" % (m, ov(a, b)) for a, b, m in GARBAGE)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE sm AS
        WITH st AS (
          SELECT * REPLACE (start_s - p0 AS start_s, end_s - p0 AS end_s)
          FROM (SELECT *, row_number() OVER () AS rn, MIN(start_s) OVER (PARTITION BY game_id, period) AS p0
                FROM read_parquet(?))),
        g AS (
          SELECT *, coalesce(SUM(home_pts - away_pts) OVER (PARTITION BY game_id ORDER BY period, start_s, rn
                           ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS m0,
                 bool_and(reliable) OVER (PARTITION BY game_id) AS rel
          FROM st),
        s AS (
          SELECT game_id, period, start_s, seconds, rel,
                 CASE WHEN period = 4 THEN %s ELSE 0 END AS garb, ids
          FROM (SELECT *, home_ids AS ids FROM g UNION ALL SELECT *, away_ids FROM g)),
        p AS (
          SELECT game_id, CAST(TRIM(x) AS BIGINT) AS nba_id, period, start_s, seconds, garb, rel
          FROM (SELECT *, UNNEST(string_split(ids, ',')) AS x FROM s) WHERE TRIM(x) <> '')
        SELECT i.player_id, gm.game_id,
               SUM(p.seconds) AS sec_all,
               SUM(p.seconds) FILTER (WHERE p.period <= 2) AS sec_1h,
               SUM(p.garb) AS sec_garb,
               MIN(CASE WHEN p.period <= 4 THEN (p.period - 1) * 720 + p.start_s END) / 60.0 AS first_in,
               bool_and(p.rel) AS rel
        FROM p JOIN gm ON gm.nba_game = p.game_id JOIN idm i ON i.nba_id = p.nba_id
        GROUP BY 1, 2""" % garb, [path])
    n = con.execute("SELECT COUNT(DISTINCT game_id) FROM sm").fetchone()[0]
    print("    stints: %d games with role minutes" % n)
    return n > 0


def cols(con, view):
    return {c for (c,) in con.execute("SELECT column_name FROM (DESCRIBE SELECT * FROM %s)" % view).fetchall()}


def build(con, season, inj, out_dir, s3=None):
    bc = cols(con, "all_box")
    pick = lambda *names: next((n for n in names if n in bc), None)
    starter = pick("starter", "is_starter", "started")
    startpos = pick("start_position", "starting_position")
    st_sql = ("CAST(b.%s AS BOOLEAN)" % starter if starter else
              "(COALESCE(b.%s, '') <> '')" % startpos if startpos else "NULL::BOOLEAN")
    num = lambda c: "COALESCE(b.%s, 0)" % c if c in bc else "0"
    con.execute("""
        CREATE OR REPLACE TEMP TABLE b AS
        WITH inj AS (SELECT DISTINCT player_id, game_date FROM %s
                     WHERE player_id IS NOT NULL AND upper(status) = 'OUT')
        SELECT b.player_id, b.game_id, b.team_abbr, g.game_date,
               COALESCE(b.seconds_played, 0) / 60.0 AS min, %s AS starter,
               %s AS fga, %s AS fta, %s AS tov,
               CASE WHEN b.played THEN 'played'
                    WHEN i.player_id IS NOT NULL THEN 'out'
                    WHEN lower(trim(COALESCE(b.dnp_reason, 'did not play'))) IN ('did not play', 'dnp')
                         OR lower(b.dnp_reason) LIKE '%%coach%%' THEN 'coach'
                    ELSE 'out' END AS cls
        FROM all_box b JOIN all_games g ON g.game_id = b.game_id
        LEFT JOIN inj i ON i.player_id = b.player_id AND i.game_date = g.game_date
        WHERE g.season = ? AND g.season_type = 'regular' AND upper(COALESCE(g.league, 'NBA')) = 'NBA'
          AND b.player_id IS NOT NULL""" % (inj, st_sql, num("fga"), num("fta"), num("tov")), [season])
    if not con.execute("SELECT COUNT(*) FROM b").fetchone()[0]:
        return None
    # role minutes: garbage time out (where the stints reconcile), first half beside
    if stint_minutes(con, season, s3):
        con.execute("""
            CREATE OR REPLACE TEMP TABLE b AS
            SELECT b.* REPLACE (CASE WHEN sm.rel AND sm.sec_all > 0 AND b.cls = 'played'
                                     THEN greatest(sm.sec_all - sm.sec_garb, 0) / 60.0 ELSE b.min END AS min),
                   b.min AS min_box,
                   CASE WHEN sm.rel AND b.cls = 'played' THEN sm.sec_1h / 60.0
                        WHEN b.cls = 'coach' THEN 0 END AS min_1h,
                   CASE WHEN sm.rel AND b.cls = 'played' THEN sm.sec_garb / 60.0 END AS garb,
                   CASE WHEN sm.rel THEN sm.first_in END AS first_in
            FROM b LEFT JOIN sm USING (player_id, game_id)""")
    else:
        con.execute("""CREATE OR REPLACE TEMP TABLE b AS
                       SELECT *, min AS min_box, NULL::DOUBLE AS min_1h, NULL::DOUBLE AS garb,
                              NULL::DOUBLE AS first_in FROM b""")
    # every game of a player's time with a team, so a missing name is an absence
    con.execute("""
        CREATE OR REPLACE TEMP TABLE pg AS
        WITH tg AS (SELECT DISTINCT team_abbr, game_id, game_date FROM b),
             ten AS (SELECT player_id, team_abbr, MIN(game_date) AS d0, MAX(game_date) AS d1 FROM b GROUP BY 1, 2)
        SELECT t.player_id, t.team_abbr, g.game_id, g.game_date,
               COALESCE(b.cls, 'out') AS cls, COALESCE(b.min, 0) AS min, COALESCE(b.min_box, 0) AS min_box,
               b.min_1h, b.garb, b.first_in, b.starter,
               COALESCE(b.fga, 0) AS fga, COALESCE(b.fta, 0) AS fta, COALESCE(b.tov, 0) AS tov
        FROM ten t JOIN tg g ON g.team_abbr = t.team_abbr AND g.game_date BETWEEN t.d0 AND t.d1
        LEFT JOIN b ON b.player_id = t.player_id AND b.game_id = g.game_id""")
    # baseline: his last 10 active games before this one
    con.execute("""
        CREATE OR REPLACE TEMP TABLE act AS
        SELECT player_id, team_abbr, game_date,
               AVG(min) OVER w AS r, COUNT(*) OVER w AS n
        FROM pg WHERE cls <> 'out'
        WINDOW w AS (PARTITION BY player_id, team_abbr ORDER BY game_date ROWS BETWEEN %d PRECEDING AND CURRENT ROW)""" % (BASE_N - 1))
    con.execute("""
        CREATE OR REPLACE TEMP TABLE pgb AS
        SELECT p.*, a.r AS base, a.n AS base_n
        FROM pg p ASOF LEFT JOIN act a
          ON a.player_id = p.player_id AND a.team_abbr = p.team_abbr AND a.game_date < p.game_date""")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE tgm AS
        SELECT team_abbr, game_id,
               SUM(base) FILTER (WHERE cls = 'out' AND base_n >= 3 AND base >= %d) AS freed,
               SUM(fga + 0.44 * fta + tov) AS t_plays, SUM(min) AS t_min
        FROM pgb GROUP BY 1, 2""" % ROTATION_MIN)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE g AS
        SELECT p.*, COALESCE(t.freed, 0) AS freed, COALESCE(t.freed, 0) < %d AS healthy,
               CASE WHEN p.min >= 5 AND t.t_plays > 0
                    THEN 100 * (p.fga + 0.44 * p.fta + p.tov) * (t.t_min / 5) / (p.min * t.t_plays) END AS usg
        FROM pgb p JOIN tgm t USING (team_abbr, game_id)""" % HEALTHY_FREED)

    # ------------------------------------------------------------ season profile
    con.execute("""
        CREATE OR REPLACE TEMP TABLE prof AS
        SELECT player_id, team_abbr,
               COUNT(*) FILTER (WHERE cls <> 'out') AS g_active,
               COUNT(*) FILTER (WHERE cls = 'out') AS g_out,
               COUNT(*) FILTER (WHERE cls = 'coach') AS dnp_cd,
               COUNT(*) FILTER (WHERE cls <> 'out' AND healthy) AS h_g,
               AVG(min) FILTER (WHERE cls <> 'out' AND healthy) AS h_min,
               stddev_samp(min) FILTER (WHERE cls <> 'out' AND healthy) AS h_sd,
               COUNT(*) FILTER (WHERE cls <> 'out' AND freed >= %d) AS f_g,
               AVG(min) FILTER (WHERE cls <> 'out' AND freed >= %d) AS f_min,
               regr_slope(min, freed) FILTER (WHERE cls <> 'out') AS absorb,
               AVG(min_1h) FILTER (WHERE cls <> 'out' AND healthy) AS h_1h,
               SUM(garb) / NULLIF(SUM(min_box) FILTER (WHERE garb IS NOT NULL), 0) AS garb_share,
               median(first_in) FILTER (WHERE cls = 'played' AND NOT coalesce(starter, false)) AS bench_in,
               COUNT(*) FILTER (WHERE starter AND cls = 'played') AS gs
        FROM g GROUP BY 1, 2""" % (HEAVY_FREED, HEAVY_FREED))
    # understudies: his minutes when a regular teammate is out against when he plays
    con.execute("""
        CREATE OR REPLACE TEMP TABLE lift AS
        SELECT p.player_id, p.team_abbr, q.player_id AS mate,
               AVG(p.min) FILTER (WHERE q.cls = 'out') AS m_out, COUNT(*) FILTER (WHERE q.cls = 'out') AS n_out,
               AVG(p.min) FILTER (WHERE q.cls = 'played') AS m_in, COUNT(*) FILTER (WHERE q.cls = 'played') AS n_in
        FROM g p JOIN g q ON q.team_abbr = p.team_abbr AND q.game_id = p.game_id AND q.player_id <> p.player_id
        WHERE p.cls <> 'out' AND q.base >= 20
        GROUP BY 1, 2, 3
        HAVING COUNT(*) FILTER (WHERE q.cls = 'out') >= 3 AND COUNT(*) FILTER (WHERE q.cls = 'played') >= 5""")
    names = dict(con.execute("SELECT player_id, full_name FROM hot.players").fetchall())
    lifts = {}
    for pid, tm, mate, m_out, n_out, m_in, n_in in con.execute(
            "SELECT * FROM lift WHERE m_out - m_in >= 5 ORDER BY m_out - m_in DESC").fetchall():
        lst = lifts.setdefault((pid, tm), [])
        if len(lst) < 3:
            lst.append("%s +%.0f in %dg" % (names.get(mate, mate), m_out - m_in, n_out))
    prof = []
    for r in con.execute("SELECT * FROM prof").fetchall():
        d = dict(zip([x[0] for x in con.description], r))
        h, sd, f = d["h_min"], d["h_sd"], d["f_min"]
        d["fill_lift"] = (f - h) if (f is not None and h is not None and d["f_g"] >= 3) else None
        d["role"] = ("Mainstay" if h is not None and h >= 24 and (sd or 0) <= 6 and d["h_g"] >= 5 else
                     "Rotation" if h is not None and h >= 14 and d["h_g"] >= 5 else
                     "Fill-in" if d["fill_lift"] is not None and d["fill_lift"] >= 8 and (h or 0) < 14 else
                     "Situational" if h is not None and h >= 6 and (sd or 0) >= 7 else
                     "Fringe")
        d["lifts"] = "; ".join(lifts.get((d["player_id"], d["team_abbr"]), [])) or None
        d["season"] = season
        prof.append(d)

    # ------------------------------------------------------------ the week
    last = con.execute("SELECT MAX(game_date) FROM g").fetchone()[0]
    last = last if isinstance(last, date) else date.fromisoformat(str(last)[:10])
    week_end = last - timedelta(days=(last.weekday() + 1) % 7)      # the Sunday on or before the last game
    week_start = week_end - timedelta(days=6)
    con.execute("CREATE OR REPLACE TEMP TABLE wk AS SELECT * FROM g WHERE game_date BETWEEN ? AND ?", [week_start, week_end])
    con.execute("CREATE OR REPLACE TEMP TABLE pre AS SELECT * FROM g WHERE game_date < ?", [week_start])
    rows = con.execute("""
        WITH w AS (
          SELECT player_id, team_abbr,
                 COUNT(*) FILTER (WHERE cls <> 'out') AS wk_g,
                 COUNT(*) FILTER (WHERE cls = 'out') AS wk_out,
                 COUNT(*) FILTER (WHERE cls = 'coach') AS wk_dnp,
                 AVG(min) FILTER (WHERE cls <> 'out') AS wk_min,
                 AVG(min_box) FILTER (WHERE cls <> 'out') AS wk_box,
                 AVG(min_1h) FILTER (WHERE cls <> 'out') AS wk_1h,
                 COUNT(*) FILTER (WHERE cls <> 'out' AND healthy) AS wk_h_g,
                 AVG(min) FILTER (WHERE cls <> 'out' AND healthy) AS wk_h_min,
                 AVG(freed) FILTER (WHERE cls <> 'out') AS wk_freed,
                 COUNT(*) FILTER (WHERE starter AND cls = 'played') AS wk_gs,
                 SUM(usg * min) FILTER (WHERE usg IS NOT NULL) / NULLIF(SUM(min) FILTER (WHERE usg IS NOT NULL), 0) AS wk_usg
          FROM wk GROUP BY 1, 2),
        p AS (
          SELECT player_id, team_abbr,
                 AVG(min) AS pre_min, COUNT(*) AS pre_g, AVG(min_box) AS pre_box, AVG(min_1h) AS pre_1h,
                 AVG(min) FILTER (WHERE healthy) AS pre_h_min, COUNT(*) FILTER (WHERE healthy) AS pre_h_g,
                 AVG(CASE WHEN starter AND cls = 'played' THEN 1.0 ELSE 0.0 END) AS pre_gs_rate,
                 SUM(usg * min) FILTER (WHERE usg IS NOT NULL) / NULLIF(SUM(min) FILTER (WHERE usg IS NOT NULL), 0) AS pre_usg
          FROM (SELECT *, row_number() OVER (PARTITION BY player_id, team_abbr ORDER BY game_date DESC) AS k
                FROM pre WHERE cls <> 'out') WHERE k <= %d
          GROUP BY 1, 2),
        o AS (SELECT player_id, team_abbr, COUNT(*) AS out14 FROM pre
              WHERE cls = 'out' AND game_date >= ? GROUP BY 1, 2)
        SELECT w.*, p.pre_min, p.pre_g, p.pre_box, p.pre_1h, p.pre_h_min, p.pre_h_g, p.pre_gs_rate, p.pre_usg, COALESCE(o.out14, 0) AS out14
        FROM w LEFT JOIN p USING (player_id, team_abbr) LEFT JOIN o USING (player_id, team_abbr)
        WHERE w.wk_g >= 2""" % PRIOR_N, [week_start - timedelta(days=14)]).fetchall()
    wcols = [x[0] for x in con.description]
    # leapfrogs: games he jumped while a healthy regular lost minutes
    leap = {}
    for pid, tm, gid, mate, mcls, mmin, mbase in con.execute("""
            SELECT p.player_id, p.team_abbr, p.game_id, q.player_id, q.cls, q.min, q.base
            FROM wk p JOIN wk q ON q.team_abbr = p.team_abbr AND q.game_id = p.game_id AND q.player_id <> p.player_id
            WHERE p.cls = 'played' AND p.base IS NOT NULL AND p.min >= p.base + ?
              AND q.base >= 10 AND (q.cls = 'coach' OR (q.cls = 'played' AND q.min <= q.base - ?))""",
                                                        [LEAP_UP, LEAP_DOWN]).fetchall():
        d = leap.setdefault((pid, tm), {})
        d.setdefault(mate, set()).add(gid)
    absent = {}
    for tm, mate, n, base in con.execute("""SELECT team_abbr, player_id, COUNT(*), AVG(base) FROM wk
                                             WHERE cls = 'out' AND base >= ? GROUP BY 1, 2 ORDER BY 4 DESC""",
                                          [ROTATION_MIN]).fetchall():
        absent.setdefault(tm, []).append("%s (%.0f min, out %d)" % (names.get(mate, mate), base, n))
    weekly = []
    for r in rows:
        d = dict(zip(wcols, r))
        if d["pre_g"] is None or d["pre_g"] < 3:
            continue
        delta = (d["wk_min"] or 0) - (d["pre_min"] or 0)
        h_delta = (d["wk_h_min"] - d["pre_h_min"]) if (d["wk_h_g"] and d["pre_h_min"] is not None and d["pre_h_g"] >= 3) else None
        gs_delta = d["wk_gs"] - (d["pre_gs_rate"] or 0) * d["wk_g"] if d["pre_gs_rate"] is not None else 0
        usg_delta = (d["wk_usg"] - d["pre_usg"]) if (d["wk_usg"] is not None and d["pre_usg"] is not None) else None
        lp = leap.get((d["player_id"], d["team_abbr"]), {})
        leap_games = set().union(*lp.values()) if lp else set()
        box_delta = (d["wk_box"] or 0) - (d["pre_box"] or 0)
        h1_delta = (d["wk_1h"] - d["pre_1h"]) if (d["wk_1h"] is not None and d["pre_1h"] is not None) else None
        cls, note = None, None
        if box_delta >= DELTA and delta < 3:
            cls, note = "garbage", "box minutes +%.0f, role minutes +%.0f: the extra came in garbage time" % (box_delta, delta)
        elif (delta >= DELTA or gs_delta >= 2) and d["out14"] >= 2 and d["wk_out"] == 0:
            cls, note = "back", "back from %d missed games" % d["out14"]
        elif delta >= DELTA or gs_delta >= 2:
            if len(leap_games) >= 2:
                cls = "leapfrog"
                note = "over " + ", ".join("%s (%dg)" % (names.get(m, m), len(gs)) for m, gs in
                                           sorted(lp.items(), key=lambda kv: -len(kv[1]))[:3])
            elif h_delta is not None and h_delta >= DELTA:
                cls, note = "earned", "up %.0f min in healthy games" % h_delta
            elif (d["wk_freed"] or 0) >= HEALTHY_FREED:
                cls = "fill"
                note = "out: " + ", ".join(absent.get(d["team_abbr"], [])[:3])
            else:
                cls = "up"
        elif (delta <= -DELTA or (d["wk_dnp"] >= 2 and (d["pre_min"] or 0) >= 12)) and d["wk_out"] == 0:
            cls = "lost"
            takers = sorted(((k[0], v) for k, v in leap.items() if k[1] == d["team_abbr"]
                             and d["player_id"] in v), key=lambda kv: -len(kv[1]))
            note = ("minutes to " + ", ".join(names.get(t, t) for t, _ in takers[:3])) if takers else (
                "%d DNP-CD" % d["wk_dnp"] if d["wk_dnp"] else None)
        elif usg_delta is not None and abs(usg_delta) >= USG_DELTA and (d["pre_min"] or 0) >= 15 and abs(delta) < DELTA:
            cls = "usage_up" if usg_delta > 0 else "usage_down"
            note = "usage %.1f → %.1f" % (d["pre_usg"], d["wk_usg"])
        if not cls:
            continue
        if h1_delta is not None and cls not in ("garbage", "usage_up", "usage_down"):
            note = ((note + " · ") if note else "") + "1st half %+.1f" % h1_delta
        d.update(cls=cls, note=note, delta=delta, box_delta=box_delta, h1_delta=h1_delta, h_delta=h_delta, gs_delta=gs_delta, usg_delta=usg_delta,
                 week_start=str(week_start), week_end=str(week_end), season=season,
                 leap_games=len(leap_games))
        weekly.append(d)

    import json
    def write(rows_, path):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            for r in rows_:
                f.write(json.dumps(r, default=str) + "\n")
            tmp = f.name
        con.execute("COPY (SELECT * FROM read_json_auto('%s', format='newline_delimited')) TO '%s' "
                    "(FORMAT PARQUET, COMPRESSION ZSTD)" % (tmp, path))
        os.remove(tmp)
    pp = os.path.join(out_dir, "%s_players.parquet" % season)
    wp = os.path.join(out_dir, "weekly_%s.parquet" % week_end)
    write(prof, pp)
    if weekly:
        write(weekly, wp)
    return pp, (wp if weekly else None), week_start, week_end, prof, weekly


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seasons")
    ap.add_argument("--no-upload", action="store_true")
    a = ap.parse_args()
    env = PA.load_env()
    s3, bucket = PA.s3c(env), env["R2_BUCKET_NAME"]
    con = PA.connect()
    held = [s for (s,) in con.execute("SELECT DISTINCT season FROM all_games ORDER BY 1").fetchall()]
    seasons = a.seasons.split(",") if a.seasons else held[-1:]
    try:
        con.execute("SELECT 1 FROM hot.injury_rows LIMIT 1")
        inj = "hot.injury_rows"
    except Exception:
        inj = "(SELECT NULL::VARCHAR AS player_id, NULL::DATE AS game_date, NULL::VARCHAR AS status WHERE FALSE)"
    with tempfile.TemporaryDirectory() as tmp:
        for s in seasons:
            got = build(con, s, inj, tmp, (s3, bucket))
            if not got:
                print("  %s: no regular-season games" % s)
                continue
            pp, wp, ws, we, prof, weekly = got
            roles = {}
            for p in prof:
                roles[p["role"]] = roles.get(p["role"], 0) + 1
            kinds = {}
            for w in weekly:
                kinds[w["cls"]] = kinds.get(w["cls"], 0) + 1
            print("  %s: %d player-teams (%s)" % (s, len(prof), ", ".join("%s %d" % kv for kv in sorted(roles.items()))))
            print("    week %s to %s: %s" % (ws, we, ", ".join("%s %d" % kv for kv in sorted(kinds.items())) or "no changes flagged"))
            if a.no_upload:
                continue
            s3.upload_file(pp, bucket, "v2/rotation/%s_players.parquet" % s)
            if wp and s == held[-1]:
                s3.upload_file(wp, bucket, "v2/rotation/weekly/%s.parquet" % we)
                s3.upload_file(wp, bucket, "v2/rotation/weekly_latest.parquet")


if __name__ == "__main__":
    main()
