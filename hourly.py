#!/usr/bin/env python3
"""
hourly.py — transactions and rosters, every hour.

The nightly job does everything; this does only what cannot wait for it:

  1. this season's Basketball Reference transactions page (one request)
  2. all thirty NBA.com rosters (thirty requests), so a trade or waiver moves
     the player to his new team or to free agency within the hour
  3. if either changed: the season's transactions file, the registry
     (current team / free agent) and the current-roster file, then the
     database goes back to R2

If nothing changed it pushes nothing and says so. It takes the same lock as
the nightly job, and the two workflows share a GitHub concurrency group, so
they never run on top of each other.

Logs go to v2/logs/hourly/.

    python3 hourly.py
"""
import hashlib
import os
import sys
from datetime import datetime, timezone

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
import nightly2 as N  # noqa: E402

LOG_PREFIX = "v2/logs/hourly"


def fingerprint(season):
    """A hash of what this job can change, to tell whether anything did."""
    import duckdb
    con = duckdb.connect(N.DB_PATH, read_only=True)
    h = hashlib.sha1()
    for sql in (
        """SELECT transaction_id, raw_text FROM transactions
           WHERE season = ? ORDER BY 1""",
        """SELECT team_abbr, player_id FROM team_rosters
           WHERE as_of = (SELECT MAX(as_of) FROM team_rosters) AND season = ?
           ORDER BY 1, 2""",
        """SELECT player_id, position FROM player_positions
           WHERE source = 'admin' AND ? IS NOT NULL ORDER BY 1""",
        """SELECT game_id FROM gl_games WHERE season = ? AND parsed ORDER BY 1""",
        """SELECT txn_id FROM gl_transactions WHERE season = ? ORDER BY 1""",
        """SELECT game_date, team_abbr, player_name, status, reason FROM injury_rows
           WHERE season = ? ORDER BY ALL""",
    ):
        try:
            for row in con.execute(sql, [season]).fetchall():
                h.update(repr(row).encode())
        except Exception:
            h.update(b"missing")
    con.close()
    return h.hexdigest()


def write_log(s3, bucket, log, status):
    key = "%s/%s_%s.txt" % (LOG_PREFIX,
                            datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S"), status)
    try:
        s3.put_object(Bucket=bucket, Key=key, Body=log.text().encode(),
                      ContentType="text/plain")
    except Exception:
        pass


STATS_STAMP = os.path.join(HOME, "data", ".stats_refreshed")


def stats_due():
    """Tracking and play types once a day, after 4am, whenever the laptop is up."""
    now = datetime.now()
    if now.hour < 4:
        return False
    try:
        return open(STATS_STAMP).read().strip() != now.strftime("%Y-%m-%d")
    except OSError:
        return True


LAPTOP_STAMP = os.path.join(HOME, "data", ".laptop_ran")
LAPTOP_LIMIT_MIN = 20


def laptop_gate():
    """On the laptop: once a day after 6am, and never longer than the limit."""
    if os.environ.get("GITHUB_RUN_ID"):
        return True
    now = datetime.now()
    try:
        if open(LAPTOP_STAMP).read().strip() == now.strftime("%Y-%m-%d"):
            print("already ran today — nothing to do")
            return False
    except OSError:
        pass
    if now.hour < 6:
        print("before 6am — waiting for the morning")
        return False
    import signal
    import threading

    def stop():
        print("stopped after %d minutes (laptop asleep, or a call that never answered)"
              % LAPTOP_LIMIT_MIN, flush=True)
        os.killpg(os.getpgrp(), signal.SIGTERM)
    t = threading.Timer(LAPTOP_LIMIT_MIN * 60, stop)
    t.daemon = True
    t.start()
    return True


def tx_hash(season):
    import duckdb
    con = duckdb.connect(N.DB_PATH, read_only=True)
    try:
        rows = con.execute("SELECT transaction_id, raw_text FROM transactions WHERE season = ? "
                           "ORDER BY 1", [season]).fetchall()
    except Exception:
        rows = []
    con.close()
    return hashlib.sha1(repr(rows).encode()).hexdigest()


def roster_today():
    """Is there a Basketball Reference snapshot for today (Eastern) yet?"""
    import duckdb
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("America/New_York")).date()
    con = duckdb.connect(N.DB_PATH, read_only=True)
    try:
        n = con.execute("SELECT COUNT(*) FROM team_rosters WHERE as_of = ? AND source = 'bbref'",
                        [today]).fetchone()[0]
    except Exception:
        n = 0
    con.close()
    return n > 0


