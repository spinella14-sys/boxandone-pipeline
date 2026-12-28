#!/usr/bin/env python3
"""
build_usage.py — usage barometers: how a player's game changes with his usage.

Every game he played 12+ minutes gets its own USG%, AST%, TOV%, rebound,
steal and block rates (the Stat Database's formulas, at game grain: team and
opponent totals from that game), his true shooting, his box +/-, whether his
team won, and — from the lineup stints, 2019-20 on — his on-court offensive
and defensive ratings. Then his games are grouped two ways:

  rel   against his own usual: his season USG% (minute-weighted), and games
        6+ points below, 2-6 below, within 2, 2-6 above, 6+ above it
  abs   by USG% itself: under 15, 15-20, 20-25, 25-30, 30-35, 35+

and each group gets his record, minutes, scoring, creation (AST%, AST:USG),
ball control (TOV%, TO:USG), impact (+/-, on-court ratings), and the defense
and glass (DRB%, ORB%, STL%, BLK%, on-court DRtg) — the question being
whether carrying more of the offense costs him at the other end, and where
his best usage sits.

The league study averages, over every player-season with 20+ qualifying
games, how each stat moves from his season figure to his games in each
group — within the same player, so a high-usage star is never compared with
a low-usage role player.

    python3 build_usage.py                          # current season, then career + study (nightly)
    python3 build_usage.py --seasons 1996-97,...    # backfill

Writes v2/usage/{season}.parquet, v2/usage/career.parquet, v2/usage/study.parquet.
"""
import argparse
import os
import sys
import tempfile

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
os.chdir(HOME)

import parse_assists as PA   # noqa: E402

MIN_MP = 12.0
STUDY_G = 20
REL = [("Much lower", -99, -6), ("Lower", -6, -2), ("Usual", -2, 2), ("Higher", 2, 6), ("Much higher", 6, 99)]
ABS = [("Under 15", 0, 15), ("15–20", 15, 20), ("20–25", 20, 25), ("25–30", 25, 30), ("30–35", 30, 35), ("35+", 35, 999)]
RATES = ("usg", "astp", "orbp", "drbp", "trbp", "stlp", "blkp")
NEED = ("game_id", "player_id", "team_abbr", "seconds_played", "pts", "fgm", "fga", "fg3a",
        "fta", "orb", "drb", "ast", "stl", "blk", "tov")


def cols(con, view):
    return {c for (c,) in con.execute("SELECT column_name FROM (DESCRIBE SELECT * FROM %s)" % view).fetchall()}


def stints(con, season, s3, bucket):
    """on(player_id, game_id, o_pts, d_pts, o_poss, d_poss, on_sec) from reliable stints, or False."""
    try:
        import build_onoff as BO
        import export_game_lineups as X
        import compute_rapm as RP
        path = BO.stints_file(s3, bucket, season)
        if not path:
            return False
        gmap = X.maps()[0]
        pmap = RP.nba_to_ours()
    except Exception as e:
        print("    (no stints for %s: %s)" % (season, str(e).split("\n")[0][:70]))
        return False
    sc = {c for (c,) in con.execute("SELECT column_name FROM (DESCRIBE SELECT * FROM read_parquet(?))", [path]).fetchall()}
    if not {"home_poss", "away_poss", "home_pts", "away_pts"} <= sc:
        return False
    con.execute("CREATE OR REPLACE TEMP TABLE gm (nba_game VARCHAR, game_id VARCHAR)")
    con.executemany("INSERT INTO gm VALUES (?, ?)", [(str(k), str(v)) for k, v in gmap.items()])
    con.execute("CREATE OR REPLACE TEMP TABLE idm (nba_id BIGINT, player_id VARCHAR)")
    con.executemany("INSERT INTO idm VALUES (?, ?)", [(int(k), v) for k, v in pmap.items() if str(k).isdigit()])
    rel = "reliable" if "reliable" in sc else "TRUE"
    con.execute("""
        CREATE OR REPLACE TEMP TABLE onc AS
        WITH s AS (SELECT game_id, seconds, home_ids AS ids, home_pts AS o_pts, away_pts AS d_pts,
                          home_poss AS o_poss, away_poss AS d_poss FROM read_parquet(?) WHERE %s
                   UNION ALL
                   SELECT game_id, seconds, away_ids, away_pts, home_pts, away_poss, home_poss FROM read_parquet(?) WHERE %s),
             p AS (SELECT *, CAST(TRIM(x) AS BIGINT) AS nba_id
                   FROM (SELECT *, UNNEST(string_split(ids, ',')) AS x FROM s) WHERE TRIM(x) <> '')
        SELECT i.player_id, gm.game_id, SUM(o_pts) AS o_pts, SUM(d_pts) AS d_pts,
               SUM(o_poss) AS o_poss, SUM(d_poss) AS d_poss, SUM(seconds) AS on_sec
        FROM p JOIN gm ON gm.nba_game = p.game_id JOIN idm i ON i.nba_id = p.nba_id
        GROUP BY 1, 2""" % (rel, rel), [path, path])
    return True


