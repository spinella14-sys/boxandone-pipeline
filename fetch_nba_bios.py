#!/usr/bin/env python3
"""
fetch_nba_bios.py — birthdates, schools and heights from NBA.com for players on
file who have an NBA.com id but no birthdate. Most are G League players; they
are the gap that leaves ~1,500 college matches unproven.

Writes only v2/review/nba_bio.parquet on R2 (the dry run reads it). The database
is read from a temporary read-only copy and never written. Resumable: players
already fetched are skipped, and progress is saved every 100 players, so it can
be stopped with Ctrl-C and run again.

Runs on the Mac (stats.nba.com answers it), at NBA.com's pace: about 0.6 s a
player, so roughly half an hour for 3,000. Keep the laptop awake.

    python3 fetch_nba_bios.py            # everyone missing a birthdate
    python3 fetch_nba_bios.py --limit 30 # a quick test
"""
import argparse
import os
import sys
import tempfile
import time
from datetime import datetime

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
import ingest_college as IC   # noqa: E402  (R2 client)
import ingest_gleague as G    # noqa: E402  (stats.nba.com requests)

KEY = "v2/review/nba_bio.parquet"
COLS = [("player_id", "VARCHAR"), ("nba_id", "VARCHAR"), ("name", "VARCHAR"), ("birthdate", "DATE"),
        ("school", "VARCHAR"), ("height_in", "INTEGER"), ("draft_year", "INTEGER"), ("from_year", "INTEGER"),
        ("found", "BOOLEAN"), ("fetched_at", "VARCHAR")]


def height(h):
    try:
        f, i = str(h).split("-")
        return int(f) * 12 + int(i)
    except (ValueError, AttributeError):
        return None


def num(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def fetch(nba_id):
    for params in ({"PlayerID": nba_id}, {"PlayerID": nba_id, "LeagueID": "20"}):
        rows = G.rows_of(G.stats_get("commonplayerinfo", params, relay=False), "CommonPlayerInfo")
        if rows:
            return rows[0]
    return None


def main():
    import duckdb
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int)
    a = ap.parse_args()
    s3, bucket = IC.s3c()
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "db.duckdb")
        print("  copying the database from R2 (read-only)…")
        s3.download_file(bucket, "v2/db/boxandone.duckdb", db)
        con = duckdb.connect(db, read_only=True)
        todo = con.execute("""
            SELECT p.player_id, i.source_id, p.full_name
            FROM players p
            JOIN player_identifiers i ON i.player_id = p.player_id AND i.source = 'nba'
            LEFT JOIN player_bio b ON b.player_id = p.player_id AND b.source = 'nba'
            WHERE coalesce(p.created_by, '') <> 'ingest_college'
              AND (p.birthdate IS NULL OR year(p.birthdate) < 1930)
              AND (b.birthdate IS NULL OR year(b.birthdate) < 1930)
              AND TRY_CAST(i.source_id AS BIGINT) < 10000000   -- NBA.com person ids; see below
            ORDER BY p.player_id""").fetchall()
        # ids like 196294608 aren't NBA.com person ids (they came in from another feed,
        # often international exhibition rosters) and NBA.com doesn't know them
        odd = con.execute("""
            SELECT COUNT(DISTINCT p.player_id) FROM players p
            JOIN player_identifiers i ON i.player_id = p.player_id AND i.source = 'nba'
            WHERE coalesce(p.created_by, '') <> 'ingest_college'
              AND coalesce(TRY_CAST(i.source_id AS BIGINT), 99999999) >= 10000000""").fetchone()[0]
        print("  %d players on file carry an id NBA.com doesn't use (196294… and the like) — skipped, listed later" % odd)
        con.close()
        held = {r["player_id"]: r for r in IC.r2_rows(s3, bucket, KEY, tmp)}
        for r in held.values():
            r["birthdate"] = str(r["birthdate"])[:10] if r.get("birthdate") else None
        todo = [t for t in todo if t[0] not in held]
        if a.limit:
            todo = todo[:a.limit]
        print("  %d players on file with an NBA.com id and no birthdate still to fetch (%d already fetched)"
              % (len(todo), len(held)))
        t0, found, done = time.time(), 0, 0

        def save():
            IC.r2_put_rows(s3, bucket, KEY, list(held.values()), COLS, tmp)

        try:
            for n, (pid, nba_id, name) in enumerate(todo, 1):
                r = fetch(nba_id)
                bd = None
                if r and r.get("BIRTHDATE"):
                    bd = str(r["BIRTHDATE"])[:10]
                    try:
                        if datetime.strptime(bd, "%Y-%m-%d").year < 1930:
                            bd = None
                    except ValueError:
                        bd = None
                found += bool(bd)
                done += 1
                held[pid] = {"player_id": pid, "nba_id": nba_id, "name": name, "birthdate": bd,
                             "school": (r or {}).get("SCHOOL") or None, "height_in": height((r or {}).get("HEIGHT")),
                             "draft_year": num((r or {}).get("DRAFT_YEAR")), "from_year": num((r or {}).get("FROM_YEAR")),
                             "found": bool(r), "fetched_at": datetime.utcnow().isoformat(timespec="seconds")}
                if n == 25 and not found:
                    save()
                    sys.exit("  25 players in and NBA.com has given no birthdates — stopping. Paste this and I'll look.")
                if n % 100 == 0:
                    save()
                    print("    %d/%d, %d with a birthdate (%.0f min)" % (n, len(todo), found, (time.time() - t0) / 60))
                time.sleep(G.DELAY)
        except KeyboardInterrupt:
            print("\n  stopped — saving what was fetched")
        save()
        print("  done: %d fetched this run, %d with a birthdate; %d in %s"
              % (done, found, len(held), KEY))


if __name__ == "__main__":
    main()
