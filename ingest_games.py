#!/usr/bin/env python3
"""
ingest_games.py — game-grain box score ingestion from Basketball Reference.

Four phases. Each is resumable and safe to interrupt with Ctrl-C.

    python3 ingest_games.py schedule --seasons 2026:1980
    python3 ingest_games.py fetch                 # runs until done or --limit
    python3 ingest_games.py parse
    python3 ingest_games.py status

Design notes:
  - Box score rows carry data-append-csv="jokicni01", so every player links by
    BBRef ID. We NEVER match on name here. Same-named contemporaries are a
    non-issue.
  - Raw HTML is gzipped to disk and never re-fetched. A parser bug costs
    minutes, not another 76 hours of scraping.
  - Reverse chronological by default: current season first, so the live
    pipeline is proven before the backfill runs.
  - Unknown BBRef IDs go to staging_players. Nothing auto-creates a player.

Requires: requests, beautifulsoup4
"""

import argparse
import gzip
import os
import random
import re
import sys
import time
from datetime import datetime

BASE = "https://www.basketball-reference.com"
HOME = os.path.expanduser("~/boxandone")
BOX_DIR = os.path.join(HOME, "raw", "boxscores")
SCHED_DIR = os.path.join(HOME, "raw", "schedules")
DB_PATH = os.path.join(HOME, "data", "boxandone.duckdb")

REQUEST_DELAY = 5.0
JITTER = 1.5
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

MONTHS = ["october", "november", "december", "january", "february",
          "march", "april", "may", "june", "july", "august", "september"]
# the bubble season had two Octobers; "october" is 2019's page
EXTRA_MONTHS = {2020: ["october-2020"]}


