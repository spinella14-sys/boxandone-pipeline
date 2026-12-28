#!/usr/bin/env python3
"""
build_final5.py — the Final 5 report: every clutch game, recapped.

Clutch is the NBA's definition: the last five minutes of the fourth quarter or
any overtime, with the score within five. Here it is judged event by event
from the play-by-play (the running score after every make), not from the
score when a lineup checked in — so a game that tightens to five with 2:40
left counts from 2:40, and one that pulls away stops counting when it does.

For each clutch game:
  the result, when clutch time began, how long it lasted, lead changes and ties
  each team's clutch points, and the margin over the final five minutes
  every player's clutch line: minutes, points, FG, 3P, FT, turnovers, +/-
    (minutes and +/- from the lineup stints, 2019-20 on)
  the five on the floor at the finish
  the key plays: every clutch make, miss in the final minute, and turnover
  a one-line recap, written by rule (go-ahead shot, top scorer, last miss)

Context, so a 2-point win means what it should:
  each team's record entering the game
  who was missing: regulars (20+ minutes a game over 5+ games) who didn't play
  a weight for the study: the opponent's win% entering (min 10 games, else
  .500) x a health factor (1.0 both teams whole, 0.6 one regular out across
  both sides, 0.3 two or more)

Per team and season, the study table: clutch games, record, clutch points for
and against, record against .500+ teams, record at full strength, and the
weighted win% from the weights above.

    python3 build_final5.py                       # current season (the nightly step)
    python3 build_final5.py --seasons 2019-20,2020-21
    python3 build_final5.py --date 2026-12-27 --no-upload    # print one night

Writes v2/final5/{season}_games.parquet and v2/final5/{season}_teams.parquet.
"""
import argparse
import json
import os
import sys
import tempfile

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
os.chdir(HOME)

import parse_assists as PA   # noqa: E402  (connect(): all_box, all_games, all_pbp, hot)

WINDOW = 300
MARGIN = 5
REGULAR_MIN = 20.0    # a "regular": 20+ minutes a game
REGULAR_G = 5
GOOD_G = 10           # games before a record counts toward "good team"
HEALTH = {0: 1.0, 1: 0.6}
HEALTH_MORE = 0.3
CANON = {"BRK": "BKN", "CHO": "CHA", "PHO": "PHX", "NOH": "NOP", "NJN": "BKN"}


def canon(a):
    return CANON.get((a or "").upper(), (a or "").upper())


def cols(con, view):
    return {c for (c,) in con.execute("SELECT column_name FROM (DESCRIBE SELECT * FROM %s)" % view).fetchall()}


