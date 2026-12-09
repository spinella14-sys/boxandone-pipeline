#!/usr/bin/env python3
"""patch_torvik_bio.py — run once: Barttorvik's birthdays, heights and schools go
into player_bio as Barttorvik's claim (source 'barttorvik'), the table built for
what a source says, apart from the trusted record in players. Nothing in
players changes: a source never overwrites something better-trusted, and
DuckDB won't update a player row other tables point to anyway.

Adds `ingest_torvik.py bio` (needs the database, so it runs inside the
nightly, right after Barttorvik's own step) and puts it in nightly2.py.

A player's claim is his latest season's: height and school as of then, and
his birthday only when every season he appears in agrees on it.
"""
import os
import re
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))

# ---- ingest_torvik.py
PATH = os.path.join(HOME, "ingest_torvik.py")
src = open(PATH).read()
if "def cmd_bio" in src:
    print("  ingest_torvik.py already patched")
else:
    FUNC = '''def cmd_bio():
    """Barttorvik's claims (birthday, height, school) into player_bio, source 'barttorvik'."""
    import re
    import duckdb
    import nightly2 as N
    s3, bucket = C.s3c()
    keys = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="%s/torvik/" % C.PREFIX):
        keys += [o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".parquet")]
    latest, dobs = {}, {}
    with tempfile.TemporaryDirectory() as tmp:
        for key in sorted(keys):                       # oldest first: the last season seen wins
            for r in C.r2_rows(s3, bucket, key, tmp):
                pid = r.get("player_id")
                if not pid:
                    continue
                latest[pid] = r
                d = str(r.get("dob") or "")[:10]
                if re.match(r"^(19|20)\\d\\d-\\d\\d-\\d\\d$", d):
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


def main():'''
    if src.count("def main():") != 1:
        sys.exit("  ingest_torvik.py not as expected — nothing written")
    src = src.replace("def main():", FUNC)
    for old, new in (('''    ap.add_argument("cmd", choices=["run", "columns", "load"])''',
                      '''    ap.add_argument("cmd", choices=["run", "columns", "load", "bio"])'''),
                     ('''    if a.cmd == "load":''', '''    if a.cmd == "bio":
        return cmd_bio()
    if a.cmd == "load":''')):
        if src.count(old) != 1:
            sys.exit("  ingest_torvik.py not as expected near %r — run patch_torvik_load.py first" % old[:50])
        src = src.replace(old, new)
    open(PATH, "w").write(src)
    print("  ingest_torvik.py patched: bio")

# ---- nightly2.py
PATH = os.path.join(HOME, "nightly2.py")
src = open(PATH).read()
if '"ingest_torvik.py", "bio"' in src:
    print("  nightly2.py already patched")
    sys.exit()
lines = src.split("\n")
at = [i for i, l in enumerate(lines) if "Barttorvik step failed" in l]
if len(at) != 1:
    sys.exit("  nightly2.py: can't find the Barttorvik step — nothing written")
i = at[0]
ind = re.match(r"\s*", lines[i - 1]).group(0)
lines[i + 1:i + 1] = ['%sif not run(log, ["ingest_torvik.py", "bio"]):' % ind,
                      '%s    log("Barttorvik bio step failed — the rest of the night carries on")' % ind]
open(PATH, "w").write("\n".join(lines))
print("  nightly2.py patched: Barttorvik's birthdays and heights into player_bio, after its stats")