def db():
    import duckdb
    con = duckdb.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS ingest_log (
            game_id     VARCHAR PRIMARY KEY,
            league      VARCHAR,
            season      VARCHAR,
            game_date   DATE,
            source_slug VARCHAR,
            season_type VARCHAR DEFAULT 'regular',
            fetched     BOOLEAN DEFAULT FALSE,
            parsed      BOOLEAN DEFAULT FALSE,
            fetch_error VARCHAR,
            parse_error VARCHAR,
            box_rows    INTEGER,
            updated_at  TIMESTAMP DEFAULT now()
        )
    """)
    return con


def season_label(end_year: int) -> str:
    return f"{end_year-1}-{str(end_year)[2:]}"


def polite_sleep():
    time.sleep(REQUEST_DELAY + random.uniform(0, JITTER))


LAST_STATUS = None      # what the last request got back, for the fetch log


def get(session, url, tries=4):
    global LAST_STATUS
    for attempt in range(tries):
        try:
            r = session.get(url, timeout=60)
        except Exception as e:
            LAST_STATUS = "network error"
            print(f"    network error: {e}")
            time.sleep(10 * (attempt + 1))
            continue
        LAST_STATUS = f"HTTP {r.status_code}"
        if r.status_code == 200:
            r.encoding = "utf-8"
            return r.text
        if r.status_code == 404:
            return None
        if r.status_code == 429:
            wait = 60 * (attempt + 1)
            print(f"    429 rate limited — sleeping {wait}s")
            time.sleep(wait)
            continue
        print(f"    HTTP {r.status_code}")
        time.sleep(15)
    return None


# ---------------------------------------------------------------------------
# PHASE 1 — schedule
# ---------------------------------------------------------------------------

def phase_schedule(seasons):
    import requests
    from bs4 import BeautifulSoup

    os.makedirs(SCHED_DIR, exist_ok=True)
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    con = db()

    for end_year in seasons:
        label = season_label(end_year)
        found = 0

        for month in MONTHS + EXTRA_MONTHS.get(end_year, []):
            slug = f"NBA_{end_year}_games-{month}.html"
            cache = os.path.join(SCHED_DIR, slug + ".gz")

            if os.path.exists(cache):
                with gzip.open(cache, "rt", encoding="utf-8") as f:
                    html = f.read()
            else:
                # a one-off query string: the page sits behind a cache that
                # otherwise hands back a copy from hours earlier
                html = get(session, f"{BASE}/leagues/{slug}?_={int(time.time())}")
                polite_sleep()
                if html is None:
                    continue
                with gzip.open(cache, "wt", encoding="utf-8") as f:
                    f.write(html)

            soup = BeautifulSoup(html, "html.parser")
            table = soup.find("table", id="schedule")
            if not table:
                continue

            for row in (table.find("tbody") or table).find_all("tr"):
                if row.get("class") and "thead" in row.get("class"):
                    continue
                cell = row.find(attrs={"data-stat": "box_score_text"})
                if not cell:
                    continue
                link = cell.find("a")
                if not link or not link.get("href"):
                    continue          # game not yet played
                m = re.search(r"/boxscores/(\d{9}[A-Z]{3})\.html", link["href"])
                if not m:
                    continue
                slug_id = m.group(1)
                gdate = datetime.strptime(slug_id[:8], "%Y%m%d").date()

                con.execute("""
                    INSERT INTO ingest_log (game_id, league, season, game_date, source_slug)
                    VALUES (?, 'NBA', ?, ?, ?)
                    ON CONFLICT (game_id) DO NOTHING
                """, [f"NBA_{slug_id}", label, gdate, slug_id])
                found += 1

        total = con.execute(
            "SELECT COUNT(*) FROM ingest_log WHERE season=?", [label]).fetchone()[0]
        print(f"  {label}: {found} game links seen, {total} in queue")

    grand = con.execute("SELECT COUNT(*) FROM ingest_log").fetchone()[0]
    print(f"\nqueue total: {grand:,} games")
    con.close()


# NBA.com writes BKN, PHX, CHA; Basketball Reference's addresses use these
BBREF_ABBR = {"BKN": "BRK", "PHX": "PHO", "CHA": "CHO"}
FROM_SCHEDULE_DAYS = 14



# ---------------------------------------------------------------------------
# NBA's own box score, for when Basketball Reference will not serve a game
# ---------------------------------------------------------------------------

CDN_BOX_DIR = os.path.join(os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone")),
                           "raw", "boxscores_cdn")
TRICODE = {v: k for k, v in BBREF_ABBR.items()}       # BRK -> BKN, and so on


def cdn_path(slug):
    return os.path.join(CDN_BOX_DIR, slug[:4], f"{slug}.json.gz")


def nba_ids_by_slug(con):
    """Our Basketball Reference address for every scheduled game -> its NBA id."""
    try:
        rows = con.execute("""SELECT game_date, home_abbr, nba_game_id FROM scheduled_games
                              WHERE nba_game_id IS NOT NULL""").fetchall()
    except Exception:
        return {}
    return {f"{d:%Y%m%d}0{BBREF_ABBR.get(h, h)}": str(g) for d, h, g in rows if d and h}


def fetch_cdn_box(nba_id):
    """NBA's final box score as JSON text, or None (not final, not published)."""
    if not nba_id:
        return None
    try:
        import cdn_feed as C
        box = C.load(nba_id, "box")
    except Exception as e:
        print(f"    NBA box score {nba_id}: {str(e)[:80]}")
        return None
    g = (box or {}).get("game") or {}
    if str(g.get("gameStatus")) != "3":
        return None
    import json
    return json.dumps(box)


def _clock_secs(txt):
    m = re.match(r"PT(\d+)M([\d.]+)S", txt or "")
    return int(round(int(m.group(1)) * 60 + float(m.group(2)))) if m else None


