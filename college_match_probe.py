#!/usr/bin/env python3
"""
college_match_probe.py — read-only. What the college-to-registry matching is
working with, before anything is written against it.

Downloads a copy of the working database from R2 into a temporary folder and
opens it read-only (your local database and R2 are never touched), then prints:
  1. the schema of every identity table: columns, types, constraints
  2. the registry Parquet's and the Barttorvik files' columns
  3. counts: college players linked to players who were already on file, new
     college-only players, players waiting in the Review tool, and how much
     birthdate/height evidence each side carries
  4. a sample of existing links, both sides side by side

    python3 college_match_probe.py
"""
import os
import random
import sys
import tempfile

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
import ingest_college as IC   # noqa: E402

TABLES = ["players", "player_identifiers", "player_aliases", "player_bio", "staging_players", "player_merges"]


def section(t):
    print("\n" + "=" * 78 + "\n" + t + "\n" + "=" * 78)


def q(con, sql, args=None):
    try:
        cur = con.execute(sql, args or [])
        return [d[0] for d in cur.description], cur.fetchall()
    except Exception as e:
        return None, str(e).split("\n")[0]


def show(con, title, sql, args=None, limit=40):
    cols, rows = q(con, sql, args)
    print("\n-- " + title)
    if cols is None:
        print("   (query failed: %s)" % rows)
        return []
    print("   " + " | ".join(cols))
    for r in rows[:limit]:
        print("   " + " | ".join("" if v is None else str(v) for v in r))
    if len(rows) > limit:
        print("   … %d more" % (len(rows) - limit))
    return rows


def main():
    import duckdb
    s3, bucket = IC.s3c()
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "boxandone.duckdb")
        key = None
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="v2/db/"):
            for o in page.get("Contents", []):
                if o["Key"].endswith(".duckdb") and (key is None or "boxandone.duckdb" in o["Key"]):
                    key, size, when = o["Key"], o["Size"], o["LastModified"]
        if not key:
            sys.exit("  no database under v2/db/ on R2")
        print("  copying %s (%.0f MB, saved %s) — read-only, to a temporary folder" % (key, size / 1e6, when))
        s3.download_file(bucket, key, db)
        con = duckdb.connect(db, read_only=True)

        reg = os.path.join(tmp, "registry.parquet")
        IC.r2_get(s3, bucket, "v2/registry/players.parquet", reg)
        con.execute("CREATE TEMP VIEW reg AS SELECT * FROM read_parquet('%s')" % reg)
        cp = os.path.join(tmp, "college_players.parquet")
        IC.r2_get(s3, bucket, "%s/players.parquet" % IC.PREFIX, cp)
        con.execute("CREATE TEMP VIEW cpl AS SELECT * FROM read_parquet('%s')" % cp)
        tv = []
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="%s/torvik/" % IC.PREFIX):
            for o in page.get("Contents", []):
                if o["Key"].endswith(".parquet"):
                    p = os.path.join(tmp, "tv_" + os.path.basename(o["Key"]))
                    s3.download_file(bucket, o["Key"], p)
                    tv.append(p)
        if tv:
            con.execute("CREATE TEMP VIEW tv AS SELECT * FROM read_parquet(%s, union_by_name=true, filename=true)" % repr(sorted(tv)))

        section("1. Identity tables: columns and constraints")
        for t in TABLES:
            show(con, t, "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
                         "WHERE table_name = ? ORDER BY ordinal_position", [t], limit=80)
            show(con, t + " constraints", "SELECT constraint_type, constraint_text FROM duckdb_constraints() "
                                          "WHERE table_name = ?", [t])
            show(con, t + " rows", "SELECT COUNT(*) FROM %s" % t)

        section("2. Registry Parquet and Barttorvik columns")
        show(con, "registry/players.parquet", "SELECT column_name, column_type FROM (DESCRIBE SELECT * FROM reg)", limit=120)
        show(con, "college/players.parquet", "SELECT column_name, column_type FROM (DESCRIBE SELECT * FROM cpl)")
        if tv:
            show(con, "college/torvik/*.parquet (%d files)" % len(tv),
                 "SELECT column_name, column_type FROM (DESCRIBE SELECT * FROM tv)", limit=120)

        section("3. What the matching is working with")
        show(con, "identifier sources", "SELECT source, COUNT(*) AS ids, COUNT(DISTINCT player_id) AS players "
                                        "FROM player_identifiers GROUP BY 1 ORDER BY 2 DESC")
        show(con, "players by who created them", "SELECT coalesce(created_by, '(none)') AS created_by, provenance, "
                                                 "COUNT(*) FROM players GROUP BY 1, 2 ORDER BY 3 DESC")
        show(con, "ESPN-linked players: created by the college ingest vs already on file",
             "SELECT CASE WHEN p.created_by = 'ingest_college' THEN 'new (college only)' ELSE 'already on file (linked)' END AS kind, "
             "COUNT(*) FROM player_identifiers i JOIN players p USING (player_id) WHERE i.source = 'espn' GROUP BY 1")
        show(con, "linked players: which other ids they carry",
             "SELECT o.source, COUNT(DISTINCT i.player_id) FROM player_identifiers i JOIN players p USING (player_id) "
             "JOIN player_identifiers o ON o.player_id = i.player_id AND o.source <> 'espn' "
             "WHERE i.source = 'espn' AND coalesce(p.created_by, '') <> 'ingest_college' GROUP BY 1 ORDER BY 2 DESC")
        show(con, "players with more than one ESPN id (should be none)",
             "SELECT player_id, COUNT(*) FROM player_identifiers WHERE source = 'espn' GROUP BY 1 HAVING COUNT(*) > 1")
        show(con, "staging (Review tool) by source and status",
             "SELECT source, match_status, COUNT(*) FROM staging_players GROUP BY 1, 2 ORDER BY 1, 2")
        show(con, "player_bio by source", "SELECT source, COUNT(*) FROM player_bio GROUP BY 1 ORDER BY 2 DESC")
        show(con, "registry evidence coverage, players already on file (not college-only)",
             "SELECT COUNT(*) AS players, COUNT(birthdate) AS with_birthdate FROM players "
             "WHERE coalesce(created_by, '') <> 'ingest_college'")
        if tv:
            show(con, "Barttorvik rows with a player id and a birthdate, by file",
                 "SELECT regexp_extract(filename, 'tv_(.*)\\.parquet', 1) AS season, COUNT(*) AS rows, "
                 "COUNT(player_id) AS with_id, COUNT(*) FILTER (WHERE TRY_CAST(dob AS DATE) IS NOT NULL) AS with_dob "
                 "FROM tv GROUP BY 1 ORDER BY 1", limit=30)

        section("4. Sample of existing links (player on file <- ESPN college player)")
        rows = show(con, "40 random linked players",
             "SELECT p.player_id, p.full_name, p.birthdate, c.name AS espn_name, c.teams, c.first_season, c.last_season "
             "FROM player_identifiers i JOIN players p USING (player_id) "
             "LEFT JOIN cpl c ON c.espn_id = i.source_id "
             "WHERE i.source = 'espn' AND coalesce(p.created_by, '') <> 'ingest_college' "
             "ORDER BY hash(p.player_id) LIMIT 40")
        if rows:
            show(con, "the same players in the registry Parquet", "SELECT * FROM reg WHERE player_id IN (%s)"
                 % ",".join("'%s'" % r[0] for r in rows[:12]), limit=12)
        con.close()
    print("\n  read-only: nothing was written anywhere")


if __name__ == "__main__":
    main()
