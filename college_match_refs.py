#!/usr/bin/env python3
"""
college_match_refs.py — read-only. Before anything is merged, where does each
player id that a merge would retire actually appear? A merge has to move every
one of those references, or something (a report, a game log, a position) is
left pointing at a player who no longer shows.

Reads the dry run's CSVs on your Desktop, a temporary read-only copy of the
database, R2 listings, and Supabase's table list (counts only; no secrets are
printed). Prints:
  1. every database table and column that holds a player id, with row counts
  2. for the ids a merge would retire: how many rows point at them, table by table
  3. the same on R2 (files under players/{id}/) and in Supabase
  4. how the nightly guards the database (its lock), so the apply step can hold it

    python3 college_match_refs.py
"""
import csv
import json
import os
import re
import sys
import tempfile
import urllib.request

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
import ingest_college as IC   # noqa: E402

DIR = os.path.expanduser("~/Desktop/college_match")


def csv_rows(name):
    p = os.path.join(DIR, name)
    return list(csv.DictReader(open(p))) if os.path.exists(p) else []


def env():
    e = dict(os.environ)
    p = os.path.join(HOME, ".env")
    if os.path.exists(p):
        for line in open(p):
            m = re.match(r"\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$", line)
            if m and m.group(1) not in e:
                e[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return e


def main():
    import duckdb
    dups = csv_rows("duplicates.csv")
    ofd = csv_rows("onfile_duplicates.csv")
    retire = {}                                   # id -> why it would be retired
    for r in dups:
        if r.get("college_player_id"):
            retire[r["college_player_id"]] = "college-only, merged into " + r["player_id"]
    for r in ofd:
        retire.setdefault(r["player_b"], "entered twice, merged into " + r["player_a"])
    print("  ids a merge would retire: %d (%d college-only duplicates, %d entered-twice)"
          % (len(retire), sum(v.startswith("college") for v in retire.values()),
             sum(v.startswith("entered") for v in retire.values())))

    s3, bucket = IC.s3c()
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "db.duckdb")
        print("  copying the database from R2 (read-only)…")
        s3.download_file(bucket, "v2/db/boxandone.duckdb", db)
        con = duckdb.connect(db, read_only=True)
        cols = con.execute("""
            SELECT table_name, column_name, data_type FROM information_schema.columns
            WHERE table_schema = 'main' AND (column_name ILIKE '%player%' OR column_name IN ('merged_id', 'survivor_id'))
              AND data_type = 'VARCHAR'
            ORDER BY 1, 2""").fetchall()
        print("\n1. Database columns that hold a player id")
        ids = sorted(retire)
        con.execute("CREATE TEMP TABLE retire AS SELECT unnest(?::VARCHAR[]) AS id", [ids])
        print("   %-34s %-22s %10s %10s" % ("table", "column", "rows", "→ retired"))
        for t, c, _ in cols:
            try:
                n = con.execute('SELECT COUNT(*) FROM "%s"' % t).fetchone()[0]
                k = con.execute('SELECT COUNT(*) FROM "%s" WHERE "%s" IN (SELECT id FROM retire)' % (t, c)).fetchone()[0]
            except Exception as e:
                n, k = "?", str(e).split("\n")[0][:30]
            print("   %-34s %-22s %10s %10s" % (t, c, n, k))
        fks = con.execute("SELECT table_name, constraint_text FROM duckdb_constraints() "
                          "WHERE constraint_type = 'FOREIGN KEY' ORDER BY 1").fetchall()
        print("\n   foreign keys:")
        for t, txt in fks:
            print("   %-34s %s" % (t, txt))
        con.close()

    print("\n2. R2 files under players/{id}/ for the ids a merge would retire")
    kinds, holders = {}, 0
    for pid in ids:
        got = False
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="v2/players/%s/" % pid):
            for o in page.get("Contents", []):
                kinds[os.path.basename(o["Key"])] = kinds.get(os.path.basename(o["Key"]), 0) + 1
                got = True
        holders += got
    print("   %d of %d ids have files: %s" % (holders, len(ids), ", ".join("%s %d" % kv for kv in sorted(kinds.items())) or "none"))

    print("\n3. Supabase tables with a player column, and rows pointing at a retired id")
    e = env()
    url = e.get("SUPABASE_URL") or e.get("VITE_SUPABASE_URL")
    key = e.get("SUPABASE_SERVICE_ROLE_KEY") or e.get("SUPABASE_SERVICE_KEY") or e.get("SUPABASE_KEY")
    if not (url and key):
        print("   (no Supabase URL/service key in the environment or .env — skipped)")
    else:
        def get(path):
            req = urllib.request.Request(url.rstrip("/") + "/rest/v1/" + path,
                                         headers={"apikey": key, "Authorization": "Bearer " + key,
                                                  "Prefer": "count=exact", "Range": "0-0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.headers.get("Content-Range"), r.read()
        try:
            _, body = get("")
            spec = json.loads(body)
            tables = {t: [c for c in (d.get("properties") or {}) if "player" in c]
                      for t, d in (spec.get("definitions") or {}).items()}
            for t, pcs in sorted(tables.items()):
                for c in pcs:
                    try:
                        total = get("%s?select=%s" % (t, c))[0]
                        hits = 0
                        for i in range(0, len(ids), 150):
                            rng = get("%s?select=%s&%s=in.(%s)" % (t, c, c, ",".join(ids[i:i + 150])))[0]
                            hits += int((rng or "*/0").split("/")[-1] or 0)
                        print("   %-30s %-22s rows %-8s → retired %d" % (t, c, (total or "*/?").split("/")[-1], hits))
                    except Exception as ex:
                        print("   %-30s %-22s (%s)" % (t, c, str(ex)[:50]))
        except Exception as ex:
            print("   (Supabase unreachable: %s)" % str(ex)[:80])

    print("\n4. How the nightly guards the database")
    for f in ("nightly2.py", "ingest_college.py"):
        p = os.path.join(HOME, f)
        if os.path.exists(p):
            for i, line in enumerate(open(p), 1):
                if re.search(r"(?<![a-z])lock|_lock|lock_", line, re.I):
                    print("   %s:%d  %s" % (f, i, line.rstrip()[:110]))
    print("\n  read-only: nothing was written anywhere")


if __name__ == "__main__":
    main()