def parse_cdn_box(box, slug):
    """NBA's box score -> (game_dict, player_rows) in parse_box_html's shape,
    with nba_id in place of bbref_id."""
    g = box["game"]
    gdate = datetime.strptime(slug[:8], "%Y%m%d").date()
    sides = {}
    for key in ("homeTeam", "awayTeam"):
        t = g.get(key) or {}
        sides[key] = BBREF_ABBR.get(t.get("teamTricode"), t.get("teamTricode"))
    home_abbr, away_abbr = sides["homeTeam"], sides["awayTeam"]
    players = []
    for key in ("homeTeam", "awayTeam"):
        t = g.get(key) or {}
        abbr = sides[key]
        opp = away_abbr if key == "homeTeam" else home_abbr
        for p in t.get("players") or []:
            if str(p.get("status", "")).upper() == "INACTIVE":
                continue
            base = {"bbref_id": None, "nba_id": str(p.get("personId")), "name": p.get("name"),
                    "team_abbr": abbr, "opp_abbr": opp, "is_home": key == "homeTeam"}
            if str(p.get("played")) != "1":
                players.append({**base, "started": False, "played": False,
                                "dnp_reason": p.get("notPlayingDescription") or "Did Not Play",
                                "seconds_played": None})
                continue
            s = p.get("statistics") or {}
            pm = s.get("plusMinusPoints")
            players.append({**base, "started": str(p.get("starter")) == "1", "played": True,
                            "dnp_reason": None, "seconds_played": _clock_secs(s.get("minutes")),
                            "fgm": s.get("fieldGoalsMade"), "fga": s.get("fieldGoalsAttempted"),
                            "fg3m": s.get("threePointersMade"), "fg3a": s.get("threePointersAttempted"),
                            "ftm": s.get("freeThrowsMade"), "fta": s.get("freeThrowsAttempted"),
                            "orb": s.get("reboundsOffensive"), "drb": s.get("reboundsDefensive"),
                            "trb": s.get("reboundsTotal"), "ast": s.get("assists"),
                            "stl": s.get("steals"), "blk": s.get("blocks"),
                            "tov": s.get("turnovers"), "pf": s.get("foulsPersonal"),
                            "pts": s.get("points"),
                            "plus_minus": int(round(pm)) if pm is not None else None})
    game = {
        "game_id": f"NBA_{slug}", "league": "NBA", "game_date": gdate,
        "home_abbr": home_abbr, "away_abbr": away_abbr,
        "home_score": (g.get("homeTeam") or {}).get("score"),
        "away_score": (g.get("awayTeam") or {}).get("score"),
        "source_game_id": slug,
        "source_url": f"https://www.nba.com/game/{g.get('gameId')}/box-score",
    }
    return game, players

def phase_from_schedule():
    """Queue every played game on NBA's schedule that is not yet held, by its
    Basketball Reference address (date + home team). Independent of the
    schedule page, so a stale copy of that page cannot hide a game."""
    from datetime import date, timedelta
    from zoneinfo import ZoneInfo
    # the runner keeps UTC: by its clock tonight's games are "yesterday's"
    # from 7 or 8pm Eastern, before any of them has finished
    today_et = datetime.now(ZoneInfo("America/New_York")).date()
    con = db()
    try:
        rows = con.execute("""
            SELECT s.game_date, s.home_abbr, s.season, s.season_type
            FROM scheduled_games s
            WHERE s.season_type IN ('regular', 'playin', 'playoff')
              AND s.game_date < ?
              AND s.game_date >= ?
        """, [today_et, today_et - timedelta(days=FROM_SCHEDULE_DAYS)]).fetchall()
    except Exception as e:
        print(f"  no schedule in the database yet ({str(e)[:60]}) — skipped")
        con.close()
        return
    added = 0
    for gdate, home, season, stype in rows:
        abbr = BBREF_ABBR.get(home, home)
        slug = f"{gdate.strftime('%Y%m%d')}0{abbr}"
        gid = f"NBA_{slug}"
        n = con.execute("SELECT COUNT(*) FROM ingest_log WHERE game_id=?", [gid]).fetchone()[0]
        if n:
            continue
        con.execute("""INSERT INTO ingest_log (game_id, league, season, game_date, source_slug, season_type)
                       VALUES (?, 'NBA', ?, ?, ?, ?)""", [gid, season, gdate, slug, stype])
        added += 1
    # a guessed address that never appeared (a neutral-site game listed under
    # the other team) stops being asked for after two weeks
    dropped = con.execute("""
        DELETE FROM ingest_log
        WHERE NOT fetched AND game_date < current_date - ?
          AND season IN (SELECT DISTINCT season FROM scheduled_games)
          AND game_id NOT IN (SELECT game_id FROM games)
        RETURNING game_id""", [FROM_SCHEDULE_DAYS]).fetchall()
    con.commit()
    con.close()
    print(f"  {len(rows)} played games on NBA's schedule in the last {FROM_SCHEDULE_DAYS} days; "
          f"{added} not yet queued, now queued"
          + (f"; {len(dropped)} long-missing addresses dropped" if dropped else ""))