def clock(sec):
    sec = max(0, int(round(sec)))
    return "%d:%02d" % (sec // 60, sec % 60)


def per_label(p):
    return "Q%d" % p if p <= 4 else ("OT" if p == 5 else "%dOT" % (p - 4))


def plen(p):
    return 720 if p <= 4 else 300


# ---------------------------------------------------------------- inputs

def need_pbp(con):
    pc = cols(con, "all_pbp")
    need = {"game_id", "period", "seconds_left", "player_id", "description", "is_field_goal",
            "shot_result", "shot_value"}
    miss = need - pc
    if miss:
        sys.exit("  all_pbp is missing %s — nothing written.\n  Its columns: %s\n  Send me this output."
                 % (", ".join(sorted(miss)), ", ".join(sorted(pc))))
    seq = next((c for c in ("action_number", "seq", "event_num", "eventnum", "action_id", "order_num") if c in pc), None)
    return pc, seq


def game_sides(con, season):
    """game_id -> dict(date, type, home, away) with canonical abbreviations."""
    gc = cols(con, "all_games")
    pick = lambda *n: next((x for x in n if x in gc), None)
    h, a = pick("home_abbr", "home_team_abbr", "home_team", "home"), pick("away_abbr", "away_team_abbr", "away_team", "away")
    if h and a:
        rows = con.execute("SELECT game_id, game_date, season_type, %s, %s FROM all_games WHERE season = ? "
                           "AND upper(COALESCE(league, 'NBA')) = 'NBA'" % (h, a), [season]).fetchall()
        return {g: dict(date=d, type=t, home=canon(x), away=canon(y)) for g, d, t, x, y in rows}
    bc = cols(con, "all_box")
    if "is_home" not in bc:
        sys.exit("  can't tell home from away: all_games has none of home_abbr/home_team, all_box has no is_home.\n"
                 "  all_games columns: %s" % ", ".join(sorted(gc)))
    rows = con.execute("""
        SELECT g.game_id, ANY_VALUE(g.game_date), ANY_VALUE(g.season_type),
               ANY_VALUE(b.team_abbr) FILTER (WHERE b.is_home), ANY_VALUE(b.team_abbr) FILTER (WHERE NOT b.is_home)
        FROM all_games g JOIN all_box b USING (game_id) WHERE g.season = ? GROUP BY 1""", [season]).fetchall()
    return {g: dict(date=d, type=t, home=canon(x), away=canon(y)) for g, d, t, x, y in rows}


def box(con, season):
    """(game_id, player_id) -> team; plus per-game played/out lists for the health check."""
    bc = cols(con, "all_box")
    rows = con.execute("""
        SELECT b.game_id, b.player_id, b.team_abbr, COALESCE(b.seconds_played, 0), b.played, b.dnp_reason, g.game_date
        FROM all_box b JOIN all_games g USING (game_id)
        WHERE g.season = ? AND b.player_id IS NOT NULL""", [season]).fetchall()
    pts = "pts" in bc
    return rows, pts


def names(con):
    try:
        return dict(con.execute("SELECT player_id, full_name FROM hot.players").fetchall())
    except Exception:
        return {}


# ---------------------------------------------------------------- the build

def season_events(con, season, seq):
    order = ", %s" % seq if seq else ""
    return con.execute("""
        SELECT e.game_id, e.period, e.seconds_left, e.player_id, e.description,
               COALESCE(e.is_field_goal, false) AS fg, e.shot_result = 'Made' AS made,
               COALESCE(e.shot_value, 2) AS val %s
        FROM all_pbp e JOIN all_games g ON g.game_id = e.game_id
        WHERE g.season = ?
          AND (e.period >= 4 OR (e.is_field_goal AND e.shot_result = 'Made')
               OR lower(COALESCE(e.description, '')) LIKE '%%free throw%%')
        ORDER BY e.game_id, e.period, e.seconds_left DESC %s""" % ((", e.%s AS seq" % seq) if seq else ", NULL AS seq", order),
        [season]).fetchall()


def classify(ev):
    """-> (kind, points, made) for one event; kind in fg/ft/tov/other."""
    _, _, _, _, desc, fg, made, val, _ = ev
    d = (desc or "").lower()
    if fg:
        return "fg", (int(val) if made else 0), bool(made), int(val)
    if "free throw" in d:
        ok = not d.startswith("miss") and " miss " not in d
        return "ft", (1 if ok else 0), ok, 1
    if "turnover" in d:
        return "tov", 0, False, 0
    return "other", 0, False, 0


def stints_for(s3, bucket, season, con):
    """NBA game id -> ours and the stints, grouped by our game id. {} when unavailable."""
    try:
        import build_onoff as BO
        import export_game_lineups as X
        import compute_rapm as RP
        path = BO.stints_file(s3, bucket, season)
        if not path:
            return {}
        gmap = {str(k): str(v) for k, v in X.maps()[0].items()}
        pmap = {str(k): v for k, v in RP.nba_to_ours().items()}
    except Exception as e:
        print("    (no lineup stints: %s — minutes, +/- and closers left out)" % str(e).split("\n")[0][:80])
        return {}
    rows = con.execute("""
        SELECT game_id, period, start_s - MIN(start_s) OVER (PARTITION BY game_id, period) AS a,
               end_s - MIN(start_s) OVER (PARTITION BY game_id, period) AS b, home_ids, away_ids
        FROM read_parquet(?) ORDER BY game_id, period, a""", [path]).fetchall()
    out = {}
    for g, p, a, b, hi, ai in rows:
        ours = gmap.get(str(g))
        if not ours:
            continue
        ids = lambda s: [pmap.get(x.strip()) for x in (s or "").split(",") if x.strip()]
        out.setdefault(ours, []).append((p, a, b, ids(hi), ids(ai)))
    return out


def build(con, season, s3=None, bucket=None, only_date=None):
    pc, seq = need_pbp(con)
    sides = game_sides(con, season)
    if not sides:
        return None
    boxrows, _ = box(con, season)
    team_of, played, gdate = {}, {}, {}
    for g, pid, t, secs, pl, dnp, d in boxrows:
        team_of[(g, pid)] = canon(t)
        gdate[g] = d
        played.setdefault(g, []).append((pid, canon(t), (secs or 0) / 60.0, bool(pl), dnp))
    nm = names(con)
    stints = stints_for(s3, bucket, season, con)

    # every game's events
    games = {}
    for ev in season_events(con, season, seq):
        games.setdefault(ev[0], []).append(ev)

    # running records and regulars (entering each date), from the box and final scores
    finals = {}
    for g, evs in games.items():
        s = sides.get(g)
        if not s:
            continue
        hs = as_ = 0
        for ev in evs:
            k, pts, _, _ = classify(ev)
            if not pts:
                continue
            t = team_of.get((g, ev[3]))
            if t == s["home"]:
                hs += pts
            elif t == s["away"]:
                as_ += pts
        finals[g] = (hs, as_)

    order = sorted(sides, key=lambda g: (str(sides[g]["date"]), g))
    from datetime import date as _d
    day = lambda d: d if isinstance(d, _d) else _d.fromisoformat(str(d)[:10])
    last_seen, last_team = {}, {}
    rec, mins = {}, {}          # team -> [w, l]; (pid, team) -> [games, minutes]
    entering, missing = {}, {}
    for g in order:
        s = sides[g]
        entering[g] = {t: tuple(rec.get(t, (0, 0))) for t in (s["home"], s["away"])}
        miss = {s["home"]: [], s["away"]: []}
        here = {pid for pid, t, m, pl, d in played.get(g, []) if pl}
        for (pid, t), (n, m) in mins.items():
            if t in miss and n >= REGULAR_G and m / n >= REGULAR_MIN and pid not in here:
                # still on the team: listed in this box, or played for it in its last 10 days
                listed = any(p == pid for p, *_ in played.get(g, []))
                recent = last_team.get(pid) == t and (day(s["date"]) - day(last_seen[(pid, t)])).days <= 10
                if listed or recent:
                    miss[t].append(pid)
        missing[g] = miss
        if s["type"] == "regular" and g in finals:
            h, a = finals[g]
            if h != a:
                w, l = (s["home"], s["away"]) if h > a else (s["away"], s["home"])
                rec.setdefault(w, [0, 0])[0] += 1
                rec.setdefault(l, [0, 0])[1] += 1
        for pid, t, m, pl, d in played.get(g, []):
            if pl:
                x = mins.setdefault((pid, t), [0, 0.0])
                x[0] += 1
                x[1] += m
                last_seen[(pid, t)] = s["date"]
                last_team[pid] = t

    out = []
    for g in order:
        s = sides[g]
        if only_date and str(s["date"]) != only_date:
            continue
        r = one_game(g, s, games.get(g, []), team_of, stints.get(g, []), nm)
        if not r:
            continue
        r.update(season=season, game_date=str(s["date"]), season_type=s["type"])
        eh, ea = entering[g][s["home"]], entering[g][s["away"]]
        r.update(home_rec="%d-%d" % eh, away_rec="%d-%d" % ea)
        mh, ma = missing[g][s["home"]], missing[g][s["away"]]
        r.update(home_missing=json.dumps([[p, nm.get(p, p)] for p in mh]),
                 away_missing=json.dumps([[p, nm.get(p, p)] for p in ma]))
        n_out = len(mh) + len(ma)
        health = HEALTH.get(n_out, HEALTH_MORE)
        pct = lambda w_l: (w_l[0] / sum(w_l)) if sum(w_l) >= GOOD_G else 0.5
        good = lambda w_l: sum(w_l) >= GOOD_G and w_l[0] >= w_l[1]
        r.update(home_opp_q=pct(ea), away_opp_q=pct(eh), home_opp_good=good(ea), away_opp_good=good(eh),
                 n_missing=n_out, health=health,
                 home_weight=pct(ea) * health, away_weight=pct(eh) * health)
        out.append(r)
    return out


def one_game(g, s, evs, team_of, sts, nm):
    home, away = s["home"], s["away"]
    side = lambda pid: {home: "home", away: "away"}.get(team_of.get((g, pid)))
    # score entering each window; events inside every window
    hs = as_ = 0
    windows = {}          # period -> margin entering its last five minutes
    inwin = {}
    last_p = max([e[1] for e in evs] or [0])
    if last_p < 4:
        return None
    for ev in evs:
        p, sl = ev[1], ev[2]
        if p >= 4 and p not in windows and sl <= WINDOW:
            windows[p] = hs - as_
        k, pts, made, val = classify(ev)
        if p >= 4 and sl <= WINDOW:
            inwin.setdefault(p, []).append((ev, k, pts, made, val, hs - as_))
        if pts:
            sd = side(ev[3])
            if sd == "home":
                hs += pts
            elif sd == "away":
                as_ += pts
    for p in range(4, last_p + 1):          # a window with no events: the score as it stood
        if p not in windows:
            h_ = a_ = 0
            for ev in evs:
                if ev[1] < p or (ev[1] == p and ev[2] > WINDOW):
                    k, pts, _, _ = classify(ev)
                    sd = side(ev[3]) if pts else None
                    h_ += pts if sd == "home" else 0
                    a_ += pts if sd == "away" else 0
            windows[p] = h_ - a_
    final = (hs, as_)
    if final[0] == final[1]:
        return None

    # walk each window: clutch intervals, the margin line, clutch events
    intervals, line, plays = [], [], []
    clutch_sec = changes = ties = 0
    start = None
    c_pts = {"home": 0, "away": 0}
    pl = {}
    lead = None
    for p in range(4, last_p + 1):
        evs_p = inwin.get(p, [])
        m = windows[p] if windows[p] is not None else (evs_p[0][5] if evs_p else None)
        if m is None:
            continue
        t = float(WINDOW)
        L = plen(p)
        line.append([p, WINDOW, m])
        if lead is None or m != 0:
            lead = (m > 0) - (m < 0) or lead
        for ev, k, pts, made, val, m_before in evs_p:
            sl = float(ev[2])
            if abs(m) <= MARGIN and t > sl:
                intervals.append((p, L - t, L - sl))
                clutch_sec += t - sl
                if start is None:
                    start = (p, t)
            t = min(t, sl)
            clutch_now = abs(m_before) <= MARGIN
            if clutch_now and start is None:
                start = (p, sl)
            sd = side(ev[3])
            if pts and sd:
                m = m + pts if sd == "home" else m - pts
                line.append([p, sl, m])
                nl = (m > 0) - (m < 0)
                if clutch_now:
                    if nl == 0:
                        ties += 1
                    elif lead and nl != lead:
                        changes += 1
                if nl:
                    lead = nl
            if not clutch_now or not ev[3]:
                continue
            x = pl.setdefault(ev[3], dict(player_id=ev[3], name=nm.get(ev[3], ev[3]), side=sd, pts=0, fgm=0, fga=0,
                                          fg3m=0, fg3a=0, ftm=0, fta=0, tov=0, pm=0, sec=0.0))
            if k == "fg":
                x["fga"] += 1
                x["fgm"] += made
                if val == 3:
                    x["fg3a"] += 1
                    x["fg3m"] += made
            elif k == "ft":
                x["fta"] += 1
                x["ftm"] += made
            elif k == "tov":
                x["tov"] += 1
            x["pts"] += pts
            if sd:
                c_pts[sd] += pts
            key = (k == "fg") or (k == "tov") or (k == "ft" and p >= 4 and sl <= 60)
            if key:
                tag = None
                if pts and sd:
                    after = m
                    before = m_before
                    if (before <= 0 < after) or (before >= 0 > after):
                        tag = "go-ahead"
                    elif after == 0:
                        tag = "tying"
                if k == "fg" and not made and sl <= 60 and sd:
                    behind = -m_before if sd == "home" else m_before    # points his team trails by
                    if behind == val:
                        tag = "tying miss"
                    elif 0 <= behind < val:
                        tag = "go-ahead miss"
                plays.append(dict(p=p, clock=clock(sl), side=sd, player_id=ev[3], name=nm.get(ev[3], ev[3]),
                                  text=ev[4], pts=pts, made=bool(made), kind=k, score="", margin=m, tag=tag))
        if abs(m) <= MARGIN and t > 0:
            intervals.append((p, L - t, L))
            clutch_sec += t
            if start is None:
                start = (p, t)
        line.append([p, 0, m])
    if not start:
        return None

    # scores on each play: entering-window score + running
    # (rebuilt from the margin line is ambiguous, so recount)
    hsc = asc = 0
    marks = []
    for ev in evs:
        k, pts, made, val = classify(ev)
        if pts:
            sd = side(ev[3])
            if sd == "home":
                hsc += pts
            elif sd == "away":
                asc += pts
        marks.append((ev[1], ev[2], ev[3], ev[4], hsc, asc))
    idx = {}
    for p_, sl_, pid_, d_, h_, a_ in marks:
        idx[(p_, clock(sl_), pid_, d_)] = "%d-%d" % (a_, h_)
    for x in plays:
        x["score"] = idx.get((x["p"], x["clock"], x["player_id"], x["text"]), "")

    # minutes, +/- and closers from the stints
    closers = {"home": [], "away": []}
    if sts:
        side_of = {}
        for p, a, b, hi, ai in sts:
            for pid in hi:
                if pid:
                    side_of.setdefault(pid, team_of.get((g, pid)))
        hmaj = [team_of.get((g, pid)) for _, _, _, hi, _ in sts[:3] for pid in hi if pid]
        flip = hmaj and max(set(hmaj), key=hmaj.count) == away
        for p, a, b, hi, ai in sts:
            hside, aside = (ai, hi) if flip else (hi, ai)
            for (ip, ia, ib) in intervals:
                if ip != p:
                    continue
                ov = max(0.0, min(b, ib) - max(a, ia))
                if ov <= 0:
                    continue
                for pid, sd in [(x, "home") for x in hside] + [(x, "away") for x in aside]:
                    if not pid:
                        continue
                    y = pl.setdefault(pid, dict(player_id=pid, name=nm.get(pid, pid), side=sd, pts=0, fgm=0, fga=0,
                                                fg3m=0, fg3a=0, ftm=0, fta=0, tov=0, pm=0, sec=0.0))
                    y["sec"] += ov
        # +/-: every clutch scoring play, credited to the five on the floor
        for ev in [e for p in inwin for e in inwin[p]]:
            e, k, pts, made, val, m_before = ev
            if not pts or abs(m_before) > MARGIN:
                continue
            sd = side(e[3])
            if not sd:
                continue
            el = plen(e[1]) - float(e[2])
            on = None
            for p, a, b, hi, ai in sts:
                if p == e[1] and a <= el <= b:
                    on = (ai, hi) if flip else (hi, ai)
                    if a < el < b:
                        break
            if not on:
                continue
            for pid in on[0]:
                if pid in pl:
                    pl[pid]["pm"] += pts if sd == "home" else -pts
            for pid in on[1]:
                if pid in pl:
                    pl[pid]["pm"] += pts if sd == "away" else -pts
        lastp = [x for x in sts if x[0] == last_p]
        if lastp:
            _, _, _, hi, ai = lastp[-1]
            hside, aside = (ai, hi) if flip else (hi, ai)
            closers = {"home": [[p, nm.get(p, p)] for p in hside if p],
                       "away": [[p, nm.get(p, p)] for p in aside if p]}

    players = sorted(pl.values(), key=lambda x: (-x["sec"], -x["pts"]))
    for x in players:
        x["min"] = round(x.pop("sec") / 60.0, 1)
    players = [x for x in players if x["min"] > 0 or x["pts"] or x["fga"] or x["fta"] or x["tov"]]
    winner = "home" if final[0] > final[1] else "away"
    r = dict(game_id=g, home=home, away=away, home_score=final[0], away_score=final[1],
             periods=last_p, winner=winner,
             clutch_start="%s %s" % (clock(start[1]), per_label(start[0])),
             clutch_sec=round(clutch_sec), lead_changes=changes, ties=ties,
             c_home_pts=c_pts["home"], c_away_pts=c_pts["away"],
             players=json.dumps(players), plays=json.dumps(plays), closers=json.dumps(closers),
             margin_line=json.dumps(line))
    r["recap"] = recap(r, players, plays)
    return r


def recap(r, players, plays):
    W = r["home"] if r["winner"] == "home" else r["away"]
    Lz = r["away"] if r["winner"] == "home" else r["home"]
    ws, ls = (r["home_score"], r["away_score"]) if r["winner"] == "home" else (r["away_score"], r["home_score"])
    ot = "" if r["periods"] <= 4 else (" in OT" if r["periods"] == 5 else " in %dOT" % (r["periods"] - 4))
    bits = ["%s %d, %s %d%s." % (W, ws, Lz, ls, ot)]
    ga = [x for x in plays if x["tag"] == "go-ahead" and x["side"] == r["winner"]]
    if ga:
        x = ga[-1]
        kind = "three" if "3pt" in (x["text"] or "").lower() else ("free throw" if x["kind"] == "ft" else "basket")
        early = x["p"] < r["periods"] or int(x["clock"].split(":")[0]) >= 1
        bits.append("%s's go-ahead %s with %s left%s%s." % (short_name(x["name"]), kind, x["clock"],
                                                         "" if x["p"] == r["periods"] else " in " + per_label(x["p"]),
                                                         ", and %s never trailed again" % W if early else ""))
    wside = r["winner"]
    wp_, lp_ = (r["c_home_pts"], r["c_away_pts"]) if wside == "home" else (r["c_away_pts"], r["c_home_pts"])
    if not ga and r["clutch_sec"] < 120:
        bits.append("%s got within five for only %s of the final five minutes." % (Lz, clock(r["clutch_sec"])))
    elif not ga:
        bits.append("%s led all of clutch time, outscoring %s %d-%d over it." % (W, Lz, wp_, lp_))
    top = sorted([p for p in players if p["side"] == wside], key=lambda p: -p["pts"])
    wp = r["c_home_pts"] if wside == "home" else r["c_away_pts"]
    if top and top[0]["pts"] >= 3:
        bits.append("%s scored %d of %s's %d clutch points." % (short_name(top[0]["name"]), top[0]["pts"], W, wp))
    miss = [x for x in plays if x["tag"] in ("go-ahead miss", "tying miss") and x["side"] != wside]
    if miss:
        x = miss[-1]
        what = "go-ahead" if x["tag"] == "go-ahead miss" else "tying"
        shot = "three" if "3pt" in (x["text"] or "").lower() else "shot"
        bits.append("%s missed a %s %s with %s left." % (short_name(x["name"]), what, shot, x["clock"]))
    return " ".join(bits)


def short_name(n):
    return n or "?"


# ---------------------------------------------------------------- the study table

def team_table(rows):
    t = {}
    for r in rows:
        if r["season_type"] != "regular":
            continue
        for sd, other in (("home", "away"), ("away", "home")):
            ab = r[sd]
            x = t.setdefault(ab, dict(team_abbr=ab, g=0, w=0, l=0, pf=0, pa=0, c_min=0.0,
                                      good_w=0, good_l=0, full_w=0, full_l=0, wsum=0.0, wwin=0.0))
            won = r["winner"] == sd
            x["g"] += 1
            x["w" if won else "l"] += 1
            x["pf"] += r["c_%s_pts" % sd]
            x["pa"] += r["c_%s_pts" % other]
            x["c_min"] += r["clutch_sec"] / 60.0
            if r["%s_opp_good" % sd]:
                x["good_w" if won else "good_l"] += 1
            if r["health"] == 1.0:
                x["full_w" if won else "full_l"] += 1
            w = r["%s_weight" % sd]
            x["wsum"] += w
            x["wwin"] += w * won
    out = []
    for x in t.values():
        x["season"] = rows[0]["season"]
        x["c_min"] = round(x["c_min"], 1)
        x["pm"] = x["pf"] - x["pa"]
        x["wpct"] = x["w"] / x["g"] if x["g"] else None
        x["wtd_wpct"] = x.pop("wwin") / x["wsum"] if x["wsum"] else None
        x["wtd_g"] = round(x.pop("wsum"), 2)
        out.append(x)
    return out


def write(con, rows, path):
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
        for r in rows:
            f.write(json.dumps(r, default=str) + "\n")
        tmp = f.name
    try:
        con.execute("COPY (SELECT * FROM read_json_auto('%s', format='newline_delimited')) "
                    "TO '%s' (FORMAT PARQUET, COMPRESSION ZSTD)" % (tmp, path))
    finally:
        os.remove(tmp)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="build", choices=["build"])
    ap.add_argument("--seasons")
    ap.add_argument("--date")
    ap.add_argument("--no-upload", action="store_true")
    a = ap.parse_args()
    env = PA.load_env()
    s3, bucket = PA.s3c(env), env["R2_BUCKET_NAME"]
    con = PA.connect()
    held = [s for (s,) in con.execute("SELECT DISTINCT season FROM all_games ORDER BY 1").fetchall()]
    seasons = a.seasons.split(",") if a.seasons else held[-1:]
    with tempfile.TemporaryDirectory() as tmp:
        for s in seasons:
            if s not in held:
                print("  %s: no games" % s)
                continue
            rows = build(con, s, s3, bucket, a.date)
            if not rows:
                print("  %s: no clutch games" % s)
                continue
            nights = len({r["game_date"] for r in rows})
            print("  %s: %d clutch games over %d nights; latest %s (%d)" % (
                s, len(rows), nights, max(r["game_date"] for r in rows),
                sum(1 for r in rows if r["game_date"] == max(x["game_date"] for x in rows))))
            if a.date:
                for r in rows:
                    print("    " + r["recap"])
            if a.no_upload or a.date:
                continue
            gp, tp = os.path.join(tmp, "g_%s.parquet" % s), os.path.join(tmp, "t_%s.parquet" % s)
            write(con, rows, gp)
            write(con, team_table(rows), tp)
            s3.upload_file(gp, bucket, "v2/final5/%s_games.parquet" % s)
            s3.upload_file(tp, bucket, "v2/final5/%s_teams.parquet" % s)


if __name__ == "__main__":
    main()