def main():
    if not laptop_gate():
        return
    env = N.load_env()
    s3 = N.s3c(env)
    bucket = env["R2_BUCKET_NAME"]
    log = N.Log()
    season = N.current_season()
    log("hourly %s" % season)

    if not N.acquire_lock(s3, bucket, log):
        write_log(s3, bucket, log, "locked")
        return

    status = "ok"
    try:
        if not N.pull_db(s3, bucket, log):
            status = "FAIL"
            return
        before = fingerprint(season)
        ok = True
        tx_before = tx_hash(season)
        ok &= N.run(log, ["ingest_transactions.py", "build", "--season", season, "--force"])
        ok &= N.run(log, ["ingest_rosters.py", "build", "--season", season])
        # rosters only move through transactions: refresh them when the
        # transactions page changed, or when today has no snapshot yet
        if tx_hash(season) != tx_before or not roster_today():
            ok &= N.run(log, ["ingest_rosters_bbref.py", "build"])
        ok &= N.run(log, ["sync_players_supabase.py"])
        # positions ruled in the site's Positions tool
        ok &= N.run(log, ["positions_supabase.py", "pull"])
        # G League finals: box scores up within the hour, not at 5am. Through
        # the relay on GitHub. Its own failure doesn't fail the hour.
        if os.environ.get("NBA_RELAY_URL") or not os.environ.get("GITHUB_RUN_ID"):
            if not N.run(log, ["ingest_gleague.py", "run", "--season", season, "--only-new"], timeout=600):
                log("G League step failed — the rest of the hour carries on")
        # RealGM refuses GitHub and the relay: on the Mac's daily run, read the
        # G League transaction log (and refresh the two-way tracker with it)
        if not os.environ.get("GITHUB_RUN_ID"):
            if not N.run(log, ["ingest_twoway.py", "run", "--season", season], timeout=900):
                log("two-way / RealGM step failed — the rest of the run carries on")
        # the injury report: on GitHub today's latest, from 11am to midnight
        # Eastern; on the Mac's daily run, yesterday's finals and today
        if os.environ.get("GITHUB_RUN_ID"):
            hour = __import__("datetime").datetime.now(__import__("zoneinfo").ZoneInfo("America/New_York")).hour
            if 11 <= hour <= 23 and not N.run(log, ["ingest_injuries.py", "daily", "--today"], timeout=600):
                log("injury report step failed — the rest of the hour carries on")
        elif not N.run(log, ["ingest_injuries.py", "daily"], timeout=900):
            log("injury report step failed — the rest of the run carries on")
        # season-to-date totals from stats.nba.com: catch up once a day
        stats_ran = False
        if stats_due() and N.stats_reachable(log):
            log("daily stats refresh: tracking and play types")
            good = N.run(log, ["ingest_tracking.py", "build", "--season", season])
            good &= N.run(log, ["ingest_playtypes.py", "build", "--season", season])
            # Barttorvik answers the Mac, not GitHub: this season's college stats, once a day
            if not N.run(log, ["ingest_torvik.py", "run"], timeout=600):
                log("Barttorvik refresh failed — the rest of the hour carries on")
            ok &= good
            stats_ran = True
            if good:
                with open(STATS_STAMP, "w") as f:
                    f.write(datetime.now().strftime("%Y-%m-%d"))
        if fingerprint(season) == before and not stats_ran:
            log("no change — nothing pushed")
            status = "ok" if ok else "FAIL"
            return

        log("changed — exporting")
        ok &= N.run(log, ["export_transactions.py", "build", "--season", season])
        try:
            N.rebuild_registry_and_manifest(env, log)
            N.export_rosters(env, log)
        except Exception as e:
            ok = False
            log("registry/rosters FAILED: %s" % str(e)[:300])
        N.push_db(s3, bucket, log)
        log("done (%s)" % ("ok" if ok else "with errors"))
        status = "ok" if ok else "FAIL"
    except Exception as e:
        status = "FAIL"
        log("EXCEPTION: %s" % str(e)[:300])
    finally:
        write_log(s3, bucket, log, status)
        N.release_lock(s3, bucket)
        if status == "ok" and not os.environ.get("GITHUB_RUN_ID"):
            with open(LAPTOP_STAMP, "w") as f:
                f.write(datetime.now().strftime("%Y-%m-%d"))
    if status == "FAIL":
        sys.exit(1)


if __name__ == "__main__":
    main()