# ---------------------------------------------------------------------------
# PHASE 2 — fetch box scores
# ---------------------------------------------------------------------------

def box_path(slug):
    return os.path.join(BOX_DIR, slug[:4], f"{slug}.html.gz")


def phase_fetch(limit=None):
    import requests

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    # Read the work list, then RELEASE the lock for the duration of the fetch.
    con = db()
    rows = con.execute("""
        SELECT game_id, source_slug FROM ingest_log
        WHERE NOT fetched ORDER BY game_date DESC
    """).fetchall()
    nba_ids = nba_ids_by_slug(con)
    con.close()
    from_cdn = 0

    if limit:
        rows = rows[:limit]
    if not rows:
        print("  nothing pending")
        return

    eta = len(rows) * (REQUEST_DELAY + JITTER / 2) / 3600
    print(f"  {len(rows):,} games pending  (~{eta:.1f} hours)")
    print("  database is NOT locked during fetch — other tools can run")
    print("  Ctrl-C is safe — progress flushes before exit\n")

    def flush(ok_ids, err_ids, final=False):
        """Write progress. Retries on lock contention rather than crashing.

        Another process (usually a concurrent parse) can hold the write lock.
        Losing a flush is harmless — the HTML is on disk and gets marked
        fetched on the next run — but crashing the fetch is not.
        """
        if not ok_ids and not err_ids:
            return
        delays = [2, 5, 15, 30, 60, 90]
        for attempt, wait in enumerate(delays, 1):
            try:
                c = db()
                for gid in ok_ids:
                    c.execute("UPDATE ingest_log SET fetched=TRUE, fetch_error=NULL, "
                              "updated_at=now() WHERE game_id=?", [gid])
                for gid, msg in err_ids:
                    c.execute("UPDATE ingest_log SET fetch_error=?, updated_at=now() "
                              "WHERE game_id=?", [msg, gid])
                c.commit()
                c.close()
                ok_ids.clear()
                err_ids.clear()
                return
            except Exception as e:
                if attempt == 1:
                    print(f"  db busy ({str(e)[:60]}) — retrying")
                if attempt < len(delays):
                    time.sleep(wait)
                else:
                    print(f"  could not write progress after {len(delays)} tries; "
                          f"{len(ok_ids)} game(s) held for next flush")
                    if final:
                        print("  (harmless — files are on disk and will be "
                              "marked fetched on the next run)")
                    return

    pending_ok, pending_err = [], []
    done = fail = 0

    try:
        for i, (game_id, slug) in enumerate(rows, 1):
            path = box_path(slug)
            if os.path.exists(path) or os.path.exists(cdn_path(slug)):
                pending_ok.append(game_id)
            else:
                html = get(session, f"{BASE}/boxscores/{slug}.html")
                polite_sleep()
                cdn = None
                if html is None:
                    # Basketball Reference would not serve it: NBA's own box score
                    cdn = fetch_cdn_box(nba_ids.get(slug))
                    if cdn:
                        p2 = cdn_path(slug)
                        os.makedirs(os.path.dirname(p2), exist_ok=True)
                        with gzip.open(p2, "wt", encoding="utf-8") as f:
                            f.write(cdn)
                        pending_ok.append(game_id)
                        done += 1
                        from_cdn += 1
                if html is None and not cdn:
                    why = LAST_STATUS or "no response"
                    if not nba_ids.get(slug):
                        why += ", not on NBA's schedule"
                    pending_err.append((game_id, why))
                    _FAILED_IDS.append(game_id)
                    fail += 1
                    if fail <= 5:
                        print(f"    {slug}: {why}")
                elif html is not None:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with gzip.open(path, "wt", encoding="utf-8") as f:
                        f.write(html)
                    pending_ok.append(game_id)
                    done += 1

            if i % 25 == 0:
                flush(pending_ok, pending_err)
                remain = (len(rows) - i) * (REQUEST_DELAY + JITTER / 2) / 3600
                print(f"  {i:,}/{len(rows):,}  ok={done} fail={fail}  ~{remain:.1f}h left")
    except KeyboardInterrupt:
        print("\n  interrupted — flushing progress")
    finally:
        flush(pending_ok, pending_err, final=True)

    print(f"\n  fetched {done:,}, failed {fail}"
          + (f" ({from_cdn} from NBA's box score — Basketball Reference would not serve them)"
             if from_cdn else ""))
    if rows and done == 0 and fail == len(rows):
        from datetime import datetime as _dt, timedelta as _td

        def _overdue(gid):
            try:
                return _dt.strptime(str(gid)[:8], "%Y%m%d") < _dt.utcnow() - _td(hours=36)
            except ValueError:
                return True
        late = [g for g in _FAILED_IDS if _overdue(g)]
        if late:
            print("  every pending game failed to download, %d of them over a day and a half old "
                  "— the run is marked failed" % len(late))
            sys.exit(2)
        print("  every pending game failed, but all are from the last day and a half — box scores "
              "not posted yet; the next run tries again")