def build_season(con, season, out, s3, bucket):
    bc = cols(con, "all_box")
    miss = [c for c in NEED if c not in bc]
    if miss:
        sys.exit("  all_box is missing %s — nothing written.\n  Its columns: %s" % (", ".join(miss), ", ".join(sorted(bc))))
    pm = "b.plus_minus" if "plus_minus" in bc else "NULL::DOUBLE"
    con.execute("""
        CREATE OR REPLACE TEMP TABLE bx AS
        SELECT b.*, g.season_type FROM all_box b JOIN all_games g USING (game_id)
        WHERE g.season = ? AND g.season_type IN ('regular', 'playoff')
          AND upper(COALESCE(g.league, 'NBA')) = 'NBA'""", [season])
    if not con.execute("SELECT COUNT(*) FROM bx").fetchone()[0]:
        return False
    con.execute("""
        CREATE OR REPLACE TEMP TABLE tm AS
        WITH t AS (SELECT game_id, team_abbr, SUM(COALESCE(seconds_played, 0)) / 60.0 AS team_mp,
                          SUM(fga) AS fga, SUM(fta) AS fta, SUM(tov) AS tov, SUM(fgm) AS fgm, SUM(orb) AS orb,
                          SUM(drb) AS drb, SUM(pts) AS pts, SUM(fg3a) AS fg3a
                   FROM bx GROUP BY 1, 2)
        SELECT t.*, o.pts AS opp_pts, o.orb AS opp_orb, o.drb AS opp_drb, o.fga AS opp_fga, o.fg3a AS opp_fg3a,
               0.5 * ((t.fga + 0.44 * t.fta - t.orb + t.tov) + (o.fga + 0.44 * o.fta - o.orb + o.tov)) AS poss
        FROM t JOIN t o ON o.game_id = t.game_id AND o.team_abbr <> t.team_abbr""")
    have_on = stints(con, season, s3, bucket)
    on_join = "LEFT JOIN onc ON onc.player_id = b.player_id AND onc.game_id = b.game_id" if have_on else ""
    on_cols = ("onc.o_pts, onc.d_pts, onc.o_poss, onc.d_poss, onc.on_sec" if have_on else
               "NULL::DOUBLE AS o_pts, NULL::DOUBLE AS d_pts, NULL::DOUBLE AS o_poss, NULL::DOUBLE AS d_poss, NULL::DOUBLE AS on_sec")
    # every qualifying game, with its rates (formulas as in the site's data.js)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE pg AS
        WITH x AS (
          SELECT b.player_id, b.game_id, b.season_type, b.team_abbr,
                 COALESCE(b.seconds_played, 0) / 60.0 AS mp, b.pts, b.fgm, b.fga, b.fta, b.tov, b.ast,
                 b.orb, b.drb, b.stl, b.blk, %s AS pm, t.pts > t.opp_pts AS win,
                 t.team_mp / 5 AS tm5, t.fga + 0.44 * t.fta + t.tov AS t_plays, t.fgm AS t_fgm,
                 t.orb + t.opp_drb AS orb_ch, t.drb + t.opp_orb AS drb_ch, t.orb + t.drb + t.opp_orb + t.opp_drb AS trb_ch,
                 t.poss, t.opp_fga - t.opp_fg3a AS opp_twos, %s
          FROM bx b JOIN tm t ON t.game_id = b.game_id AND t.team_abbr = b.team_abbr %s
          WHERE b.player_id IS NOT NULL AND COALESCE(b.seconds_played, 0) >= %d)
        SELECT *, fga + 0.44 * fta + tov AS plays, fga + 0.44 * fta AS tsa,
               100 * (fga + 0.44 * fta + tov) * tm5 / NULLIF(mp * t_plays, 0) AS usg,
               100 * ast / NULLIF(mp / tm5 * t_fgm - fgm, 0) AS astp,
               100 * orb * tm5 / NULLIF(mp * orb_ch, 0) AS orbp,
               100 * drb * tm5 / NULLIF(mp * drb_ch, 0) AS drbp,
               100 * (orb + drb) * tm5 / NULLIF(mp * trb_ch, 0) AS trbp,
               100 * stl * tm5 / NULLIF(mp * poss, 0) AS stlp,
               100 * blk * tm5 / NULLIF(mp * opp_twos, 0) AS blkp
        FROM x""" % (pm, on_cols, on_join, int(MIN_MP * 60)))
    # his usual: minute-weighted season USG%, per season type
    con.execute("""
        CREATE OR REPLACE TEMP TABLE pgb AS
        SELECT p.*, p.usg - m.mu AS rel_usg
        FROM pg p JOIN (SELECT player_id, season_type, SUM(usg * mp) / SUM(mp) AS mu
                        FROM pg WHERE usg IS NOT NULL GROUP BY 1, 2) m USING (player_id, season_type)
        WHERE p.usg IS NOT NULL""")
    case = lambda col, bands: "CASE " + " ".join(
        "WHEN %s >= %s AND %s < %s THEN '%d|%s'" % (col, lo, col, hi, i, name) for i, (name, lo, hi) in enumerate(bands)) + " END"
    wavg = ",\n               ".join("SUM(%s * mp) / NULLIF(SUM(mp) FILTER (WHERE %s IS NOT NULL), 0) AS %s" % (r, r, r) for r in RATES)
    agg = """
        COUNT(*) AS g, SUM(CASE WHEN win THEN 1 ELSE 0 END) AS w, SUM(CASE WHEN win THEN 0 ELSE 1 END) AS l,
        AVG(mp) AS min, AVG(pts) AS pts, SUM(mp) AS s_mp, SUM(pts) AS s_pts, SUM(tsa) AS s_tsa,
        SUM(tov) AS s_tov, SUM(plays) AS s_plays, SUM(pm) AS s_pm, COUNT(pm) AS n_pm,
        SUM(o_pts) AS s_o_pts, SUM(d_pts) AS s_d_pts, SUM(o_poss) AS s_o_poss, SUM(d_poss) AS s_d_poss,
        SUM(on_sec) / 60.0 AS on_min,
        %s""" % wavg
    con.execute("""
        CREATE OR REPLACE TEMP TABLE bands AS
        SELECT player_id, season_type, 'all' AS kind, 'All games' AS band, -1 AS band_order, %s FROM pgb GROUP BY 1, 2
        UNION ALL
        SELECT player_id, season_type, 'rel', split_part(b, '|', 2), CAST(split_part(b, '|', 1) AS INT), %s
        FROM (SELECT *, %s AS b FROM pgb) GROUP BY player_id, season_type, b
        UNION ALL
        SELECT player_id, season_type, 'abs', split_part(b, '|', 2), CAST(split_part(b, '|', 1) AS INT), %s
        FROM (SELECT *, %s AS b FROM pgb) GROUP BY player_id, season_type, b""" % (
        agg, agg, case("rel_usg", REL), agg, case("usg", ABS)))
    con.execute("COPY (SELECT ? AS season, * FROM bands) TO '%s' (FORMAT PARQUET, COMPRESSION ZSTD)" % out, [season])
    n = con.execute("SELECT COUNT(DISTINCT player_id), SUM(g) FILTER (WHERE kind = 'all') FROM bands").fetchone()
    print("  %s: %d players, %d qualifying games%s" % (season, n[0], n[1] or 0, "" if have_on else " (no on-court ratings)"))
    return True


DERIVED = """
    g, w, l, s_mp, min, pts, s_pts, s_tsa, s_tov, s_plays, s_pm, n_pm, s_o_pts, s_d_pts, s_o_poss, s_d_poss, on_min,
    usg, astp, orbp, drbp, trbp, stlp, blkp,
    s_pts / NULLIF(2 * s_tsa, 0) AS ts, s_tov / NULLIF(s_plays, 0) AS tovp,
    astp / NULLIF(usg, 0) AS ast_usg, 100 * (s_tov / NULLIF(s_plays, 0)) / NULLIF(usg, 0) AS tov_usg,
    s_pm / NULLIF(n_pm, 0) AS pm, w / NULLIF(g, 0) AS wpct,
    100 * s_o_pts / NULLIF(s_o_poss, 0) AS on_ortg, 100 * s_d_pts / NULLIF(s_d_poss, 0) AS on_drtg,
    100 * s_o_pts / NULLIF(s_o_poss, 0) - 100 * s_d_pts / NULLIF(s_d_poss, 0) AS on_net"""


def finish_files(con, paths, out_dir):
    """Per-season files with derived columns, the career file and the league study."""
    src = "read_parquet([%s], union_by_name=true)" % ", ".join("'%s'" % p for p in paths)
    con.execute("CREATE OR REPLACE TEMP TABLE allb AS SELECT * FROM %s" % src)
    # career, regular season: counts summed, rates minute-weighted across seasons
    wr = ",\n          ".join("SUM(%s * s_mp) / NULLIF(SUM(s_mp) FILTER (WHERE %s IS NOT NULL), 0) AS %s" % (r, r, r) for r in RATES)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE car AS
        SELECT player_id, 'career' AS season, 'regular' AS season_type, kind, band, band_order,
          SUM(g) AS g, SUM(w) AS w, SUM(l) AS l, SUM(s_mp) AS s_mp, SUM(s_mp) / SUM(g) AS min, SUM(s_pts) / SUM(g) AS pts,
          SUM(s_pts) AS s_pts, SUM(s_tsa) AS s_tsa, SUM(s_tov) AS s_tov, SUM(s_plays) AS s_plays,
          SUM(s_pm) AS s_pm, SUM(n_pm) AS n_pm, SUM(s_o_pts) AS s_o_pts, SUM(s_d_pts) AS s_d_pts,
          SUM(s_o_poss) AS s_o_poss, SUM(s_d_poss) AS s_d_poss, SUM(on_min) AS on_min,
          %s
        FROM allb WHERE season_type = 'regular' GROUP BY player_id, kind, band, band_order""" % wr)
    con.execute("COPY (SELECT player_id, season, season_type, kind, band, band_order, %s FROM car) TO '%s' "
                "(FORMAT PARQUET, COMPRESSION ZSTD)" % (DERIVED, os.path.join(out_dir, "career.parquet")))
    # the study: within-player change from his season figure, regular season
    stats = ["ts", "astp", "ast_usg", "tovp", "tov_usg", "drbp", "orbp", "trbp", "stlp", "blkp",
             "on_drtg", "on_ortg", "on_net", "wpct", "pm", "min", "pts", "usg"]
    con.execute("CREATE OR REPLACE TEMP TABLE d AS SELECT season, player_id, season_type, kind, band, band_order, %s FROM allb"
                % DERIVED)
    deltas = ",\n          ".join("SUM((b.%s - a.%s) * b.g) / NULLIF(SUM(b.g) FILTER (WHERE b.%s IS NOT NULL AND a.%s IS NOT NULL), 0) AS d_%s"
                                  % (s, s, s, s, s) for s in stats)
    means = ",\n          ".join("SUM(b.%s * b.g) / NULLIF(SUM(b.g) FILTER (WHERE b.%s IS NOT NULL), 0) AS %s" % (s, s, s) for s in stats)
    body = """
        SELECT %%s AS season, b.kind, b.band, b.band_order, COUNT(*) AS n_players, SUM(b.g) AS g,
          %s,
          %s
        FROM d b JOIN d a ON a.player_id = b.player_id AND a.season = b.season AND a.season_type = b.season_type
                         AND a.kind = 'all'
        WHERE b.season_type = 'regular' AND b.kind <> 'all' AND a.g >= %d
        GROUP BY %%s b.kind, b.band, b.band_order""" % (deltas, means, STUDY_G)
    con.execute("COPY (%s UNION ALL %s) TO '%s' (FORMAT PARQUET, COMPRESSION ZSTD)" % (
        body % ("b.season", "b.season,"), body % ("'all'", ""), os.path.join(out_dir, "study.parquet")))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="build", choices=["build"])
    ap.add_argument("--seasons")
    ap.add_argument("--no-upload", action="store_true")
    a = ap.parse_args()
    env = PA.load_env()
    s3, bucket = PA.s3c(env), env["R2_BUCKET_NAME"]
    con = PA.connect()
    held = [s for (s,) in con.execute("SELECT DISTINCT season FROM all_games ORDER BY 1").fetchall()]
    seasons = a.seasons.split(",") if a.seasons else held[-1:]
    with tempfile.TemporaryDirectory() as tmp:
        raw = {}
        for s in seasons:
            if s not in held:
                print("  %s: no games" % s)
                continue
            p = os.path.join(tmp, "raw_%s.parquet" % s)
            if build_season(con, s, p, s3, bucket):
                raw[s] = p
        if not raw:
            return
        # every other season's file, from R2, for the career file and the study
        for s in held:
            if s in raw or s3 is None:
                continue
            p = os.path.join(tmp, "raw_%s.parquet" % s)
            try:
                s3.download_file(bucket, "v2/usage/raw/%s.parquet" % s, p)
                raw[s] = p
            except Exception:
                pass
        finish_files(con, list(raw.values()), tmp)
        for s, p in raw.items():
            out = os.path.join(tmp, "%s.parquet" % s)
            con.execute("COPY (SELECT season, player_id, season_type, kind, band, band_order, %s FROM read_parquet('%s')) "
                        "TO '%s' (FORMAT PARQUET, COMPRESSION ZSTD)" % (DERIVED, p, out))
        n = con.execute("SELECT COUNT(DISTINCT player_id) FROM read_parquet('%s')" % os.path.join(tmp, "career.parquet")).fetchone()[0]
        print("  career: %d players from %d seasons; study written" % (n, len(raw)))
        if a.no_upload:
            for s in seasons:
                if s in raw:
                    show(con, os.path.join(tmp, "%s.parquet" % s), os.path.join(tmp, "study.parquet"))
            return
        for s in seasons:
            if s in raw:
                s3.upload_file(raw[s], bucket, "v2/usage/raw/%s.parquet" % s)
                s3.upload_file(os.path.join(tmp, "%s.parquet" % s), bucket, "v2/usage/%s.parquet" % s)
        s3.upload_file(os.path.join(tmp, "career.parquet"), bucket, "v2/usage/career.parquet")
        s3.upload_file(os.path.join(tmp, "study.parquet"), bucket, "v2/usage/study.parquet")


def show(con, season_file, study_file):
    print("\n  league, within-player, by his usual (all seasons):")
    for r in con.execute("""SELECT band, n_players, g, d_usg, d_ts, d_ast_usg, d_tov_usg, d_drbp, d_stlp, d_blkp, d_on_drtg, d_wpct
                            FROM read_parquet(?) WHERE season = 'all' AND kind = 'rel' ORDER BY band_order""", [study_file]).fetchall():
        f = lambda v, m=1, d=1: "  —  " if v is None else ("%+.*f" % (d, v * m)).rjust(6)
        print("    %-12s %5d pl %6d g  USG%s TS%s AST:USG%s TO:USG%s DRB%%%s STL%%%s BLK%%%s DRtg%s W%%%s" % (
            r[0], r[1], r[2], f(r[3]), f(r[4], 100), f(r[5], 1, 2), f(r[6], 1, 2), f(r[7]), f(r[8]), f(r[9]), f(r[10]), f(r[11], 100)))


if __name__ == "__main__":
    main()