# ---------------------------------------------------------------------------
# PHASE 3 — parse
# ---------------------------------------------------------------------------

_FAILED_IDS = []      # games this run couldn't fetch (patch_games_notposted.py)


def mp_to_seconds(txt):
    if not txt:
        return None
    m = re.match(r"^(\d+):(\d{2})$", txt.strip())
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    return None


def _i(row, stat):
    el = row.find(attrs={"data-stat": stat})
    if not el:
        return None
    t = el.get_text(strip=True)
    if t in ("", "-"):
        return None
    try:
        return int(float(t))
    except ValueError:
        return None


def parse_box_html(html, slug):
    """Return (game_dict, list_of_player_rows)."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")

    home_abbr = slug[9:12]
    gdate = datetime.strptime(slug[:8], "%Y%m%d").date()

    team_tables = {}
    for t in soup.find_all("table"):
        tid = t.get("id") or ""
        m = re.match(r"^box-([A-Z]{3})-game-basic$", tid)
        if m:
            team_tables[m.group(1)] = t

    if not team_tables:
        return None, []

    abbrs = list(team_tables.keys())
    away_abbr = next((a for a in abbrs if a != home_abbr), None)

    players, team_pts = [], {}

    for abbr, table in team_tables.items():
        opp = next((a for a in abbrs if a != abbr), None)
        body = table.find("tbody") or table
        starter_count = 0
        seen_separator = False

        for row in body.find_all("tr"):
            cls = row.get("class") or []
            if "thead" in cls:
                seen_separator = True
                continue

            th = row.find("th", attrs={"data-stat": "player"})
            if not th:
                continue
            bbref_id = th.get("data-append-csv")
            if not bbref_id:
                continue
            name = th.get_text(strip=True)

            reason = row.find(attrs={"data-stat": "reason"})
            if reason is not None:
                players.append({
                    "bbref_id": bbref_id, "name": name, "team_abbr": abbr,
                    "opp_abbr": opp, "is_home": abbr == home_abbr,
                    "started": False, "played": False,
                    "dnp_reason": reason.get_text(strip=True) or "DNP",
                    "seconds_played": None,
                })
                continue

            if not seen_separator and starter_count < 5:
                started = True
                starter_count += 1
            else:
                started = False

            pts = _i(row, "pts")
            team_pts[abbr] = team_pts.get(abbr, 0) + (pts or 0)

            players.append({
                "bbref_id": bbref_id, "name": name, "team_abbr": abbr,
                "opp_abbr": opp, "is_home": abbr == home_abbr,
                "started": started, "played": True, "dnp_reason": None,
                "seconds_played": mp_to_seconds(
                    (row.find(attrs={"data-stat": "mp"}) or
                     type("x", (), {"get_text": lambda *a, **k: ""})()).get_text(strip=True)),
                "fgm": _i(row, "fg"),   "fga": _i(row, "fga"),
                "fg3m": _i(row, "fg3"), "fg3a": _i(row, "fg3a"),
                "ftm": _i(row, "ft"),   "fta": _i(row, "fta"),
                "orb": _i(row, "orb"),  "drb": _i(row, "drb"), "trb": _i(row, "trb"),
                "ast": _i(row, "ast"),  "stl": _i(row, "stl"), "blk": _i(row, "blk"),
                "tov": _i(row, "tov"),  "pf": _i(row, "pf"),   "pts": pts,
                "plus_minus": _i(row, "plus_minus"),
            })

    game = {
        "game_id": f"NBA_{slug}",
        "league": "NBA", "game_date": gdate,
        "home_abbr": home_abbr, "away_abbr": away_abbr,
        "home_score": team_pts.get(home_abbr),
        "away_score": team_pts.get(away_abbr),
        "source_game_id": slug,
        "source_url": f"{BASE}/boxscores/{slug}.html",
    }
    return game, players


def phase_parse(limit=None):
    con = db()

    idmap = dict(con.execute(
        "SELECT source_id, player_id FROM player_identifiers WHERE source='bbref'"
    ).fetchall())
    print(f"  registry: {len(idmap):,} bbref IDs")
    nbamap = {str(k): v for k, v in con.execute(
        "SELECT source_id, player_id FROM player_identifiers WHERE source='nba'").fetchall()}

    rows = con.execute("""
        SELECT game_id, source_slug, season,
               COALESCE(season_type,'regular') FROM ingest_log
        WHERE fetched AND NOT parsed ORDER BY game_date DESC
    """).fetchall()
    if limit:
        rows = rows[:limit]
    if not rows:
        print("  nothing to parse")
        return

    games = box_rows = unknown = 0
    unknown_ids = {}

    for game_id, slug, season, stype in rows:
        path = box_path(slug)
        cpath = cdn_path(slug)
        if not os.path.exists(path) and not os.path.exists(cpath):
            con.execute("UPDATE ingest_log SET fetched=FALSE WHERE game_id=?", [game_id])
            continue

        try:
            if os.path.exists(path):
                with gzip.open(path, "rt", encoding="utf-8") as f:
                    g, plist = parse_box_html(f.read(), slug)
                src_name = "bbref"
            else:
                import json
                with gzip.open(cpath, "rt", encoding="utf-8") as f:
                    g, plist = parse_cdn_box(json.load(f), slug)
                src_name = "cdn"
        except Exception as e:
            con.execute("UPDATE ingest_log SET parse_error=? WHERE game_id=?",
                        [str(e)[:200], game_id])
            continue

        if not g:
            con.execute("UPDATE ingest_log SET parse_error='no box tables' "
                        "WHERE game_id=?", [game_id])
            continue

        con.execute("""
            INSERT INTO games (game_id, league, season, game_date, season_type,
                               home_abbr, away_abbr, home_score, away_score,
                               source, source_game_id, source_url, box_complete)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,TRUE)
            ON CONFLICT (game_id) DO NOTHING
        """, [g["game_id"], "NBA", season, g["game_date"], stype, g["home_abbr"],
              g["away_abbr"], g["home_score"], g["away_score"], src_name,
              g["source_game_id"], g["source_url"]])

        for p in plist:
            sid = p.get("bbref_id") or p.get("nba_id")
            ssrc = "bbref" if p.get("bbref_id") else "nba"
            pid = idmap.get(sid) if ssrc == "bbref" else nbamap.get(sid)
            if not pid:
                unknown += 1
                unknown_ids[sid] = p["name"]
                con.execute("""
                    INSERT INTO staging_players
                      (source, source_id, raw_name, raw_name_norm, raw_team,
                       raw_league, match_status)
                    VALUES (?,?,?,LOWER(?),?, 'NBA','pending')
                """, [ssrc, sid, p["name"], p["name"], p["team_abbr"]])
                continue

            con.execute("""
                INSERT INTO player_game_box
                  (player_id, game_id, team_abbr, opp_abbr, is_home, started, played,
                   dnp_reason, seconds_played, fgm, fga, fg3m, fg3a, ftm, fta,
                   orb, drb, trb, ast, stl, blk, tov, pf, pts, plus_minus, source)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (player_id, game_id) DO NOTHING
            """, [pid, g["game_id"], p["team_abbr"], p["opp_abbr"], p["is_home"],
                  p["started"], p["played"], p["dnp_reason"], p["seconds_played"],
                  p.get("fgm"), p.get("fga"), p.get("fg3m"), p.get("fg3a"),
                  p.get("ftm"), p.get("fta"), p.get("orb"), p.get("drb"),
                  p.get("trb"), p.get("ast"), p.get("stl"), p.get("blk"),
                  p.get("tov"), p.get("pf"), p.get("pts"), p.get("plus_minus"), src_name])
            box_rows += 1

        con.execute("UPDATE ingest_log SET parsed=TRUE, box_rows=?, parse_error=NULL, "
                    "updated_at=now() WHERE game_id=?", [len(plist), game_id])
        games += 1
        if games % 200 == 0:
            print(f"  parsed {games:,} games, {box_rows:,} box rows")

    con.commit()
    print(f"\n  games {games:,} | box rows {box_rows:,} | unknown players {unknown}")
    if unknown_ids:
        print(f"  {len(unknown_ids)} distinct unknown BBRef IDs -> staging_players:")
        for k, v in list(unknown_ids.items())[:15]:
            print(f"    {k}  {v}")
    con.close()


# ---------------------------------------------------------------------------

def phase_status():
    con = db()
    q = con.execute("""
        SELECT season,
               COUNT(*) AS queued,
               SUM(CASE WHEN fetched THEN 1 ELSE 0 END) AS fetched,
               SUM(CASE WHEN parsed  THEN 1 ELSE 0 END) AS parsed,
               SUM(CASE WHEN fetch_error IS NOT NULL THEN 1 ELSE 0 END) AS errs
        FROM ingest_log GROUP BY season ORDER BY season DESC
    """).fetchall()
    print(f"  {'season':10} {'queued':>8} {'fetched':>8} {'parsed':>8} {'errors':>7}")
    for r in q:
        print(f"  {r[0]:10} {r[1]:>8,} {r[2]:>8,} {r[3]:>8,} {r[4]:>7}")
    tot = con.execute("SELECT COUNT(*) FROM player_game_box").fetchone()[0]
    pend = con.execute(
        "SELECT COUNT(*) FROM staging_players WHERE match_status='pending'").fetchone()[0]
    print(f"\n  box rows: {tot:,}   staging pending: {pend:,}")
    con.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=["schedule", "fromschedule", "fetch", "parse", "status"])
    ap.add_argument("--seasons", default="2026:2026",
                    help="end-year range, newest first, e.g. 2026:1980")
    ap.add_argument("--limit", type=int)
    a = ap.parse_args()

    if a.phase == "schedule":
        hi, lo = (int(x) for x in a.seasons.split(":"))
        phase_schedule(range(hi, lo - 1, -1))
    elif a.phase == "fromschedule":
        phase_from_schedule()
    elif a.phase == "fetch":
        phase_fetch(limit=a.limit)
    elif a.phase == "parse":
        phase_parse(limit=a.limit)
    else:
        phase_status()
